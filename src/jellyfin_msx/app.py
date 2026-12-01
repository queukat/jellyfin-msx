import asyncio
import json
import logging
import math
import re
import secrets
from contextlib import asynccontextmanager
from html import escape
from pathlib import Path
from typing import Annotated
from urllib.parse import quote, urlencode

from fastapi import FastAPI, Form, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.middleware.cors import CORSMiddleware

from . import original_file
from .config import Settings
from .device_profile import MODEL, PROFILE_BASIS, evidence_warnings
from .errors import PortalError
from .hls_prefetch import HlsPrefetcher
from .jellyfin import Jellyfin, identifier
from .lifecycle import Lifecycle
from .middleware import PairBodyLimit
from .msx import button, content, pairing_page, subtitle_playback, text, wrapped
from .pairing_qr import activation_png
from .playback import (
    PROFILE_NAME,
    choose_source,
    compatibility_reasons,
    compatible,
    position_label,
    resolve,
    resume_ticks,
)
from .presentation import ACCENT, INK, PAIR_CSS, PURPLE, SURFACE
from .speed_stream import ALLOWED_SPEEDS, SpeedStreamer
from .state import State
from .subtitles import OFFICIAL_ORIGINS, SubtitleResources

ItemId = Annotated[str, Query(pattern=r"^[a-fA-F0-9-]{32,36}$")]
SourceId = Annotated[str, Query(pattern=r"^[a-zA-Z0-9_-]{1,128}$")]
TEMPLATE = Path(__file__).with_name("templates").joinpath("pair.html").read_text(encoding="utf-8")
SUBTITLE_BRIDGE = (
    Path(__file__)
    .with_name("templates")
    .joinpath("subtitle-bridge.html")
    .read_text(encoding="utf-8")
)


