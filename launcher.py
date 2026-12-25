"""Startet NoiseDock und überwacht Updates. Liegt nur im Image und wird nie von Updates verändert.

Updates liegen im Config-Volume neben dem Image-Stand:
    updates/app/<version>/       NoiseDock-Code aus einem GitHub-Release
    updates/ytdlp/<version>/     yt-dlp von PyPI
    updates/state.json           was aktiv ist

Startet eine neue Version dreimal nicht sauber, gilt wieder der vorherige Stand.
Bewusst nur Standardbibliothek.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any

IMAGE_DIR = Path(__file__).resolve().parent
UPDATES = Path(os.environ.get("CONFIG_DIR") or "/data/config") / "updates"
STATE = UPDATES / "state.json"
RESTART_CODE = 75
MAX_STARTS = 3
CONFIRM_TIMEOUT = float(os.environ.get("UPDATE_CONFIRM_TIMEOUT") or 90)
HISTORY_LIMIT = 50


def image_versions() -> dict[str, str]:
    match = re.search(r'^VERSION = "([^"]+)"', (IMAGE_DIR / "version.py").read_text(encoding="utf-8"), re.MULTILINE)
    try:
        ytdlp = version("yt-dlp")
    except PackageNotFoundError:
        ytdlp = ""
    return {"app": match[1] if match else "0", "ytdlp": ytdlp}


def read_state() -> dict[str, Any]:
    try:
        state = json.loads(STATE.read_text(encoding="utf-8"))
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def write_state(state: dict[str, Any]) -> None:
    temp = STATE.with_suffix(".tmp")
    temp.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
    temp.replace(STATE)


def entry(state: dict[str, Any], component: str) -> str | None:
    value = state.get(component)
    return value if isinstance(value, str) and re.fullmatch(r"[0-9A-Za-z.-]+", value) else None


def prepare(images: dict[str, str]) -> dict[str, Any]:
    """Prüft den Stand vor dem Start und rollt ein fehlerhaftes Update zurück."""
    state = read_state()
    if not state:
        return state
    before = json.dumps(state)
    for component, image in images.items():
        # Neues Image gebaut: Dessen Stand gilt, alte Overlays werden nicht mehr verwendet.
        if (state.get("base") or {}).get(component) != image:
            state[component], state["previous"], state["pending"] = None, None, None
        value = entry(state, component)
        if value and not (UPDATES / component / value).is_dir():
            state[component] = None
    state["base"] = images
    pending = state.get("pending")
    if pending:
        pending["starts"] = int(pending.get("starts", 0)) + 1
        if pending["starts"] > MAX_STARTS:
            previous = state.get("previous") or {}
            for component in images:
                state[component] = previous.get(component)
            state["previous"], state["pending"] = None, None
            state["history"] = [{
                "time": time.time(), "component": pending.get("component"), "from": pending.get("to"), "to": pending.get("from"),
                "result": "auto-rollback", "note": f"Neue Version ist nach {MAX_STARTS} Versuchen nicht sauber gestartet",
            }, *state.get("history", [])][:HISTORY_LIMIT]
            print("NoiseDock: Update zurückgerollt, vorherige Version wird gestartet", flush=True)
    if json.dumps(state) != before:
        write_state(state)
    return state


def main() -> int:
    images = image_versions()
    child: subprocess.Popen[bytes] | None = None
    stopping = threading.Event()

    def forward(signum: int, _frame: object) -> None:
        stopping.set()
        if child and child.poll() is None:
            child.send_signal(signum)

    signal.signal(signal.SIGTERM, forward)
    signal.signal(signal.SIGINT, forward)

    while True:
        try:
            state = prepare(images)
        except OSError as exc:
            print(f"NoiseDock: Update-Stand nicht lesbar, starte Image-Version: {exc}", flush=True)
            state = {}
        app, ytdlp = entry(state, "app"), entry(state, "ytdlp")
        directory = UPDATES / "app" / app if app else IMAGE_DIR
        environment = {**os.environ, "NOISEDOCK_LAUNCHER": "1", "NOISEDOCK_IMAGE": json.dumps(images)}
        environment.pop("PYTHONPATH", None)
        if ytdlp:
            environment["PYTHONPATH"] = str(UPDATES / "ytdlp" / ytdlp)
        if stopping.is_set():
            return 0
        child = subprocess.Popen([sys.executable, str(directory / "app.py")], cwd=directory, env=environment)
        if stopping.is_set():
            child.terminate()

        if state.get("pending"):
            deadline = time.monotonic() + CONFIRM_TIMEOUT
            while child.poll() is None and not stopping.is_set() and read_state().get("pending"):
                if time.monotonic() > deadline:
                    print("NoiseDock: Neue Version meldet sich nicht, Neustart", flush=True)
                    child.kill()
                    break
                time.sleep(0.5)
        code = child.wait()
        if stopping.is_set():
            return 0
        if code == RESTART_CODE:
            continue
        if read_state().get("pending"):
            time.sleep(1)
            continue
        return code if code >= 0 else 1


if __name__ == "__main__":
    sys.exit(main())
