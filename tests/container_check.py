"""Rauchtest gegen den laufenden Container: Status, yt-dlp-Update und Rollback (braucht PyPI)."""

import json
import sys
import time
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8080"


def call(path, method="GET", body=None):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(f"{BASE}/api/{path}", data, {"X-Requested-With": "noisedock", "Content-Type": "application/json"}, method=method)
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.load(response)


def wait_history(result, seconds=120):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            history = call("update")["history"]
            if history and history[0]["result"] != "failed" and history[0]["result"] == result:
                return history[0]
            assert not history or history[0]["result"] != "failed", history[0]
        except OSError:
            pass  # Neustart läuft
        time.sleep(1)
    raise SystemExit(f"Kein Ergebnis „{result}“ innerhalb von {seconds} s")


status = call("status")
assert status["ffmpeg"]["ok"], status["ffmpeg"]
assert all(place["status"]["ok"] for place in status["locations"]), status["locations"]
older = next(r["version"] for r in call("update/ytdlp/releases")["releases"] if r["older"])
call("update/ytdlp", "POST", {"version": older})
print("Update:", wait_history("ok"))
call("update/rollback", "POST")
print("Rollback:", wait_history("rollback"))
