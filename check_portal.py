"""Automated contract & regression smoke check for the live Jellyfin MSX portal."""

import json
import sys
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8090"
FAILS: list[str] = []


def fetch(path: str, method: str = "GET") -> dict:
    req = urllib.request.Request(BASE + path, method=method)
    with urllib.request.urlopen(req, timeout=8) as resp:
        assert resp.status == 200, f"{path}: HTTP {resp.status}"
        return json.loads(resp.read().decode("utf-8"))


def check(cond: bool, msg: str):
    if cond:
        print(f"  [OK]   {msg}")
    else:
        print(f"  [FAIL] {msg}")
        FAILS.append(msg)


def main():
    print(f"Checking Jellyfin MSX portal at {BASE}...\n")

    start = fetch("/msx/start.json")
    check(start.get("parameter", "").startswith("menu:"), "start.json opens menu directly (persistent session)")

    pair = fetch("/msx/pair.json")
    check(pair.get("type") in ("pages", "list") and pair.get("ready", {}).get("action", "").startswith("menu:"), "pair.json returns valid MSX content with ready->menu redirect")

    menu = fetch("/msx/device/local-tv/menu.json")
    labels = [m.get("label", "") for m in menu.get("menu", [])]
    check("Продолжить" in labels and "Далее" in labels and "Недавние" in labels, "Sidebar has Продолжить, Далее, Недавние")
    check(any(lbl.startswith("Скорость:") for lbl in labels), "Sidebar has Скорость selector")

    for name, ep in [("resume", "/msx/device/local-tv/resume.json"), ("nextup", "/msx/device/local-tv/nextup.json"), ("latest", "/msx/device/local-tv/latest.json")]:
        data = fetch(ep)
        check(data.get("type") == "list", f"{name}.json uses vertical list scroll")
        check(data.get("template", {}).get("layout") == "0,0,2,3", f"{name}.json uses 6x2 poster layout (0,0,2,3)")

    speed = fetch("/msx/device/local-tv/speed.json")
    check(len(speed.get("items", [])) == 3, "speed.json offers 3 speeds (1.0x, 1.25x, 1.5x)")

    # Verify progress.json accepts POST and returns data: null
    nextup = fetch("/msx/device/local-tv/nextup.json")
    sample_item = None
    for it in nextup.get("items", []):
        act = it.get("action", "")
        if "item_id=" in act:
            sample_item = act.split("item_id=", 1)[1].split("&", 1)[0]
            break
        if "start_id=" in act:
            sample_item = act.split("start_id=", 1)[1].split("&", 1)[0]
            break

    if sample_item:
        prog = fetch(f"/msx/device/local-tv/progress.json?item_id={sample_item}&sec=60", method="POST")
        check(prog.get("response", {}).get("status") == 200 and prog.get("response", {}).get("data") == {}, "POST progress.json returns 200 with empty data object")

        skip = fetch(f"/msx/device/local-tv/skip.json?item_id={sample_item}&only=Intro")
        check(skip.get("flag") == "skip-prompt", "skip.json sets flag=skip-prompt")
        check(skip.get("transparent") in (1, 2, True), "skip.json uses transparent panel")

    req_bg = urllib.request.Request(BASE + "/msx/bg.svg")
    with urllib.request.urlopen(req_bg, timeout=5) as resp:
        check(resp.status == 200 and "svg" in resp.headers.get("Content-Type", ""), "bg.svg serves Jellyfin theme background")

    print("\n" + ("ALL CHECKS PASSED." if not FAILS else f"FAILED {len(FAILS)} CHECK(S)."))
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
