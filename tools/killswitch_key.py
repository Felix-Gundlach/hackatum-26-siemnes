"""Map keys (USB keyboard, foot switch, presenter) to Wavebreaker kill switches (wavebreaker.md §7.4).

    WB_URL=http://127.0.0.1:8080 KILLSWITCH_TOKEN=... python tools/killswitch_key.py

Keys: a = AI stop, A = reset AI stop, p = plant safe, P = reset plant safe,
      1..9, 0 = rack_safe for racks 1..10, q = quit. Rack keys toggle engage/reset.
Reads single key presses from the terminal (POSIX); standard library only.
"""

from __future__ import annotations

import json
import os
import sys
import termios
import tty
import urllib.request

URL = os.getenv("WB_URL", "http://127.0.0.1:8080").rstrip("/")
TOKEN = os.getenv("KILLSWITCH_TOKEN", "")


def call(switch: str, action: str, rack: int | None = None) -> str:
    body = {"switch": switch, "action": action, **({"rack": rack} if rack else {})}
    req = urllib.request.Request(f"{URL}/wb/killswitch", data=json.dumps(body).encode(), method="POST",
                                 headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=3) as r:
            return json.loads(r.read()).get("status", "?")
    except Exception as exc:  # noqa: BLE001 - print and keep listening
        return f"error: {exc}"


def main() -> None:
    if not TOKEN:
        sys.exit("set KILLSWITCH_TOKEN")
    engaged: set[int] = set()
    keys = {"a": ("ai_stop", "engage"), "A": ("ai_stop", "reset"),
            "p": ("plant_safe", "engage"), "P": ("plant_safe", "reset")}
    print(__doc__.split("\n\n")[1])
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd)
        while True:
            ch = sys.stdin.read(1)
            if ch == "q":
                break
            if ch in keys:
                print(ch, *keys[ch], "->", call(*keys[ch]), flush=True)
            elif ch.isdigit():
                rack = 10 if ch == "0" else int(ch)
                action = "reset" if rack in engaged else "engage"
                result = call("rack_safe", action, rack)
                if result in ("engaged", "reset"):
                    (engaged.add if action == "engage" else engaged.discard)(rack)
                print(f"rack_safe {rack} {action} -> {result}", flush=True)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


if __name__ == "__main__":
    main()
