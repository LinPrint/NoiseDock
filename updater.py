"""Updates für NoiseDock (GitHub-Releases) und yt-dlp (PyPI).

Ablauf: laden, Prüfsumme vergleichen, Selbsttest in einem eigenen Prozess, umschalten, neu starten.
Das Umschalten und der automatische Rollback liegen in launcher.py.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from collections.abc import Callable
from importlib.metadata import version
from pathlib import Path, PurePosixPath
from typing import Any, Literal

import requests

from version import RUNTIME, VERSION

log = logging.getLogger("noisedock.update")

Component = Literal["app", "ytdlp"]
COMPONENTS: tuple[Component, ...] = ("app", "ytdlp")
LABELS: dict[str, str] = {"app": "NoiseDock", "ytdlp": "yt-dlp"}
_VERSION = re.compile(r"\d+(?:\.\d+){1,3}(?:[.-]?(?:dev|rc|beta|alpha|post|a|b)\.?\d*)?")
_PRERELEASE = re.compile(r"dev|rc|beta|alpha|\d[ab]\d", re.IGNORECASE)
CACHE_SECONDS = 600
CHECK_INTERVAL = 24 * 3600
MAX_DOWNLOAD = 50 * 1024**2
MAX_UNPACKED = 100 * 1024**2
HISTORY_LIMIT = 50


class UpdateError(Exception):
    """Update nicht möglich; die Meldung ist für Benutzer gedacht."""


def version_key(value: str) -> tuple[tuple[int, ...], int]:
    """Sortierschlüssel. Vorabversionen stehen vor der gleichnamigen fertigen Version."""
    main = re.split(r"[-.]?(?:dev|rc|beta|alpha|post|a|b)", value, maxsplit=1)[0]
    numbers = [int(part) for part in main.split(".") if part.isdigit()]
    while numbers and numbers[-1] == 0:
        numbers.pop()
    return tuple(numbers), 0 if _PRERELEASE.search(value) else 1


def same_version(first: str, second: str) -> bool:
    """yt-dlp nennt sich mal 2026.06.09 und mal 2026.6.9."""
    return version_key(first) == version_key(second)


class Updater:
    def __init__(self, directory: Path, config_file: Path, repo: str, token: str, emit: Callable[[str, dict[str, Any]], None]) -> None:
        self._dir = directory
        self._state_file = directory / "state.json"
        self._config_file = config_file
        self.repo = repo if re.fullmatch(r"[\w.-]+/[\w.-]+", repo) else ""
        self._token = token
        self._emit = emit
        self._lock = threading.Lock()
        self._busy = False
        self._releases: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._errors: dict[str, str] = {}
        self._checked: float | None = None
        self._progress: dict[str, Any] = {"running": False, "component": "", "target": "", "percent": 0, "step": "", "error": ""}
        self.supported = os.environ.get("NOISEDOCK_LAUNCHER") == "1"
        try:
            self._image: dict[str, str] = json.loads(os.environ.get("NOISEDOCK_IMAGE", "{}"))
        except ValueError:
            self._image = {}

    # --- Zustand ------------------------------------------------------------------

    def _state(self) -> dict[str, Any]:
        try:
            state = json.loads(self._state_file.read_text(encoding="utf-8"))
            return state if isinstance(state, dict) else {}
        except (OSError, ValueError):
            return {}

    def _write(self, state: dict[str, Any]) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        temp = self._state_file.with_suffix(".tmp")
        temp.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
        temp.replace(self._state_file)

    @staticmethod
    def current(component: Component) -> str:
        return VERSION if component == "app" else version("yt-dlp")

    def confirm(self) -> None:
        """Wird aufgerufen, sobald die neue Version läuft. Erst dann gilt das Update als gelungen."""
        with self._lock:
            state = self._state()
            pending = state.get("pending")
            if not pending:
                return
            state["pending"] = None
            self._record(state, pending["component"], pending["from"], pending["to"], pending.get("kind", "ok"))
            self._write(state)
            self._prune(state)
        log.info("%s %s läuft", LABELS[pending["component"]], pending["to"])

    @staticmethod
    def _record(state: dict[str, Any], component: str, old: str, new: str, result: str, note: str = "") -> None:
        item = {"time": time.time(), "component": component, "from": old, "to": new, "result": result, "note": note}
        state["history"] = [item, *state.get("history", [])][:HISTORY_LIMIT]

    def _prune(self, state: dict[str, Any]) -> None:
        """Behält nur den aktiven und den vorherigen Stand."""
        previous = state.get("previous") or {}
        for component in COMPONENTS:
            keep = {state.get(component), previous.get(component)}
            folder = self._dir / component
            if folder.is_dir():
                for child in folder.iterdir():
                    if child.name not in keep:
                        shutil.rmtree(child, ignore_errors=True)

    def info(self, channel: str) -> dict[str, Any]:
        state = self._state()
        components = {}
        for component in COMPONENTS:
            current = self.current(component)
            latest = next(iter(self._visible(component, channel)), None)
            components[component] = {
                "label": LABELS[component], "current": current, "image": self._image.get(component, current),
                "latest": latest["version"] if latest else "",
                "available": bool(latest and version_key(latest["version"]) > version_key(current)),
                "notes": latest["notes"] if latest else "", "url": latest["url"] if latest else "",
                "error": self._errors.get(component, ""),
            }
        return {
            "supported": self.supported, "repo": self.repo, "channel": channel, "checked": self._checked, "components": components,
            "can_rollback": bool(state.get("previous")) and not state.get("pending"),
            "previous": self._names(state.get("previous") or {}) if state.get("previous") else {},
            "history": state.get("history", []), "progress": dict(self._progress),
        }

    def _names(self, stand: dict[str, Any]) -> dict[str, str]:
        return {component: stand.get(component) or self._image.get(component, "") for component in COMPONENTS}

    # --- Prüfen -------------------------------------------------------------------

    def _get(self, url: str, accept: str = "application/json") -> requests.Response:
        headers = {"Accept": accept, "User-Agent": f"NoiseDock/{VERSION}"}
        if self._token and url.startswith("https://api.github.com/"):
            headers["Authorization"] = f"Bearer {self._token}"
        return requests.get(url, headers=headers, timeout=30, stream=True)

    def _fetch(self, component: Component) -> list[dict[str, Any]]:
        if component == "ytdlp":
            response = self._get("https://pypi.org/pypi/yt-dlp/json")
            response.raise_for_status()
            found = [
                {"version": name, "date": files[0]["upload_time"][:10], "prerelease": bool(_PRERELEASE.search(name)), "notes": "",
                 "url": "https://github.com/yt-dlp/yt-dlp/releases"}
                for name, files in response.json()["releases"].items()
                if _VERSION.fullmatch(name) and files and not files[0].get("yanked")
            ]
            return sorted(found, key=lambda r: version_key(r["version"]), reverse=True)[:30]
        if not self.repo:
            raise UpdateError("Kein GitHub-Repository eingetragen (UPDATE_REPO)")
        response = self._get(f"https://api.github.com/repos/{self.repo}/releases?per_page=30", "application/vnd.github+json")
        if response.status_code == 404:
            raise UpdateError(f"Das Repository {self.repo} ist nicht erreichbar: noch nicht angelegt, oder privat ohne UPDATE_TOKEN")
        if response.status_code in {403, 429}:
            raise UpdateError("GitHub begrenzt gerade die Abfragen. Bitte in einer Stunde nochmals versuchen.")
        response.raise_for_status()
        found = []
        for release in response.json():
            name = str(release.get("tag_name") or "").lstrip("vV")
            assets = {a["name"]: a["url"] for a in release.get("assets", [])}
            package = f"noisedock-{name}.zip"
            if release.get("draft") or not _VERSION.fullmatch(name) or package not in assets or f"{package}.sha256" not in assets:
                continue
            found.append({"version": name, "date": str(release.get("published_at") or "")[:10], "url": release.get("html_url", ""),
                          "prerelease": bool(release.get("prerelease")), "notes": str(release.get("body") or "")[:4000],
                          "package": assets[package], "checksum": assets[f"{package}.sha256"]})
        return sorted(found, key=lambda r: version_key(r["version"]), reverse=True)

    def check(self, force: bool = False) -> None:
        """Fragt GitHub und PyPI ab; ein Fehler beim einen betrifft das andere nicht."""
        for component in COMPONENTS:
            cached = self._releases.get(component)
            if cached and not force and time.time() - cached[0] < CACHE_SECONDS:
                continue
            try:
                self._releases[component] = (time.time(), self._fetch(component))
                self._errors.pop(component, None)
            except UpdateError as exc:
                self._errors[component] = str(exc)
            except (requests.RequestException, KeyError, ValueError, TypeError) as exc:
                log.debug("Update-Prüfung", exc_info=exc)
                self._errors[component] = f"{'GitHub' if component == 'app' else 'PyPI'} ist gerade nicht erreichbar"
        self._checked = time.time()

    def _visible(self, component: Component, channel: str) -> list[dict[str, Any]]:
        releases = self._releases.get(component, (0.0, []))[1]
        return [r for r in releases if channel == "test" or not r["prerelease"]]

    def releases(self, component: Component, channel: str) -> list[dict[str, Any]]:
        self.check()
        current = self.current(component)
        return [{**{k: r[k] for k in ("version", "date", "prerelease", "notes", "url")}, "installed": same_version(r["version"], current),
                 "older": version_key(r["version"]) < version_key(current)} for r in self._visible(component, channel)]

    # --- Installieren -------------------------------------------------------------

    def start(self, component: Component, target: str, channel: str, restart: Callable[[], None]) -> None:
        if not self.supported:
            raise UpdateError("Updates über die Weboberfläche gibt es nur im Docker-Container")
        self.check()
        release = next((r for r in self._visible(component, channel) if r["version"] == target), None)
        if release is None:
            raise UpdateError("Diese Version ist im gewählten Kanal nicht verfügbar")
        if same_version(target, self.current(component)):
            raise UpdateError("Diese Version ist bereits installiert")
        self._begin(component, target)
        threading.Thread(target=self._install, args=(component, release, restart), name="update", daemon=True).start()

    def rollback(self, restart: Callable[[], None]) -> None:
        with self._lock:
            state = self._state()
            previous = state.get("previous")
            if not self.supported or not previous or state.get("pending"):
                raise UpdateError("Es gibt keine vorherige Version")
            component = next((c for c in COMPONENTS if previous.get(c) != state.get(c)), "app")
            names = self._names(previous)
            state["pending"] = {"component": component, "from": self.current(component), "to": names[component], "starts": 0, "kind": "rollback"}
            state["previous"] = {c: state.get(c) for c in COMPONENTS}
            for item in COMPONENTS:
                state[item] = previous.get(item)
            self._write(state)
        log.info("Rollback auf %s %s", LABELS[component], names[component])
        restart()

    def _begin(self, component: str, target: str) -> None:
        with self._lock:
            if self._busy:
                raise UpdateError("Es läuft bereits ein Update")
            self._busy = True
        self._report(running=True, component=component, target=target, percent=0, step="Wird vorbereitet", error="")

    def _report(self, **changes: Any) -> None:
        self._progress = {**self._progress, **changes}
        self._emit("update", dict(self._progress))

    def _install(self, component: Component, release: dict[str, Any], restart: Callable[[], None]) -> None:
        target = release["version"]
        folder = self._dir / component / target
        staging = self._dir / component / f".neu-{target}"
        try:
            shutil.rmtree(staging, ignore_errors=True)
            staging.mkdir(parents=True)
            self._report(percent=10, step="Wird heruntergeladen")
            if component == "app":
                self._unpack(release, staging)
            else:
                self._pip(target, staging)
            self._report(percent=60, step="Selbsttest")
            self._selftest(component, staging, target)
            self._report(percent=85, step="Einstellungen werden gesichert")
            if self._config_file.exists():
                shutil.copy2(self._config_file, self._dir / "config-vor-update.json")
            shutil.rmtree(folder, ignore_errors=True)
            staging.replace(folder)
            with self._lock:
                state = self._state()
                old = {c: state.get(c) for c in COMPONENTS}
                state.update({"base": self._image, component: target, "previous": old, "pending": {
                    "component": component, "from": self.current(component), "to": target, "starts": 0}})
                self._write(state)
            log.info("%s %s installiert, Neustart", LABELS[component], target)
            self._report(running=False, percent=100, step="Neustart")
            restart()
        except Exception as exc:
            message = str(exc) if isinstance(exc, UpdateError) else "Download fehlgeschlagen" if isinstance(exc, requests.RequestException) else "Unerwarteter Fehler, Details im Protokoll"
            log.error("Update auf %s %s fehlgeschlagen: %s", LABELS[component], target, exc)
            shutil.rmtree(staging, ignore_errors=True)
            with self._lock:
                state = self._state()
                state.setdefault("base", self._image)
                self._record(state, component, self.current(component), target, "failed", message)
                self._write(state)
            self._report(running=False, step="Fehlgeschlagen", error=message)
        finally:
            self._busy = False

    def _download(self, url: str) -> bytes:
        with self._get(url, "application/octet-stream") as response:
            response.raise_for_status()
            data = bytearray()
            for chunk in response.iter_content(65536):
                data += chunk
                if len(data) > MAX_DOWNLOAD:
                    raise UpdateError("Das Paket ist unerwartet gross")
        return bytes(data)

    def _unpack(self, release: dict[str, Any], staging: Path) -> None:
        expected = self._download(release["checksum"]).decode("ascii", "replace").split()[:1]
        data = self._download(release["package"])
        if not expected or hashlib.sha256(data).hexdigest() != expected[0].lower():
            raise UpdateError("Die Prüfsumme stimmt nicht, das Paket wurde verworfen")
        unpack_zip(data, staging)
        text = (staging / "version.py").read_text(encoding="utf-8") if (staging / "version.py").exists() else ""
        found = re.search(r'^VERSION = "([^"]+)"', text, re.MULTILINE)
        runtime = re.search(r"^RUNTIME = (\d+)", text, re.MULTILINE)
        if not found or found[1] != release["version"] or not runtime:
            raise UpdateError("Das Paket enthält nicht die erwartete Version")
        if int(runtime[1]) != RUNTIME:
            raise UpdateError("Diese Version braucht ein neues Docker-Image. Auf dem Host: git pull, dann docker compose up -d --build")

    def _pip(self, target: str, staging: Path) -> None:
        """Nur yt-dlp und das dazu passende Zusatzpaket; beide sind reines Python."""
        response = self._get(f"https://pypi.org/pypi/yt-dlp/{target}/json")
        response.raise_for_status()
        packages = [f"yt-dlp=={target}"]
        for requirement in response.json()["info"].get("requires_dist") or []:
            if match := re.match(r"yt-dlp-ejs\s*\(?==\s*([\w.]+)", requirement):
                packages.append(f"yt-dlp-ejs=={match[1]}")
                break
        self._run([sys.executable, "-m", "pip", "install", "--quiet", "--no-deps", "--only-binary", ":all:", "--no-cache-dir",
                   "--disable-pip-version-check", "--target", str(staging), *packages], "Installation über pip fehlgeschlagen")

    def _selftest(self, component: Component, staging: Path, target: str) -> None:
        directory = staging if component == "app" else Path(__file__).resolve().parent
        environment = dict(os.environ)
        if component == "ytdlp":
            environment["PYTHONPATH"] = str(staging)
        output = self._run([sys.executable, str(directory / "app.py"), "--selftest"], "Der Selbsttest ist fehlgeschlagen", environment)
        result = json.loads(output.strip().splitlines()[-1])
        if not same_version(str(result.get(component)), target):
            raise UpdateError("Der Selbsttest meldet eine andere Version")

    @staticmethod
    def _run(command: list[str], failure: str, environment: dict[str, str] | None = None) -> str:
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=300, check=False, env=environment, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise UpdateError(failure) from exc
        if result.returncode != 0:
            log.error("%s: %s", failure, result.stderr.strip()[-1500:])
            raise UpdateError(f"{failure}. Die bisherige Version bleibt aktiv.")
        return result.stdout


def unpack_zip(data: bytes, target: Path) -> None:
    """Entpackt nur harmlose Pfade und normale Dateien."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise UpdateError("Das Paket ist beschädigt") from exc
    with archive:
        items = [i for i in archive.infolist() if not i.is_dir()]
        if sum(i.file_size for i in items) > MAX_UNPACKED:
            raise UpdateError("Das Paket ist unerwartet gross")
        for item in items:
            path = PurePosixPath(item.filename)
            is_link = (item.external_attr >> 16) & 0o170000 == 0o120000
            if path.is_absolute() or ".." in path.parts or "\\" in item.filename or is_link:
                raise UpdateError("Das Paket enthält unzulässige Pfade")
            destination = target / path
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(archive.read(item))