def create_app(settings: Settings | None = None, transport=None, state: State | None = None):
    settings = settings or Settings.from_env()
    state = state or State(settings)
    jellyfin = Jellyfin(settings, transport)
    subtitles = SubtitleResources(jellyfin, state)
    lifecycle = Lifecycle(clock=state.clock, maximum=settings.max_states)
    speed_streamer = SpeedStreamer()
    hls_prefetcher = HlsPrefetcher(prefetch_ahead=3)
    # Native playback needs bearer URLs. Never emit request URLs from HTTP client logs.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    @asynccontextmanager
    async def lifespan(app):
        async def sweep():
            while True:
                await asyncio.sleep(2)
                await lifecycle.expire(send_report, authorize_report)

        task = asyncio.create_task(sweep())
        try:
            yield
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            speed_streamer.stop()
            await hls_prefetcher.close()
            await jellyfin.client.aclose()

    app = FastAPI(
        title="Jellyfin MSX",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.portal = state
    app.state.lifecycle = lifecycle
    app.add_middleware(PairBodyLimit)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_credentials=False,
    )

    def url(path, **params):
        return settings.public_url + path + ("?" + urlencode(params) if params else "")

    def device_url(secret, endpoint, **params):
        return url(f"/msx/device/{secret}/{endpoint}", **params)

    def failure(request, error):
        if (
            request.url.path.startswith("/msx/")
            and "/image/" not in request.url.path
            and "/speed-hls/" not in request.url.path
            and "/hls-cache/" not in request.url.path
            and request.url.path != "/msx/bg.svg"
        ):
            return JSONResponse(wrapped(status=error.status, message=error.message))
        data = {"error": error.message}
        if request.url.path.startswith("/api/playback/"):
            data["category"] = playback_category(error)
        return JSONResponse(data, status_code=error.status)

    def playback_category(error):
        if error.category in {"upstream_timeout", "upstream_connectivity"}:
            return error.category
        return {
            401: "authorization",
            403: "authorization",
            409: "negotiation_denied",
            429: "request_limited",
            504: "request_timeout",
        }.get(error.status, "request_failed")

    def record_playback_failure(device, error):
        state.record(
            device,
            {
                "id": secrets.token_hex(8),
                "event": "playback_error",
                "category": playback_category(error),
                "status": error.status,
            },
        )

    @app.middleware("http")
    async def security(request: Request, call_next):
        try:
            async with asyncio.timeout(25):
                if request.method == "POST" and request.url.path == "/pair":
                    limit(request, "pair_post", 10)
                response = await call_next(request)
        except TimeoutError:
            response = failure(request, PortalError(504, "Request timed out. Try again."))
        except PortalError as error:
            response = failure(request, error)
        response.headers.update(
            {
                "Cache-Control": "no-store, private",
                "Pragma": "no-cache",
                # Chromium sends Origin:null for native form POSTs under no-referrer.
                # Preserve same-origin CSRF validation without exposing URLs off-site.
                "Referrer-Policy": (
                    "same-origin"
                    if request.url.path == "/pair" and not request.query_params.get("activation")
                    else "no-referrer"
                ),
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'none'; style-src 'self'; "
                "form-action 'self'; "
                "frame-ancestors 'none'; base-uri 'none'",
            }
        )
        if request.url.path in {"/subtitle-bridge.html", "/lifecycle.html"}:
            response.headers["Content-Security-Policy"] = (
                "default-src 'none'; script-src 'self' https://msx.benzac.de; "
                "connect-src 'self'; frame-ancestors https://msx.benzac.de "
                "https://www.msx.benzac.de; base-uri 'none'"
            )
        if not settings.allow_http:
            response.headers["Strict-Transport-Security"] = "max-age=31536000"
        if request.url.path.startswith("/api/device/") and "/subtitles/" in request.url.path:
            # Override the general read-only MSX CORS policy for private subtitle bytes.
            for header in ("Access-Control-Allow-Origin", "Access-Control-Allow-Credentials"):
                if header in response.headers:
                    del response.headers[header]
            response.headers["Vary"] = "Origin"
            if request.headers.get("origin") in OFFICIAL_ORIGINS:
                response.headers["Access-Control-Allow-Origin"] = request.headers["origin"]
        return response

    @app.exception_handler(PortalError)
    async def portal_error(request, error):
        return failure(request, error)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, error):
        return failure(request, PortalError(400, "Invalid request parameters."))

    def limit(request, kind, maximum):
        # Trust only the immediate peer; forwarded addresses are never used for rate limits.
        peer = request.client.host if request.client else "unknown"
        state.limit(kind + ":" + peer, maximum)
        state.limit(kind + ":global", maximum * 4)

    def authorize_report(grant):
        try:
            state.get(grant.session_key)
            return True
        except PortalError:
            return False

    async def send_report(kind, grant, payload):
        device = state.get(grant.session_key)
        if kind == "stop":
            # Jellyfin otherwise infers watched from its near-end threshold.
            # Unknown disappearance is never evidence of natural completion.
            payload = {**payload, "Failed": grant.terminal != "ended"}
        suffix = {"start": "", "progress": "/Progress", "stop": "/Stopped"}[kind]
        await jellyfin.fetch("POST", "/Sessions/Playing" + suffix, device, json=payload)

    def bearer(request):
        value = request.headers.get("authorization", "")
        if not re.fullmatch(r"Bearer [A-Za-z0-9_-]{43}", value):
            raise PortalError(401, "Playback authorization required.")
        return value[7:]

    async def playback_body(request):
        if request.headers.get("origin", settings.public_url) != settings.public_url:
            raise PortalError(403, "Playback origin rejected.")
        if request.headers.get("content-type", "").split(";")[0].lower() != "application/json":
            raise PortalError(415, "JSON required.")

        def unique(pairs):
            value = {}
            for key, item in pairs:
                if key in value:
                    raise ValueError
                value[key] = item
            return value

        try:
            body = json.loads(await request.body(), object_pairs_hook=unique)
        except (ValueError, UnicodeError, RecursionError) as error:
            raise PortalError(400, "Playback report rejected.") from error
        if type(body) is not dict:
            raise PortalError(400, "Playback report rejected.")
        return body

    @app.post("/api/playback/start")
    async def playback_start(request: Request):
        if not original_file.enabled(settings):
            return await playback_start_result(request)
        try:
            async with asyncio.timeout(original_file.OPERATION_SECONDS):
                return await playback_start_result(request)
        except TimeoutError:
            raise PortalError(504, "Authenticated original operation timed out.") from None

    async def playback_start_result(request):
        secret = bearer(request)
        device = state.get(secret)
        authority = (device.user_id, device.token, device.authorization_generation)

        def authorize_candidate():
            current = state.get(secret)
            if (
                current is not device
                or (current.user_id, current.token, current.authorization_generation) != authority
            ):
                raise PortalError(401, "Playback authorization changed. Reopen the item details.")

        async def candidate_send(kind, grant, payload):
            authorize_candidate()
            await send_report(kind, grant, payload)

        state.limit("lifecycle-start:" + device.device_id, 12)
        limit(request, "lifecycle-start", 48)
        body = await playback_body(request)
        if (
            not {"item_id", "media_source_id"} <= set(body)
            or set(body) - {"item_id", "media_source_id", "force", "subtitle", "resume"}
            or type(body.get("force", False)) is not bool
            or type(body.get("resume", False)) is not bool
            or type(body.get("subtitle", -1)) is not int
            or not -1 <= body.get("subtitle", -1) <= 1024
            or (body.get("resume", False) and (body.get("force") or body.get("subtitle", -1) >= 0))
        ):
            raise PortalError(400, "Playback report rejected.")
        item_id, source_id = identifier(body["item_id"]), identifier(body["media_source_id"])
        if original_file.enabled(settings):
            authorize_candidate()
        context = {}
        try:
            stream_url, decision = await resolve(
                jellyfin,
                device,
                item_id,
                body.get("force", False),
                body.get("subtitle", -1),
                source_id,
                playback_context=context,
                resume=body.get("resume", False),
            )
        except PortalError as error:
            record_playback_failure(device, error)
            raise
        state.get(secret)  # Expiry/revocation during upstream negotiation fails closed.
        if original_file.enabled(settings):
            authorize_candidate()
        ticks, play_session = context["duration_ticks"], context["play_session_id"]
        if (
            type(ticks) not in (int, float)
            or not math.isfinite(ticks)
            or not 0 < ticks <= 864000 * 10_000_000
            or not isinstance(play_session, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", play_session)
        ):
            raise PortalError(409, "Playback reporting metadata unavailable. Reopen details.")
        grant = await lifecycle.issue(
            secret,
            item_id,
            context["source_id"],
            play_session,
            ticks / 10_000_000,
            device.expires,
            "DirectPlay" if context["mode"] == "DirectPlay" else "Transcode",
            send=candidate_send if original_file.enabled(settings) else send_report,
            authorize=authorize_candidate if original_file.enabled(settings) else None,
        )
        try:
            state.get(secret)  # The session lock/old Stop may have awaited during logout.
            if original_file.enabled(settings):
                authorize_candidate()
        except BaseException:
            if original_file.enabled(settings):
                lifecycle.discard_unpublished(grant)
            raise
        state.record(device, decision)
        return {
            "grant": grant.secret,
            "playback_id": grant.playback_id,
            "url": stream_url,
            "duration": grant.duration,
            "start_position": context["start_ticks"] / 10_000_000,
            "expires_in": min(28800, device.expires - state.clock()),
        }

    @app.post("/api/playback/options")
    async def playback_options(request: Request):
        secret = bearer(request)
        device = state.get(secret)
        state.limit("playback-options:" + device.device_id, 12)
        limit(request, "playback-options", 48)
        body = await playback_body(request)
        if set(body) != {"item_id", "media_source_id"}:
            raise PortalError(400, "Playback request rejected.")
        item_id, source_id = identifier(body["item_id"]), identifier(body["media_source_id"])
        item = await jellyfin.item(device, item_id)
        state.get(secret)
        if item.get("Type") not in {"Movie", "Episode", "Video"}:
            raise PortalError(400, "Select a movie or episode to play.")
        sources = item.get("MediaSources") or []
        # A stale/removed original is not silently replaced; alternatives are explicit choices.
        alternatives = []
        seen = {source_id}
        for source in sources:
            if (
                compatible(source, settings.max_bitrate)
                and source.get("Id") not in seen
                and (
                    not original_file.enabled(settings)
                    or original_file.admitted(source, settings.max_bitrate)
                )
            ):
                alternative = identifier(source.get("Id"))
                seen.add(alternative)
                alternatives.append(alternative)
                if len(alternatives) >= 8:
                    break
        state.record(
            device,
            {
                "id": secrets.token_hex(8),
                "event": "recovery_requested",
                "category": "native_unknown",
                "alternatives": len(alternatives),
            },
        )
        return {"alternatives": alternatives}

    @app.post("/api/playback/observations")
    async def playback_observations(request: Request):
        secret = bearer(request)
        grant = lifecycle.get(secret)
        state.get(grant.session_key)
        limit(request, "lifecycle-observations", 240)
        body = await playback_body(request)
        result = await lifecycle.submit(secret, grant.session_key, body, send_report)
        if any(row["name"] == "app:disconnect" for row in body["observations"]):
            state.record(
                state.get(grant.session_key),
                {
                    "id": secrets.token_hex(8),
                    "event": "playback_observation",
                    "category": "app_connectivity",
                },
            )
        return result

    def form(message="", status=200, device=None):
        csrf = secrets.token_urlsafe(32)
        page = TEMPLATE.replace("{{csrf}}", csrf).replace("{{message}}", escape(message))
        page = page.replace("{{server}}", escape(settings.jellyfin_url))
        if device:
            page = page.replace("{{heading}}", "Sign in to Jellyfin")
            page = page.replace("{{step}}", "Step 2 of 2 · Sign in")
            grant = state.stage(device, csrf)
            fields = (
                f'<input type="hidden" name="stage" value="{grant}">'
                '<label for="username">Jellyfin username</label>'
                '<input id="username" name="username" autocomplete="username" '
                'maxlength="128" required>'
                '<label for="password">Jellyfin password</label>'
                '<input id="password" name="password" type="password" '
                'autocomplete="current-password" maxlength="1024">'
                '<button type="submit">Pair this TV</button>'
            )
            instructions = "TV code verified. Sign in to pair this TV before its code expires."
            help_text = (
                "Your password is used for this sign-in and is not stored. "
                '<a href="/pair">Use a different TV code</a>.'
            )
        else:
            page = page.replace("{{heading}}", "Pair your TV")
            page = page.replace("{{step}}", "Step 1 of 2 · TV code")
            fields = (
                '<label for="code">TV code</label>'
                '<input id="code" name="code" inputmode="numeric" autocomplete="off" '
                'maxlength="16" '
                'placeholder="1234 5678" required>'
                '<button type="submit">Check TV code</button>'
            )
            instructions = "Enter the code shown in Media Station X. Next, sign in to Jellyfin."
            help_text = "Need a new code? Select Create new code in Media Station X."
        page = page.replace("{{fields}}", fields).replace("{{instructions}}", instructions)
        page = page.replace("{{help}}", help_text)
        response = HTMLResponse(page, status_code=status)
        response.set_cookie(
            "pair_csrf",
            csrf,
            secure=not settings.allow_http,
            httponly=True,
            samesite="strict",
            max_age=600,
            path="/pair",
        )
        return response

    @app.get("/healthz")
    def health():
        return {"status": "ok", "version": "0.1.0", "device_verified": False}

    @app.get("/", response_class=HTMLResponse)
    def index():
        return HTMLResponse(
            '<!doctype html><html lang="en"><meta name="viewport" '
            'content="width=device-width,initial-scale=1"><title>Jellyfin MSX</title>'
            '<link rel="stylesheet" href="/pair.css"><main>'
            '<p class="brand">Jellyfin MSX</p><h1>Watch with Media Station X</h1>'
            "<p>Enter this server address in MSX Start Parameter."
            '</p><p><a href="/pair">Pair your TV</a></p></main></html>'
        )

    @app.get("/pair", response_class=HTMLResponse)
    async def pair_form(request: Request, activation: Annotated[str, Query(max_length=128)] = ""):
        limit(request, "form", 30)
        link = activation or request.cookies.get("pair_activation", "")
        if not link:
            return form()
        limit(request, "activation", 5)
        try:
            device = state.pending(activation=link)
        except PortalError as error:
            if activation:
                # Never render a recovery form on a no-referrer bearer URL:
                # Chromium would submit Origin:null and fail its next code check.
                return activation_redirect("invalid", 60)
            response = form(error.message, error.status)
        else:
            if activation:
                # Clean the credential form URL before rendering under same-origin policy.
                return activation_redirect(
                    device.activation, max(1, int(device.expires - state.clock()))
                )
            response = form(device=device)
        response.delete_cookie(
            "pair_activation",
            path="/pair",
            secure=not settings.allow_http,
            httponly=True,
            samesite="lax",
        )
        return response

    def activation_redirect(value, lifetime):
        response = RedirectResponse("/pair", status_code=303)
        response.set_cookie(
            "pair_activation",
            value,
            path="/pair",
            secure=not settings.allow_http,
            httponly=True,
            # Only the pending GET handoff is Lax; credential POST CSRF remains Strict.
            samesite="lax",
            max_age=lifetime,
        )
        return response

    @app.post("/pair", response_class=HTMLResponse)
    async def pair_submit(
        request: Request,
        csrf: Annotated[str, Form(max_length=128)],
        code: Annotated[str, Form(max_length=16)] = "",
        stage: Annotated[str, Form(max_length=128)] = "",
        username: Annotated[str, Form(max_length=128)] = "",
        password: Annotated[str, Form(max_length=1024)] = "",
    ):
        device = None
        try:
            cookie = request.cookies.get("pair_csrf", "")
            if (
                request.headers.get("origin") != settings.public_url
                or len(cookie) < 32
                or not secrets.compare_digest(cookie.encode(), csrf.encode())
            ):
                raise PortalError(403, "Form expired. Reload this page and retry.")
            if not stage:
                limit(request, "code", 5)
                pending = state.pending(code.replace(" ", "").replace("-", ""))
                return form(device=pending)
            limit(request, "login", 5)
            device = state.claim_stage(stage, csrf)
            if not username:
                raise PortalError(400, "Enter your Jellyfin username and retry.")
            user, token = await jellyfin.authenticate(device, username, password)
            try:
                state.complete(device, user, token)
            except PortalError:
                device.token = token
                try:
                    await jellyfin.logout(device)
                finally:
                    device.token = None
                raise
            response = HTMLResponse(
                '<!doctype html><html lang="en"><meta name="viewport" '
                'content="width=device-width,initial-scale=1">'
                "<title>TV paired · Jellyfin MSX</title>"
                '<link rel="stylesheet" href="/pair.css"><main>'
                '<p class="brand">Jellyfin MSX</p><p class="step">Pairing complete</p>'
                "<h1>TV paired</h1>"
                '<p role="status">Sign-in succeeded. Return to Media Station X and select '
                "<strong>Continue after pairing</strong>.</p>"
                "<p>You can close this page. No further login is needed here.</p></main></html>"
            )
            response.delete_cookie(
                "pair_csrf",
                path="/pair",
                secure=not settings.allow_http,
                httponly=True,
                samesite="strict",
            )
            return response
        except PortalError as error:
            if device:
                device.claiming = False
            return form(
                error.message
                if error.status in {400, 403, 429}
                else "Jellyfin sign-in failed. Check your credentials and server availability.",
                error.status,
                device=device
                if device and device.code and device.expires > state.clock()
                else None,
            )
        finally:
            if device:
                device.claiming = False

    @app.get("/pair.css")
    def css():
        return Response(PAIR_CSS, media_type="text/css")

    @app.get("/msx/bg.svg")
    def jellyfin_bg():
        # Jellyfin Blue Radiance theme radial gradient
        svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1280 720" preserveAspectRatio="none">'
            "<defs>"
            '<radialGradient id="br" cx="50%" cy="0%" r="85%">'
            '<stop offset="0%" stop-color="#0d4a8a"/>'
            '<stop offset="45%" stop-color="#06254d"/>'
            '<stop offset="100%" stop-color="#010e22"/>'
            "</radialGradient>"
            '<radialGradient id="glow" cx="15%" cy="15%" r="55%">'
            '<stop offset="0%" stop-color="#00a4dc" stop-opacity="0.22"/>'
            '<stop offset="100%" stop-color="#010e22" stop-opacity="0"/>'
            "</radialGradient>"
            "</defs>"
            '<rect width="1280" height="720" fill="url(#br)"/>'
            '<rect width="1280" height="720" fill="url(#glow)"/>'
            "</svg>"
        )
        return Response(svg, media_type="image/svg+xml")

    @app.get("/msx/start.json")
    def start():
        if state.has_local_session():
            return {
                "name": "Jellyfin",
                "version": "1.0.0",
                "welcome": "none",
                "parameter": "menu:" + device_url("local-tv", "menu.json"),
            }
        return {
            "name": "Jellyfin",
            "version": "1.0.0",
            "welcome": "none",
            "parameter": "content:" + url("/msx/pair.json"),
        }

    async def authorization_input(request, field):
        limit(request, "authorization", 12)
        if request.headers.get("origin") != settings.public_url:
            raise PortalError(403, "Same-origin request required.")
        if request.headers.get("content-type", "").split(";")[0] != "application/json":
            raise PortalError(400, "JSON request required.")
        try:
            data = await request.json()
        except (ValueError, UnicodeError, RecursionError):
            raise PortalError(400, "Invalid authorization request.") from None
        if (
            not isinstance(data, dict)
            or set(data) != {field}
            or not isinstance(data[field], str)
            or len(data[field]) != 43
        ):
            raise PortalError(400, "Invalid authorization request.")
        return data[field]

    @app.post("/api/device-authorization/enroll")
    async def enroll_authorization(request: Request):
        secret = await authorization_input(request, "session")
        renewal, expires = state.remember(secret)
        return {"renewal": renewal, "expires": expires, "generation": 0}

    @app.post("/api/device-authorization/renew")
    async def renew_authorization(request: Request):
        renewal = await authorization_input(request, "renewal")
        secret, replacement, expires = state.restore(renewal)
        device = state.get(secret)
        try:
            # Check current upstream authorization before handing out a usable session.
            await jellyfin.json("GET", f"/Users/{device.user_id}/Views", device)
        except PortalError as error:
            # Rotation is already committed: uncertain outcomes require safe re-pairing.
            state.remove(secret)
            raise PortalError(
                error.status, "Authorization could not be restored. Pair again."
            ) from None
        # Disconnect may have occurred while the upstream request was outstanding.
        state.get(secret)
        return {
            "renewal": replacement,
            "session": secret,
            "expires": expires,
            "generation": device.authorization_generation,
        }

    def direct_menu_content(secret: str = "local-tv") -> dict:
        menu_action = "menu:" + device_url(secret, "menu.json")
        page = content(
            "Jellyfin",
            [button("Открыть Jellyfin", menu_action, color=ACCENT, focus=True)],
            background=url("/msx/bg.svg"),
        )
        page["ready"] = {"action": menu_action}
        return page

    @app.get("/msx/pair.json")
    async def pairing(request: Request):
        if state.has_local_session():
            return direct_menu_content("local-tv")
        limit(request, "new_pair", 10)
        secret, device = state.pair()
        return activation_page(secret, device)

    def activation_page(secret, device, waiting=False):
        return pairing_page(
            "Waiting for pairing" if waiting else "Pair this TV",
            url("/pair").split("://", 1)[1],
            device.code,
            url(f"/msx/pair/image/{device.activation}.png"),
            "content:" + device_url(secret, "pairing.json"),
            "content:" + url("/msx/pair.json"),
            max(1, int(device.expires - state.clock() + 59) // 60),
        )

    @app.get("/msx/device/{secret}/pairing.json")
    async def pairing_status(secret: str):
        if state.has_local_session():
            return direct_menu_content("local-tv")
        # Expired/unknown grants may receive only public recovery, never a library or code.
        try:
            device = state.get(secret, authenticated=False)
        except PortalError as error:
            if error.status != 401:
                raise
            return content(
                "Pairing or session expired",
                [button("Create new code", "content:" + url("/msx/pair.json"))],
            )
        if not device.token:
            return activation_page(secret, device, waiting=True)
        return await home(secret)

    @app.get("/msx/pair/image/{activation}.png")
    async def pairing_image(request: Request, activation: str):
        limit(request, "pair_image", 30)
        if len(activation) != 43 or not activation.isascii():
            raise PortalError(400, "Pairing QR is unavailable. Create a new code on the TV.")
        device = state.pending(activation=activation)
        return Response(
            activation_png(url("/pair", activation=device.activation)), media_type="image/png"
        )

    def saved_resume_sec(item: dict | None) -> int:
        if not isinstance(item, dict):
            return 0
        ud = item.get("UserData")
        if isinstance(ud, dict) and not ud.get("Played"):
            ticks = ud.get("PlaybackPositionTicks")
            if isinstance(ticks, int) and ticks >= 15 * 10_000_000:
                sec = ticks // 10_000_000
                dur_ticks = item.get("RunTimeTicks")
                if isinstance(dur_ticks, int) and dur_ticks > 0:
                    dur_s = dur_ticks // 10_000_000
                    # If <3 min left or >=85% watched, treat as fresh start rather than a tiny stub
                    if (dur_s - sec) < 180 or sec >= int(dur_s * 0.85):
                        return 0
                return sec
        return 0

    async def fetch_skip_props(
        secret: str,
        device,
        item_id: str,
        next_item_id: str | None = None,
        next_source_id: str | None = None,
        start_sec: int = 0,
    ) -> dict[str, str]:
        props: dict[str, str] = {}
        try:
            data = await jellyfin.json("GET", f"/MediaSegments/{item_id}", device)
            spd = speed_streamer.speed
            base_offset = start_sec if spd != 1.0 else 0
            intro_window: tuple[int, int] | None = None
            outro_window: tuple[int, int] | None = None
            for seg in data.get("Items") or []:
                seg_type = str(seg.get("Type") or "")
                if seg_type not in {"Intro", "Outro"}:
                    continue
                st = seg.get("StartTicks")
                en = seg.get("EndTicks")
                if not (isinstance(st, int) and isinstance(en, int) and en > st + 3 * 10_000_000):
                    continue
                seg_start_s = st // 10_000_000
                seg_end_s = en // 10_000_000
                if seg_end_s <= base_offset + 2:
                    continue
                start_s = max(1, int(max(0, seg_start_s - base_offset) / spd))
                end_s = max(start_s + 1, int((seg_end_s - base_offset) / spd))
                if seg_type == "Intro" and intro_window is None:
                    intro_window = (start_s, end_s)
                elif seg_type == "Outro" and outro_window is None:
                    outro_window = (start_s, end_s)

            if intro_window is not None:
                i_start, i_end = intro_window
                # Active ONLY during the Intro window; auto-focuses ⏩ on intro start and disables after.
                props["button:content:icon"] = "fast-forward"
                props["button:content:action"] = (
                    f"[player:seek:{i_end}|player:button:content:disable|player:button:play_pause:focus]"
                )
                props["button:content:enable"] = "true" if i_start <= 3 else "false"
                props[f"trigger:{i_start}"] = (
                    "[player:button:content:enable|player:show|player:button:content:focus]"
                )
                props[f"trigger:{i_end}"] = (
                    "[player:button:content:disable|player:button:play_pause:focus]"
                )

            if outro_window is not None:
                o_start, _o_end = outro_window
                # At ending start, show the slim bar and jump focus straight onto ⏭ (Next Episode)
                props[f"trigger:{o_start}"] = "[player:show|player:button:next:focus]"
        except Exception:
            pass
        return props

    @app.get("/msx/device/{secret}/skip.json")
    async def skip_panel(
        secret: str,
        item_id: ItemId,
        only: str | None = None,
        next_item_id: ItemId | None = None,
        next_source_id: SourceId | None = None,
    ):
        device = state.get(secret)
        identifier(item_id)
        item = await jellyfin.item(device, item_id)
        dur_ticks = item.get("RunTimeTicks")
        spd = speed_streamer.speed
        base_offset = saved_resume_sec(item) if spd != 1.0 else 0
        data = await jellyfin.json("GET", f"/MediaSegments/{item_id}", device)
        labels = {"Intro": "⏩ Пропустить интро", "Outro": "⏩ Пропустить аутро"}
        raw_buttons = []
        for seg in data.get("Items") or []:
            seg_type = str(seg.get("Type") or "")
            if seg_type not in labels or (only and seg_type != only):
                continue
            st = seg.get("StartTicks")
            en = seg.get("EndTicks")
            if isinstance(st, int) and isinstance(en, int) and en > st + 3 * 10_000_000:
                seg_end_s = en // 10_000_000
                if seg_end_s <= base_offset + 2:
                    continue
                end_s = max(1, int((seg_end_s - base_offset) / spd))
                start_lbl = position_label(st)
                end_lbl = position_label(en)
                near_end = isinstance(dur_ticks, int) and dur_ticks > 0 and (dur_ticks - en) <= 20 * 10_000_000
                if seg_type == "Outro" and next_item_id:
                    raw_buttons.append(
                        (f"⏭ Следующая серия ({start_lbl})", "[close:skip-prompt|player:auto:next]")
                    )
                    if isinstance(dur_ticks, int) and dur_ticks > 0 and (dur_ticks - en) > 20 * 10_000_000:
                        raw_buttons.append(
                            (f"⏩ Пропустить аутро ({start_lbl} → {end_lbl})", f"[close:skip-prompt|player:seek:{end_s}]")
                        )
                elif seg_type == "Outro" and near_end:
                    raw_buttons.append(
                        (f"⏹ Завершить серию ({start_lbl})", "[close:skip-prompt|player:eject]")
                    )
                else:
                    raw_buttons.append(
                        (f"{labels[seg_type]} ({start_lbl} → {end_lbl})", f"[close:skip-prompt|player:seek:{end_s}]")
                    )
        page_items = []
        for idx_b, (b_title, b_action) in enumerate(raw_buttons):
            page_items.append(
                button(
                    b_title,
                    b_action,
                    layout=f"0,{idx_b},10,1",
                    color=ACCENT if idx_b == 0 else PURPLE,
                    focus=(idx_b == 0),
                )
            )
        page_items.append(
            button(
                "✕ Скрыть",
                "close:skip-prompt",
                layout=f"0,{len(raw_buttons)},10,1",
                color="msx-glass",
            )
        )
        return {
            "type": "pages",
            "flag": "skip-prompt",
            "headline": "Пропуск",
            "compress": True,
            "transparent": 2,
            "pages": [{"items": page_items}],
        }

    @app.api_route("/msx/device/{secret}/progress.json", methods=["GET", "POST"])
    async def report_progress(
        secret: str,
        item_id: ItemId,
        sec: Annotated[int, Query(ge=0, le=864000)] = 0,
        watched: bool = False,
    ):
        device = state.get(secret)
        identifier(item_id)
        try:
            if watched:
                await jellyfin.fetch(
                    "POST", f"/Users/{device.user_id}/PlayedItems/{item_id}", device
                )
            else:
                ticks = sec * 10_000_000
                await jellyfin.fetch(
                    "POST",
                    "/Sessions/Playing/Progress",
                    device,
                    json={
                        "ItemId": item_id,
                        "PositionTicks": ticks,
                        "IsPaused": False,
                    },
                )
        except Exception:
            pass
        return wrapped({})

    def progress_triggers(secret: str, item: dict) -> dict[str, str]:
        item_id = str(item.get("Id") or "")
        if not item_id:
            return {}
        triggers: dict[str, str] = {}
        dur_ticks = item.get("RunTimeTicks")
        dur_s = dur_ticks // 10_000_000 if isinstance(dur_ticks, int) and dur_ticks > 0 else 1500
        spd = speed_streamer.speed
        user_data = item.get("UserData")
        saved_s = 0
        if isinstance(user_data, dict) and not user_data.get("Played"):
            ticks = user_data.get("PlaybackPositionTicks")
            if isinstance(ticks, int) and ticks >= 15 * 10_000_000:
                saved_s = ticks // 10_000_000
        base_offset = saved_s if spd != 1.0 else 0
        for mark in (60, 180, 360, 600, 900, 1200, 1500, 2100, 2700, 3600, 4800, 6000):
            if mark > base_offset and mark < int(dur_s * 0.88):
                trig_s = max(1, int((mark - base_offset) / spd))
                triggers[f"trigger:{trig_s}"] = "execute:silent:" + device_url(
                    secret, "progress.json", item_id=item_id, sec=mark
                )
        watched_mark = max(120, int(dur_s * 0.88))
        if watched_mark > base_offset and watched_mark < dur_s:
            trig_w = max(1, int((watched_mark - base_offset) / spd))
            triggers[f"trigger:{trig_w}"] = "execute:silent:" + device_url(
                secret, "progress.json", item_id=item_id, watched="true"
            )
        return triggers

    def make_player_props(
        secret: str,
        item: dict,
        *,
        complete_action: str = "player:stop",
        extra_triggers: dict[str, str] | None = None,
    ) -> dict:
        item_id = str(item.get("Id") or "")
        props = {
            "control:type": "extended",
            "button:speed:enable": "false",
            "button:speed:display": "false",
            "trigger:back": "player:eject",
            "trigger:complete": complete_action,
        }
        props.update(progress_triggers(secret, item))
        if item_id and speed_streamer.speed == 1.0:
            props["resume:key"] = f"jf:{item_id}"
        user_data = item.get("UserData")
        if speed_streamer.speed == 1.0 and isinstance(user_data, dict) and not user_data.get("Played"):
            ticks = user_data.get("PlaybackPositionTicks")
            if isinstance(ticks, int) and ticks >= 15 * 10_000_000:
                props["trigger:load"] = f"player:seek:{ticks // 10_000_000}"
        if extra_triggers:
            for k, v in extra_triggers.items():
                if k in props and k.startswith("trigger:") and props[k] != v:
                    a = props[k].strip("[]")
                    b = v.strip("[]")
                    props[k] = f"[{a}|{b}]"
                else:
                    props[k] = v
        return props

    def pick_poster_id(item: dict) -> str | None:
        item_id = identifier(item.get("Id"))
        if item.get("Type") == "Episode" and item.get("SeriesId"):
            return identifier(item.get("SeriesId"))
        if item.get("ImageTags", {}).get("Primary"):
            return item_id
        if item.get("SeriesId"):
            return identifier(item.get("SeriesId"))
        return None

    def make_item_cards(secret: str, items: list[dict]) -> list[dict]:
        entries = []
        for item in items:
            item_id = identifier(item.get("Id"))
            folder = item.get("IsFolder") or item.get("Type") in {"Series", "Season", "BoxSet"}
            endpoint = "browse.json" if folder else "detail.json"
            params = {"parent_id" if folder else "item_id": item_id}
            title = item.get("Name", "Untitled")
            if item.get("Type") == "Episode" and item.get("SeriesName"):
                s = item.get("ParentIndexNumber")
                e = item.get("IndexNumber")
                prefix = f"S{s:02d}E{e:02d} " if isinstance(s, int) and isinstance(e, int) else ""
                footer = f"{item.get('SeriesName')} • {prefix}{title}"
                title = item.get("SeriesName")
            else:
                year = item.get("ProductionYear")
                rating = item.get("CommunityRating")
                parts = []
                if year:
                    parts.append(str(year))
                if isinstance(rating, (int, float)) and 0 < rating <= 10:
                    parts.append(f"★ {rating:.1f}")
                footer = " • ".join(parts) if parts else str(item.get("Type", ""))
            entry = button(
                title,
                "content:" + device_url(secret, endpoint, **params),
                titleFooter=text(footer, 80),
            )
            poster_id = pick_poster_id(item)
            if poster_id:
                entry["image"] = device_url(secret, f"image/{poster_id}")
            entries.append(entry)
        return entries

    @app.get("/msx/device/{secret}/menu.json")
    async def menu(secret: str):
        device = state.get(secret)
        result = await jellyfin.json("GET", f"/Users/{device.user_id}/Views", device)
        icon_map = {
            "movies": "movie",
            "tvshows": "tv",
            "music": "music-note",
            "homevideos": "video-library",
            "boxsets": "collections",
        }
        items = [
            {
                "icon": "play-circle-outline",
                "label": "Продолжить",
                "data": device_url(secret, "resume.json"),
            },
            {
                "icon": "skip-next",
                "label": "Далее",
                "data": device_url(secret, "nextup.json"),
            },
            {
                "icon": "fiber-new",
                "label": "Недавние",
                "data": device_url(secret, "latest.json"),
            },
            {"type": "separator"},
        ]
        for view in result.get("Items", []):
            vid = identifier(view.get("Id"))
            ctype = str(view.get("CollectionType") or "").lower()
            items.append(
                {
                    "icon": icon_map.get(ctype, "folder"),
                    "label": text(view.get("Name", "Library"), 40),
                    "data": device_url(secret, "browse.json", parent_id=vid),
                }
            )
        items += [
            {"type": "separator"},
            {
                "icon": "fast-forward",
                "label": f"Скорость: {speed_streamer.speed:g}x",
                "data": device_url(secret, "speed.json"),
            },
            {
                "icon": "info",
                "label": "Диагностика",
                "data": device_url(secret, "diagnostics.json"),
            },
        ]
        return {
            "headline": f"{{txt:{ACCENT}:Jelly}}{{txt:{PURPLE}:fin}}",
            "background": url("/msx/bg.svg"),
            "cache": False,
            "reuse": False,
            "menu": items,
        }

    @app.get("/msx/device/{secret}/speed.json")
    async def speed_menu(secret: str):
        state.get(secret)
        labels = {
            1.0: "1.0x — обычная (без перекодировки)",
            1.25: "1.25x — ускоренная (через ffmpeg)",
            1.5: "1.5x — быстрая (через ffmpeg)",
        }
        entries = []
        for spd in ALLOWED_SPEEDS:
            active = speed_streamer.speed == spd
            prefix = "✓ " if active else ""
            entries.append(
                button(
                    prefix + labels[spd],
                    "content:" + device_url(secret, "set-speed.json", value=spd),
                    color=ACCENT if active else SURFACE,
                    focus=active,
                )
            )
        return content(
            f"Скорость воспроизведения ({speed_streamer.speed:g}x)",
            entries,
            background=url("/msx/bg.svg"),
        )

    @app.get("/msx/device/{secret}/set-speed.json")
    async def set_speed_action(secret: str, value: float = 1.0):
        state.get(secret)
        speed_streamer.set_speed(value)
        return await speed_menu(secret)

    @app.get("/msx/device/{secret}/speed-hls/{job_id}/{filename}")
    async def speed_hls_file(secret: str, job_id: str, filename: str):
        state.get(secret)
        headers = {
            "Access-Control-Allow-Origin": "*",
            "Cross-Origin-Resource-Policy": "cross-origin",
        }
        if filename == "index.m3u8":
            data = speed_streamer.build_vod_manifest(job_id)
            if not data:
                raise PortalError(404, "Speed stream playlist not found.")
            return Response(data, media_type="application/vnd.apple.mpegurl", headers=headers)
        data = await speed_streamer.wait_segment(job_id, filename)
        if not data:
            raise PortalError(404, "Speed stream segment not found.")
        return Response(data, media_type="video/MP2T", headers=headers)

    @app.get("/msx/device/{secret}/hls-cache/{job_id}/{filename}")
    async def hls_cache_file(secret: str, job_id: str, filename: str):
        state.get(secret)
        headers = {
            "Access-Control-Allow-Origin": "*",
            "Cross-Origin-Resource-Policy": "cross-origin",
        }
        if filename == "index.m3u8":
            data = hls_prefetcher.get_manifest(job_id)
            if not data:
                raise PortalError(404, "Cached HLS playlist not found.")
            return Response(data, media_type="application/vnd.apple.mpegurl", headers=headers)
        if filename.startswith("seg_") and filename.endswith(".ts"):
            idx_str = filename[4:-3]
            if not idx_str.isdigit():
                raise PortalError(404, "Invalid segment name.")
            result = await hls_prefetcher.get_segment(job_id, int(idx_str))
            if not result:
                raise PortalError(404, "Cached HLS segment not found.")
            raw, media_type = result
            return Response(raw, media_type=media_type, headers=headers)
        if filename.startswith("res_"):
            result = await hls_prefetcher.get_resource(job_id, filename)
            if not result:
                raise PortalError(404, "Cached HLS resource not found.")
            raw, media_type = result
            return Response(raw, media_type=media_type, headers=headers)
        raise PortalError(404, "HLS cache file not found.")

    @app.get("/msx/device/{secret}/resume.json")
    async def resume_items(secret: str):
        device = state.get(secret)
        result = await jellyfin.json(
            "GET",
            f"/Users/{device.user_id}/Items/Resume",
            device,
            params={"Limit": 24, "MediaTypes": "Video", "Fields": "Overview,MediaSources"},
        )
        entries = []
        seen_series: set[str] = set()
        for item in result.get("Items", []):
            item_id = identifier(item.get("Id"))
            if item.get("Type") == "Episode":
                sid = str(item.get("SeriesId") or "")
                sname_key = str(item.get("SeriesName") or "").strip().lower()
                dedup_key = sname_key or sid
                if dedup_key and dedup_key in seen_series:
                    continue
                if dedup_key:
                    seen_series.add(dedup_key)
                sources = item.get("MediaSources") or []
                s = item.get("ParentIndexNumber")
                e = item.get("IndexNumber")
                ep_tag = f"S{s:02d}E{e:02d}" if isinstance(s, int) and isinstance(e, int) else ""
                series_name = item.get("SeriesName") or item.get("Name", "Episode")
                footer = f"{ep_tag} • {len(sources)} озв." if (len(sources) > 1 and ep_tag) else (ep_tag or item.get("Name", ""))
                season_id = item.get("SeasonId") or item.get("ParentId")
                if len(sources) > 1:
                    params = {"item_id": item_id}
                    if season_id:
                        params["parent_id"] = identifier(season_id)
                    action = "content:" + device_url(secret, "dubs.json", **params)
                elif season_id:
                    action = "playlist:" + device_url(
                        secret,
                        "playlist.json",
                        parent_id=identifier(season_id),
                        dub="",
                        start_id=item_id,
                    )
                else:
                    action = "content:" + device_url(secret, "detail.json", item_id=item_id)
                entry = button(series_name, action, titleFooter=text(footer, 80))
                poster_id = pick_poster_id(item)
                if poster_id:
                    entry["image"] = device_url(secret, f"image/{poster_id}")
                entries.append(entry)
            else:
                entries.extend(make_item_cards(secret, [item]))
        if not entries:
            entries = [button("Пока пусто", "info:Начните смотреть любой фильм или серию.")]
        return content("Продолжить просмотр", entries, posters=True, background=url("/msx/bg.svg"))

    @app.get("/msx/device/{secret}/nextup.json")
    async def nextup_items(secret: str):
        device = state.get(secret)
        result = await jellyfin.json(
            "GET",
            "/Shows/NextUp",
            device,
            params={
                "UserId": device.user_id,
                "Limit": 100,
                "Fields": "Overview,MediaSources,DateCreated",
            },
        )
        raw_next = sorted(
            result.get("Items", []),
            key=lambda it: str(it.get("DateCreated") or ""),
            reverse=True,
        )[:36]
        entries = []
        seen_next: set[str] = set()
        for item in raw_next:
            item_id = identifier(item.get("Id"))
            sname_key = str(item.get("SeriesName") or "").strip().lower() or str(item.get("SeriesId") or "")
            if sname_key and sname_key in seen_next:
                continue
            if sname_key:
                seen_next.add(sname_key)
            sources = item.get("MediaSources") or []
            s = item.get("ParentIndexNumber")
            e = item.get("IndexNumber")
            ep_tag = f"S{s:02d}E{e:02d}" if isinstance(s, int) and isinstance(e, int) else ""
            series_name = item.get("SeriesName") or item.get("Name", "Episode")
            footer = f"{ep_tag} • {len(sources)} озв." if (len(sources) > 1 and ep_tag) else (ep_tag or item.get("Name", ""))
            season_id = item.get("SeasonId") or item.get("ParentId")
            if len(sources) > 1:
                params = {"item_id": item_id}
                if season_id:
                    params["parent_id"] = identifier(season_id)
                entry = button(
                    series_name,
                    "content:" + device_url(secret, "dubs.json", **params),
                    titleFooter=text(footer, 80),
                )
            else:
                if season_id:
                    entry = button(
                        series_name,
                        "playlist:"
                        + device_url(
                            secret,
                            "playlist.json",
                            parent_id=identifier(season_id),
                            dub="",
                            start_id=item_id,
                        ),
                        titleFooter=text(footer, 80),
                    )
                else:
                    play_params = {"item_id": item_id, "force": "false", "subtitle": -1}
                    if sources and sources[0].get("Id"):
                        play_params["media_source_id"] = str(sources[0]["Id"])
                    target = device_url(secret, "play.json", **play_params)
                    entry = button(
                        series_name,
                        "video:resolve:" + target + "&platform={PLATFORM}&player={PLAYER}",
                        titleFooter=text(footer, 80),
                        properties=make_player_props(secret, item),
                    )
            poster_id = pick_poster_id(item)
            if poster_id:
                entry["image"] = device_url(secret, f"image/{poster_id}")
            entries.append(entry)
        if not entries:
            entries = [button("Пока пусто", "info:Нет следующих серий для просмотра.")]
        return content("Далее", entries, posters=True, background=url("/msx/bg.svg"))

    @app.get("/msx/device/{secret}/latest.json")
    async def latest_items(secret: str):
        device = state.get(secret)
        result = await jellyfin.json(
            "GET",
            f"/Users/{device.user_id}/Items",
            device,
            params={
                "SortBy": "DateCreated",
                "SortOrder": "Descending",
                "Recursive": "true",
                "IncludeItemTypes": "Movie,Series",
                "Limit": 24,
                "Fields": "Overview,MediaSources",
            },
        )
        entries = make_item_cards(secret, result.get("Items", []))
        if not entries:
            entries = [button("Пока пусто", "info:Недавно добавленных файлов нет.")]
        return content("Недавно добавленные", entries, posters=True, background=url("/msx/bg.svg"))

    @app.get("/msx/device/{secret}/home.json")
    async def home(secret: str):
        device = state.get(secret, authenticated=False)
        if not device.token:
            return content(
                "Waiting for pairing",
                [
                    button(
                        "Continue after pairing",
                        "content:" + device_url(secret, "home.json"),
                    ),
                    button("Create new code", "content:" + url("/msx/pair.json")),
                ],
            )
        result = await jellyfin.json("GET", f"/Users/{device.user_id}/Views", device)
        entries = [
            button(
                "☰ Открыть боковое меню Jellyfin",
                "menu:" + device_url(secret, "menu.json"),
                color=ACCENT,
                focus=True,
            ),
            button("▶ Продолжить просмотр", "content:" + device_url(secret, "resume.json")),
            button("★ Недавно добавленные", "content:" + device_url(secret, "latest.json")),
        ]
        entries += [
            button(
                item.get("Name", "Library"),
                "content:"
                + device_url(secret, "browse.json", parent_id=identifier(item.get("Id"))),
            )
            for item in result.get("Items", [])
        ]
        return content("Jellyfin", entries)

    @app.get("/msx/device/{secret}/browse.json")
    async def browse(
        secret: str,
        parent_id: ItemId,
        offset: Annotated[int, Query(ge=0, le=1_000_000)] = 0,
        dub: str | None = None,
    ):
        device = state.get(secret)
        identifier(parent_id)
        result = await jellyfin.json(
            "GET",
            f"/Users/{device.user_id}/Items",
            device,
            params={
                "ParentId": parent_id,
                "StartIndex": offset,
                "Limit": 500,
                "SortBy": "PremiereDate,ProductionYear,SortName",
                "SortOrder": "Descending",
                "Recursive": "false",
                "Fields": "Overview,MediaSources",
                "EnableTotalRecordCount": "true",
            },
        )
        raw_items = result.get("Items", [])
        all_episodes = bool(raw_items) and all(i.get("Type") == "Episode" for i in raw_items)
        all_seasons = bool(raw_items) and all(i.get("Type") == "Season" for i in raw_items)
        if all_episodes or all_seasons:
            raw_items = sorted(
                raw_items,
                key=lambda i: (
                    i.get("ParentIndexNumber") if isinstance(i.get("ParentIndexNumber"), int) else 9999,
                    i.get("IndexNumber") if isinstance(i.get("IndexNumber"), int) else 9999,
                    str(i.get("Name") or "").lower(),
                ),
            )
        if all_episodes:
            entries = []
            for idx_ep, item in enumerate(raw_items):
                item_id = identifier(item.get("Id"))
                sources = item.get("MediaSources") or []
                s = item.get("ParentIndexNumber")
                e = item.get("IndexNumber")
                ep_tag = f"S{s:02d}E{e:02d}" if isinstance(s, int) and isinstance(e, int) else ""
                name = item.get("Name", "Episode")
                if len(sources) > 1 and ep_tag:
                    label = f"{ep_tag} • {len(sources)} озв."
                else:
                    label = (
                        name
                        if (not ep_tag or name.upper().startswith(ep_tag))
                        else f"{ep_tag} • {name}"
                    )
                if len(sources) > 1:
                    entry = button(
                        label,
                        "content:"
                        + device_url(secret, "dubs.json", item_id=item_id, parent_id=parent_id),
                    )
                else:
                    play_params = {
                        "item_id": item_id,
                        "force": "false",
                        "subtitle": -1,
                    }
                    if sources and sources[0].get("Id"):
                        play_params["media_source_id"] = str(sources[0]["Id"])
                    if idx_ep + 1 < len(raw_items):
                        nxt_ep = raw_items[idx_ep + 1]
                        play_params["next_item_id"] = identifier(nxt_ep.get("Id"))
                        nxt_srcs = nxt_ep.get("MediaSources") or []
                        if nxt_srcs and nxt_srcs[0].get("Id"):
                            play_params["next_source_id"] = str(nxt_srcs[0]["Id"])
                    target = device_url(secret, "play.json", **play_params)
                    entry = button(
                        label,
                        "video:resolve:" + target + "&platform={PLATFORM}&player={PLAYER}",
                        playerLabel=text(label, 120),
                        properties=make_player_props(secret, item, complete_action="player:auto:next"),
                    )
                img_id = item_id
                if not item.get("ImageTags", {}).get("Primary") and item.get("SeriesId"):
                    img_id = identifier(item.get("SeriesId"))
                if item.get("ImageTags", {}).get("Primary") or item.get("SeriesPrimaryImageTag"):
                    entry["image"] = device_url(secret, f"image/{img_id}")
                entries.append(entry)
            return content("Серии", entries, posters=True, background=url("/msx/bg.svg"))
        entries = make_item_cards(secret, raw_items)
        if not entries:
            entries.append(button("No items available", "info:This folder has no available items."))
        return content("Библиотека", entries, posters=True, background=url("/msx/bg.svg"))

    @app.get("/msx/device/{secret}/playlist.json")
    async def episode_playlist(
        secret: str,
        parent_id: ItemId,
        dub: str = "",
        start_id: ItemId | None = None,
    ):
        device = state.get(secret)
        identifier(parent_id)
        season = await jellyfin.json(
            "GET",
            f"/Users/{device.user_id}/Items",
            device,
            params={
                "ParentId": parent_id,
                "Limit": 100,
                "SortBy": "ParentIndexNumber,IndexNumber,SortName",
                "SortOrder": "Ascending",
                "Fields": "Overview,MediaSources",
            },
        )
        eps = sorted(
            season.get("Items", []),
            key=lambda i: (
                i.get("ParentIndexNumber") if isinstance(i.get("ParentIndexNumber"), int) else 9999,
                i.get("IndexNumber") if isinstance(i.get("IndexNumber"), int) else 9999,
                str(i.get("Name") or "").lower(),
            ),
        )
        if start_id:
            start_idx = next(
                (
                    i
                    for i, e in enumerate(eps)
                    if e.get("Id") == start_id
                    or any(s.get("Id") == start_id for s in (e.get("MediaSources") or []))
                ),
                0,
            )
            eps = eps[start_idx:]
        matched: list[tuple[dict, str]] = []
        for ep in eps:
            srcs = ep.get("MediaSources") or []
            if dub:
                src = next(
                    (s for s in srcs if str(s.get("Name") or "").strip() == dub),
                    None,
                )
            else:
                src = srcs[0] if srcs else None
            if src and src.get("Id"):
                matched.append((ep, str(src["Id"])))
        playlist_items = []
        for idx, (ep, src_id) in enumerate(matched):
            ep_id = identifier(ep.get("Id"))
            nxt_id, nxt_src = (
                (identifier(matched[idx + 1][0].get("Id")), matched[idx + 1][1])
                if idx + 1 < len(matched)
                else (None, None)
            )
            play_params = {
                "item_id": ep_id,
                "media_source_id": src_id,
                "force": "false",
                "subtitle": -1,
            }
            if nxt_id:
                play_params["next_item_id"] = nxt_id
            if nxt_src:
                play_params["next_source_id"] = nxt_src
            target = device_url(secret, "play.json", **play_params)
            s = ep.get("ParentIndexNumber")
            e = ep.get("IndexNumber")
            ep_tag = f"S{s:02d}E{e:02d}" if isinstance(s, int) and isinstance(e, int) else ep.get("Name", "")
            label = f"{ep_tag} • {dub}" if ep_tag else dub
            playlist_items.append(
                button(
                    label,
                    "video:resolve:" + target + "&platform={PLATFORM}&player={PLAYER}",
                    playerLabel=text(label, 120),
                    properties=make_player_props(
                        secret,
                        ep,
                        complete_action="player:auto:next" if nxt_id else "player:stop",
                    ),
                )
            )
        return {"name": text(dub, 60), "items": playlist_items}

    @app.get("/msx/device/{secret}/dubs.json")
    async def episode_dubs(secret: str, item_id: ItemId, parent_id: ItemId | None = None):
        device = state.get(secret)
        identifier(item_id)
        item = await jellyfin.item(device, item_id)
        sources = item.get("MediaSources") or []
        series_name = str(item.get("SeriesName") or "").strip()
        ep_name = str(item.get("Name") or "").strip()
        s = item.get("ParentIndexNumber")
        e = item.get("IndexNumber")
        ep_tag = f"S{s:02d}E{e:02d}" if isinstance(s, int) and isinstance(e, int) else ""
        title_parts = [p for p in (ep_tag, series_name) if p]
        if ep_name and (not ep_tag or not ep_name.upper().startswith(ep_tag)):
            title_parts.append(ep_name)
        dub_headline = " • ".join(title_parts) if title_parts else "Озвучка"
        entries = []
        for idx, src in enumerate(sources):
            dname = str(src.get("Name") or f"Вариант {idx + 1}").strip()
            src_id = str(src.get("Id") or "")
            if parent_id:
                action = "playlist:" + device_url(
                    secret, "playlist.json", parent_id=parent_id, dub=dname, start_id=item_id
                )
                entries.append(
                    button(
                        dname,
                        action,
                        color=ACCENT if idx == 0 else SURFACE,
                        focus=(idx == 0),
                    )
                )
            else:
                target = device_url(
                    secret,
                    "play.json",
                    item_id=item_id,
                    media_source_id=src_id,
                    force="false",
                    subtitle=-1,
                )
                skip_props = await fetch_skip_props(
                    secret, device, item_id, start_sec=saved_resume_sec(item)
                )
                entries.append(
                    button(
                        dname,
                        "video:resolve:" + target + "&platform={PLATFORM}&player={PLAYER}",
                        color=ACCENT if idx == 0 else SURFACE,
                        focus=(idx == 0),
                        properties=make_player_props(secret, item, extra_triggers=skip_props),
                    )
                )
        return content(dub_headline, entries, background=url("/msx/bg.svg"))

    @app.get("/msx/device/{secret}/detail.json")
    async def detail(secret: str, item_id: ItemId):
        device = state.get(secret)
        identifier(item_id)
        item = await jellyfin.item(device, item_id)
        skip_triggers = await fetch_skip_props(
            secret, device, item_id, start_sec=saved_resume_sec(item)
        )

        def play_button(label, force=False, subtitle=-1, source_override=None, **extra):
            src = source_override or selected
            target = device_url(
                secret,
                "play.json",
                item_id=item_id,
                media_source_id=str(src.get("Id") or ""),
                force=str(force).lower(),
                subtitle=subtitle,
            )
            props = make_player_props(secret, item, extra_triggers=skip_triggers)
            return button(
                label,
                "video:resolve:" + target + "&platform={PLATFORM}&player={PLAYER}",
                playerLabel=text(item.get("Name")),
                properties=props,
                **extra,
            )

        page_items = []
        img_id = item_id
        if not item.get("ImageTags", {}).get("Primary") and item.get("SeriesId"):
            img_id = identifier(item.get("SeriesId"))
        has_poster = bool(
            item.get("ImageTags", {}).get("Primary") or item.get("SeriesPrimaryImageTag")
        )
        if has_poster:
            page_items.append(
                {
                    "type": "space",
                    "layout": "0,0,4,6",
                    "color": SURFACE,
                    "image": device_url(secret, f"image/{img_id}"),
                    "imageFiller": "height",
                }
            )
        left_x = 4 if has_poster else 0
        right_w = 8 if has_poster else 12
        meta_parts = []
        if item.get("ProductionYear"):
            meta_parts.append(str(item["ProductionYear"]))
        if isinstance(item.get("CommunityRating"), (int, float)):
            meta_parts.append(f"★ {item['CommunityRating']:.1f}")
        rt = item.get("RunTimeTicks")
        if isinstance(rt, int) and rt > 0:
            meta_parts.append(f"{rt // 600_000_000} мин")
        overview = text(item.get("Overview"), 500)
        page_items.append(
            {
                "type": "space",
                "layout": f"{left_x},0,{right_w},2",
                "color": SURFACE,
                "titleHeader": text(" • ".join(meta_parts) or item.get("Type", ""), 120),
                "title": text(item.get("Name", "Details"), 120),
                "titleFooter": overview or "Без описания",
            }
        )
        try:
            selected = choose_source(item, settings.max_bitrate, settings.allow_transcoding)
            half_w = right_w // 2
            page_items.append(
                play_button(
                    "▶ Смотреть",
                    layout=f"{left_x},2,{half_w},1",
                    color=ACCENT,
                    focus=True,
                )
            )
            if settings.allow_transcoding:
                page_items.append(
                    play_button(
                        "HLS транскод",
                        force=True,
                        layout=f"{left_x + half_w},2,{right_w - half_w},1",
                        color=PURPLE,
                    )
                )
            all_sources = item.get("MediaSources") or []
            if len(all_sources) > 1:
                for idx, src in enumerate(all_sources[:6], start=1):
                    src_name = text(src.get("Name") or f"Вариант {idx}", 40)
                    row = 3 + (idx - 1) // 2
                    col = left_x + ((idx - 1) % 2) * half_w
                    w = half_w if (idx - 1) % 2 == 0 else (right_w - half_w)
                    page_items.append(
                        play_button(
                            f"v{idx}: {src_name}",
                            source_override=src,
                            layout=f"{col},{row},{w},1",
                            color=SURFACE,
                        )
                    )
        except PortalError as error:
            page_items.append(
                button(
                    "Не удалось подобрать поток",
                    "info:" + text(error.message),
                    layout=f"{left_x},2,{right_w},1",
                    color=SURFACE,
                    focus=True,
                )
            )
        page = content(item.get("Name", "Details"), [])
        page["type"] = "pages"
        del page["template"]
        del page["items"]
        page["pages"] = [{"items": page_items}]
        return page

    @app.get("/msx/device/{secret}/subtitle-playback.json")
    async def subtitle_player(secret: str, item_id: ItemId, media_source_id: ItemId):
        state.get(secret)
        if original_file.enabled(settings):
            raise original_file.unsupported()
        identifier(item_id)
        identifier(media_source_id)
        original = "video:resolve:" + device_url(
            secret, "play.json", item_id=item_id, media_source_id=media_source_id
        )
        try:
            available = await subtitles.prepare(secret, item_id, media_source_id)
        except PortalError as error:
            state.get(secret)
            if error.status in {401, 403}:
                raise
            return content(
                "Subtitles unavailable",
                [
                    button("Why subtitles are unavailable", "info:" + text(error.message)),
                    button("Play without subtitles", original),
                    button("Back to details", "back"),
                ],
            )
        state.get(secret)
        return subtitle_playback(
            available,
            original,
        )

    @app.get("/subtitle-bridge.html")
    async def subtitle_bridge():
        if original_file.enabled(settings):
            raise original_file.unsupported()
        return HTMLResponse(SUBTITLE_BRIDGE)

    @app.get("/lifecycle.html")
    async def lifecycle_bridge():
        return HTMLResponse(
            Path(__file__)
            .with_name("templates")
            .joinpath("lifecycle.html")
            .read_text(encoding="utf-8")
        )

    @app.get("/lifecycle.js")
    async def lifecycle_script():
        return Response(
            Path(__file__)
            .with_name("templates")
            .joinpath("lifecycle.js")
            .read_text(encoding="utf-8"),
            media_type="application/javascript",
        )

    @app.get("/subtitle-bridge.js")
    async def subtitle_bridge_script():
        if original_file.enabled(settings):
            raise original_file.unsupported()
        return Response(
            Path(__file__)
            .with_name("templates")
            .joinpath("subtitle-bridge.js")
            .read_text(encoding="utf-8"),
            media_type="application/javascript",
        )

    @app.get("/msx/device/{secret}/play.json")
    async def play(
        secret: str,
        item_id: ItemId,
        force: bool = False,
        subtitle: Annotated[int, Query(ge=-1, le=1024)] = -1,
        media_source_id: SourceId | None = None,
        next_item_id: ItemId | None = None,
        next_source_id: SourceId | None = None,
        platform: str = "unknown",
        player: str = "unknown",
    ):
        device = state.get(secret)
        identifier(item_id)
        limit_key = "play:" + device.device_id
        state.limit(limit_key, 12)
        play_seq = speed_streamer.next_seq()
        try:
            stream_url, decision = await resolve(
                jellyfin, device, item_id, force, subtitle, media_source_id
            )
        except PortalError as error:
            record_playback_failure(device, error)
            raise
        decision.update(platform=text(platform, 80), player=text(player, 80))
        state.record(device, decision)
        lines = decision.get("display_lines") or [decision["mode"]]
        if len(lines) >= 2:
            title_short = text(lines[0], 42)
            if len(text(lines[0], 90)) > 42:
                title_short = title_short.rstrip() + "…"
            player_label = f"{{txt:{ACCENT}:{text(lines[1], 32)}}} • {title_short}"
        else:
            player_label = text(lines[0], 60)
        start_sec = 0
        if speed_streamer.speed != 1.0:
            try:
                item_info = await jellyfin.item(device, item_id)
                start_sec = saved_resume_sec(item_info)
            except Exception:
                pass
        skip_triggers = await fetch_skip_props(
            secret,
            device,
            item_id,
            next_item_id=next_item_id,
            next_source_id=next_source_id,
            start_sec=start_sec,
        )
        try:
            await jellyfin.fetch(
                "POST",
                "/Sessions/Playing",
                device,
                json={"ItemId": item_id, "MediaSourceId": media_source_id or item_id},
            )
        except Exception:
            pass
        final_url = stream_url
        if speed_streamer.speed != 1.0:
            try:
                src_input = decision.get("local_path") or stream_url
                if isinstance(src_input, str) and not src_input.startswith(("http://", "https://")) and not Path(src_input).exists():
                    src_input = stream_url
                orig_dur = float(decision.get("duration_s") or 0.0)
                job_id = await speed_streamer.start(
                    src_input,
                    speed_streamer.speed,
                    orig_duration_s=orig_dur,
                    start_sec=start_sec,
                    seq=play_seq,
                )
                if job_id is None:
                    # A newer play.json request superseded this one; do not disturb active playback
                    return wrapped({"url": stream_url, "label": player_label})
                final_url = device_url(secret, f"speed-hls/{job_id}/index.m3u8")
                player_label = f"{{txt:{PURPLE}:{speed_streamer.speed:g}x}} • {player_label}"
            except Exception as exc:
                raise PortalError(502, f"Failed to start {speed_streamer.speed:g}x stream: {exc}") from None
        else:
            if not speed_streamer.is_stale(play_seq):
                speed_streamer.stop()
            if decision.get("mode") == "DirectHLS":
                try:
                    cache_id = await hls_prefetcher.start(stream_url)
                    final_url = device_url(secret, f"hls-cache/{cache_id}/index.m3u8")
                except Exception:
                    final_url = stream_url
        payload = {"url": final_url, "label": player_label}
        if skip_triggers:
            payload["properties"] = skip_triggers
        return wrapped(payload)

    @app.get("/msx/device/{secret}/image/{item_id}")
    async def image(secret: str, item_id: str):
        device = state.get(secret)
        identifier(item_id)
        await jellyfin.item(
            device, item_id
        )  # Jellyfin image endpoints alone may not enforce library access
        upstream, raw = await jellyfin.fetch(
            "GET",
            f"/Items/{item_id}/Images/Primary",
            device,
            params={"MaxWidth": 360, "Quality": 80, "Format": "jpg"},
        )
        media_type = upstream.headers.get("content-type", "").split(";")[0]
        if media_type not in {"image/jpeg", "image/png", "image/webp"}:
            raise PortalError(502, "Unsupported image response.")
        return Response(raw, media_type=media_type)

    @app.get("/api/device/{secret}/subtitles/{item_id}/{source_id}")
    async def subtitle_catalogue(secret: str, item_id: str, source_id: str):
        if original_file.enabled(settings):
            state.get(secret)
            raise original_file.unsupported()
        return await subtitles.request(secret, item_id, source_id)

    @app.get("/api/device/{secret}/subtitles/{item_id}/{source_id}/{index}.vtt")
    async def subtitle_resource(secret: str, item_id: str, source_id: str, index: int):
        if original_file.enabled(settings):
            state.get(secret)
            raise original_file.unsupported()
        raw = await subtitles.request(secret, item_id, source_id, index)
        return Response(raw, media_type="text/vtt")

    @app.get("/api/device/{secret}/diagnostics")
    async def diagnostics_api(secret: str):
        device = state.get(secret)
        return {
            "version": "0.1.0",
            "profile": PROFILE_NAME,
            "device_verified": False,
            "expires_in_seconds": (
                None
                if math.isinf(device.expires)
                else max(0, int(device.expires - state.clock()))
            ),
            "events": device.diagnostics,
        }

    @app.get("/msx/device/{secret}/diagnostics.json")
    async def diagnostics_tv(secret: str):
        device = state.get(secret)
        entries = [
            button(
                f"Profile: {PROFILE_NAME}", "info:Experimental profile. Physical TV tests required."
            ),
            button(
                "Playback on this device is unverified",
                "info:Diagnostics record decisions, not successful decoding.",
            ),
        ]
        entries += [
            button(json.dumps(event), "info:Record the diagnostic ID with your device test.")
            for event in reversed(device.diagnostics)
        ]
        entries.append(button("Libraries", "content:" + device_url(secret, "home.json")))
        return content("Diagnostics", entries)

    @app.get("/msx/device/{secret}/disconnect.json")
    async def disconnect(secret: str):
        state.get(secret)
        return content(
            "Disconnect this TV?",
            [
                button("Confirm disconnect", "content:" + device_url(secret, "logout.json")),
                button("Cancel", "back"),
            ],
        )

    @app.get("/msx/device/{secret}/logout.json")
    async def logout(secret: str):
        device = state.get(secret)
        state.remove(secret)
        try:
            await jellyfin.logout(device)
            message = "Disconnected"
        except PortalError:
            message = "TV disconnected. Upstream logout failed; revoke this session in Jellyfin."
        return content(message, [button("Pair again", "content:" + url("/msx/pair.json"))])

    return app
