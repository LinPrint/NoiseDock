"""FastAPI-Server: REST-Endpunkte, Live-Stream (SSE) und Web-UI."""

from __future__ import annotations

import asyncio
import base64
import binascii
import collections
import json
import logging
import logging.handlers
import os
import secrets
import sys
import tempfile
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any

import yt_dlp
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field, ValidationError

import naming
import tagging
from accounts import SERVICES, AccountError, AccountStore, Service
from config import BITRATES, FORMATS, LOSSLESS_FORMATS, MAX_PARALLEL, RATE_PRESETS, THEMES, AudioFormat, Bitrate, ConfigStore, Paths
from downloader import Job, JobManager
from sources import SourceError, friendly_error, library, soundcloud_profile
from updater import CHECK_INTERVAL, Component, UpdateError, Updater
from version import VERSION

BASE = Path(__file__).resolve().parent
MAX_LINKS = 200
RESTART_CODE = 75  # Zeichen an launcher.py: neu starten
CONFIRM_AFTER = 5
log = logging.getLogger("noisedock")


class EventBus:
    """Verteilt Ereignisse aus Worker-Threads an alle offenen SSE-Verbindungen."""

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._clients: set[asyncio.Queue[str | None]] = set()
        self._lock = threading.Lock()
        self.logs: collections.deque[dict[str, Any]] = collections.deque(maxlen=500)

    def attach(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def subscribe(self) -> asyncio.Queue[str | None]:
        client: asyncio.Queue[str | None] = asyncio.Queue(maxsize=1000)
        with self._lock:
            self._clients.add(client)
        return client

    def unsubscribe(self, client: asyncio.Queue[str | None]) -> None:
        with self._lock:
            self._clients.discard(client)

    def emit(self, event: str, data: dict[str, Any]) -> None:
        if event == "log":
            self.logs.append(data)
        if self._loop is None or self._loop.is_closed():
            return
        message = format_sse(event, data)
        try:
            self._loop.call_soon_threadsafe(self._deliver, message)
        except RuntimeError:
            pass  # Der Server wird gerade beendet

    def close(self) -> None:
        self._deliver(None)

    def _deliver(self, message: str | None) -> None:
        with self._lock:
            clients = list(self._clients)
        for client in clients:
            if client.full():
                # Zu langsamer Browser: trennen, EventSource verbindet neu und erhält den Gesamtstand.
                while not client.empty():
                    client.get_nowait()
                client.put_nowait(None)
                self.unsubscribe(client)
            else:
                client.put_nowait(message)


def format_sse(event: str, data: Any) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


class BusLogHandler(logging.Handler):
    def __init__(self, bus: EventBus) -> None:
        super().__init__(logging.INFO)
        self._bus = bus

    def emit(self, record: logging.LogRecord) -> None:
        self._bus.emit("log", {"time": record.created, "level": record.levelname, "message": record.getMessage()})


def setup_logging(paths: Paths, bus: EventBus) -> None:
    root = logging.getLogger("noisedock")
    root.handlers.clear()
    root.setLevel(logging.DEBUG if os.environ.get("LOG_LEVEL", "").upper() == "DEBUG" else logging.INFO)
    root.propagate = False
    formatter = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    try:
        paths.logs.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.handlers.RotatingFileHandler(
            paths.logs / "noisedock.log", maxBytes=2 * 1024**2, backupCount=5, encoding="utf-8"))
    except OSError as exc:
        print(f"Logdatei nicht beschreibbar, es wird nur auf die Konsole protokolliert: {exc}")
    for handler in handlers:
        handler.setFormatter(formatter)
        root.addHandler(handler)
    root.addHandler(BusLogHandler(bus))


# --- Anfragemodelle ---------------------------------------------------------------


class JobRequest(BaseModel):
    urls: list[str] = Field(min_length=1, max_length=MAX_LINKS)
    output_format: AudioFormat | None = None
    bitrate: Bitrate | None = None
    ignore_archive: bool = False
    location: str | None = Field(default=None, max_length=16)


class PreviewRequest(BaseModel):
    template: str = Field(max_length=300)
    output_format: AudioFormat = "mp3"
    name_case: naming.NameCase = "keep"
    name_ascii: bool = False
    name_spaces: naming.SpaceMode = "keep"


class CookieRequest(BaseModel):
    cookies: str = Field(min_length=1, max_length=2_000_000)


class UpdateRequest(BaseModel):
    version: str = Field(min_length=1, max_length=40)


class TokenRequest(BaseModel):
    token: str = Field(min_length=1, max_length=600)


# --- App --------------------------------------------------------------------------


def _package_version(name: str) -> str:
    try:
        return version(name)
    except PackageNotFoundError:
        return "fehlt"


def create_app(paths: Paths | None = None) -> FastAPI:
    paths = paths or Paths()
    bus = EventBus()
    setup_logging(paths, bus)
    config = ConfigStore(paths.config_file)
    accounts = AccountStore(paths.auth_dir, paths.login_profile)
    marker = os.environ.get("NAS_MARKER_FILE", "").strip()
    jobs = JobManager(paths, config, accounts, bus.emit, marker)
    updater = Updater(paths.updates_dir, paths.config_file, os.environ.get("UPDATE_REPO") or "LinPrint/noisedock",
                      os.environ.get("UPDATE_TOKEN", ""), bus.emit)
    password = os.environ.get("APP_PASSWORD", "")
    username = os.environ.get("APP_USER", "") or "admin"
    ffmpeg: dict[str, str | None] = {"version": None}

    def system_status() -> dict[str, Any]:
        settings = config.get()
        locations = [{**entry.model_dump(), "is_default": entry.id == settings.location().id, "archived": len(jobs.archive(entry)),
                      "status": jobs.check(entry).to_dict()} for entry in settings.locations]
        return {
            "app_version": VERSION,
            "stats": jobs.stats(),
            "ffmpeg": {"ok": bool(ffmpeg["version"]), "version": ffmpeg["version"]},
            "locations": locations,
            "drives": [{"id": key, "path": str(path)} for key, path in paths.drives().items()],
            "versions": {"yt-dlp": _package_version("yt-dlp"), "spotdl": _package_version("spotdl")},
            "accounts": account_status(),
            "updates": [c["label"] for c in updater.info(config.get().update_channel)["components"].values() if c["available"]],
        }

    def account_status() -> dict[str, Any]:
        return {
            "services": {service: accounts.status(service) for service in SERVICES},
            "browser": {
                "ready": accounts.browser_available(),
                "url": os.environ.get("LOGIN_BROWSER_URL", ""),
                "port": os.environ.get("LOGIN_BROWSER_PORT", ""),
            },
        }

    async def update_loop() -> None:
        """Bestätigt ein frisches Update und sucht danach einmal täglich nach neuen Versionen."""
        await asyncio.sleep(CONFIRM_AFTER)
        await asyncio.to_thread(updater.confirm)
        while True:
            if config.get().update_check:
                await asyncio.to_thread(updater.check)
                bus.emit("update", updater.info(config.get().update_channel)["progress"])
            await asyncio.sleep(CHECK_INTERVAL)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        bus.attach(asyncio.get_running_loop())
        ffmpeg["version"] = await asyncio.to_thread(tagging.ffmpeg_version)
        if ffmpeg["version"]:
            log.info("ffmpeg %s bereit", ffmpeg["version"])
        else:
            log.error("ffmpeg oder ffprobe fehlt, Konvertierung ist nicht möglich")
        for entry in config.get().locations:
            target = await asyncio.to_thread(jobs.check, entry)
            log.log(logging.INFO if target.ok else logging.ERROR, "Speicherort %s (%s): %s", entry.name, target.path, target.message)
        jobs.start()
        background = asyncio.create_task(update_loop())
        try:
            yield
        finally:
            background.cancel()
            bus.close()
            await asyncio.to_thread(jobs.stop)

    app = FastAPI(title="NoiseDock", version=VERSION, lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.jobs, app.state.bus, app.state.config, app.state.accounts = jobs, bus, config, accounts
    app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")
    templates = app.state.templates = Jinja2Templates(directory=BASE / "templates")

    def authorized(request: Request) -> bool:
        if not password:
            return True
        scheme, _, encoded = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "basic":
            return False
        try:
            user, _, given = base64.b64decode(encoded, validate=True).decode("utf-8").partition(":")
        except (binascii.Error, UnicodeDecodeError):
            return False
        # Beide Vergleiche immer ausführen, damit die Laufzeit nichts verrät.
        user_ok = secrets.compare_digest(user.encode(), username.encode())
        return secrets.compare_digest(given.encode(), password.encode()) and user_ok

    @app.middleware("http")
    async def guard(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        if request.url.path != "/api/health" and not authorized(request):
            return Response("Anmeldung erforderlich", 401, {"WWW-Authenticate": 'Basic realm="NoiseDock", charset="UTF-8"'})
        # Fremde Webseiten können diesen Header nicht ohne CORS-Freigabe setzen (CSRF-Schutz).
        if request.method not in {"GET", "HEAD"} and request.headers.get("x-requested-with") != "noisedock":
            return JSONResponse({"detail": "Anfrage abgelehnt"}, 403)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
            "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
        )
        if not request.url.path.startswith("/static"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_request: Request, exc: RequestValidationError) -> JSONResponse:
        # Eingaben nie zurückspiegeln, sie könnten Tokens enthalten.
        fields = ", ".join(str(e["loc"][-1]) for e in exc.errors())
        return JSONResponse({"detail": f"Ungültige Eingabe: {fields}"}, 422)

    def find_job(job_id: str) -> Job:
        job = jobs.get(job_id)
        if job is None:
            raise HTTPException(404, "Job nicht gefunden")
        return job

    # --- Seiten und Status --------------------------------------------------------

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request) -> Response:
        return templates.TemplateResponse(request, "index.html", {
            "version": VERSION, "default_theme": config.get().default_theme,
        })

    @app.get("/api/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/status")
    def status() -> dict[str, Any]:
        return system_status()

    @app.get("/api/events")
    async def events(request: Request) -> StreamingResponse:
        async def stream() -> AsyncIterator[str]:
            client = bus.subscribe()
            try:
                yield "retry: 3000\n\n"
                yield format_sse("snapshot", {"jobs": jobs.list(), "stats": jobs.stats(), "logs": list(bus.logs)})
                while not await request.is_disconnected():
                    try:
                        message = await asyncio.wait_for(client.get(), timeout=15)
                    except TimeoutError:
                        yield ": ping\n\n"
                        continue
                    if message is None:
                        return
                    yield message
            finally:
                bus.unsubscribe(client)

        return StreamingResponse(stream(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no"})

    # --- Konfiguration ------------------------------------------------------------

    @app.get("/api/config")
    def read_config() -> dict[str, Any]:
        return {
            "settings": config.get().public_dict(),
            "options": {
                "formats": FORMATS, "lossless": LOSSLESS_FORMATS, "bitrates": BITRATES, "themes": THEMES,
                "rate_presets": RATE_PRESETS, "max_parallel": MAX_PARALLEL, "templates": naming.TEMPLATE_PRESETS, "fields": naming.FIELDS,
            },
        }

    @app.put("/api/config")
    def write_config(changes: dict[str, Any]) -> dict[str, Any]:
        try:
            settings = config.update(changes)
            jobs.apply_settings()
            return {"settings": settings.public_dict()}
        except ValidationError as exc:
            error = exc.errors()[0]
            limits = error.get("ctx") or {}
            message = {
                "greater_than_equal": f"Wert ist zu klein, mindestens {limits.get('ge')}",
                "less_than_equal": f"Wert ist zu gross, höchstens {limits.get('le')}",
                "value_error": error["msg"].removeprefix("Value error, "),
            }.get(error["type"], f"Ungültiger Wert bei {error['loc'][0] if error['loc'] else 'Einstellungen'}")
            raise HTTPException(422, message) from exc
        except OSError as exc:
            log.error("Konfiguration nicht speicherbar: %s", exc)
            raise HTTPException(500, "Konfiguration konnte nicht gespeichert werden. Rechte des Config-Volumes prüfen.") from exc

    @app.post("/api/naming/preview")
    def naming_preview(body: PreviewRequest) -> dict[str, Any]:
        options = naming.NameOptions(body.name_case, body.name_ascii, body.name_spaces)
        try:
            return {"names": naming.preview(body.template, body.output_format, options)}
        except naming.TemplateError as exc:
            raise HTTPException(422, str(exc)) from exc

    # --- Jobs ---------------------------------------------------------------------

    @app.post("/api/jobs")
    def create_jobs(body: JobRequest) -> dict[str, Any]:
        if not ffmpeg["version"]:
            raise HTTPException(503, "ffmpeg fehlt, es sind keine Downloads möglich")
        settings = config.get()
        if body.location and body.location not in {entry.id for entry in settings.locations}:
            raise HTTPException(422, "Diesen Speicherort gibt es nicht mehr")
        location = settings.location(body.location)
        target = jobs.check(location)
        if not target.ok:
            raise HTTPException(503, f"Speicherort „{location.name}“ nicht bereit: {target.message}")
        overrides = {k: v for k in ("output_format", "bitrate") if (v := getattr(body, k)) is not None}
        created: list[str] = []
        errors: list[dict[str, str]] = []
        for url in dict.fromkeys(u.strip() for u in body.urls if u.strip()):
            try:
                created.append(jobs.add(url, overrides, body.ignore_archive, location.id).id)
            except SourceError as exc:
                errors.append({"url": url[:300], "message": str(exc)})
        return {"created": created, "errors": errors}

    @app.post("/api/jobs/{job_id}/cancel")
    def cancel_job(job_id: str) -> dict[str, bool]:
        return {"ok": jobs.cancel(find_job(job_id))}

    @app.post("/api/jobs/{job_id}/retry")
    def retry_job(job_id: str) -> dict[str, bool]:
        if not jobs.retry(find_job(job_id)):
            raise HTTPException(409, "Es gibt keine offenen Tracks, oder der Job läuft noch")
        return {"ok": True}

    @app.delete("/api/jobs")
    def clear_jobs() -> dict[str, bool]:
        jobs.remove_finished()
        return {"ok": True}

    # --- Updates ------------------------------------------------------------------

    def restart() -> None:
        app.state.restart_requested = True
        if server := getattr(app.state, "server", None):
            server.should_exit = True

    def update_action(action: Callable[[], None]) -> dict[str, bool]:
        if jobs.busy():
            raise HTTPException(409, "Es läuft noch ein Auftrag. Bitte abwarten oder abbrechen, das Update startet NoiseDock neu.")
        try:
            action()
        except UpdateError as exc:
            raise HTTPException(409, str(exc)) from exc
        except OSError as exc:
            raise HTTPException(500, "Update-Ordner ist nicht beschreibbar. Rechte des Config-Volumes prüfen.") from exc
        return {"ok": True}

    @app.get("/api/update")
    def update_info(check: bool = False) -> dict[str, Any]:
        if check:
            updater.check(force=True)
        return updater.info(config.get().update_channel)

    @app.get("/api/update/{component}/releases")
    def update_releases(component: Component) -> dict[str, Any]:
        return {"releases": updater.releases(component, config.get().update_channel)}

    @app.post("/api/update/rollback")
    def update_rollback() -> dict[str, bool]:
        return update_action(lambda: updater.rollback(restart))

    @app.post("/api/update/{component}")
    def update_install(component: Component, body: UpdateRequest) -> dict[str, bool]:
        return update_action(lambda: updater.start(component, body.version, config.get().update_channel, restart))

    # --- Konten -------------------------------------------------------------------

    def account_action(action: Callable[[], None]) -> dict[str, Any]:
        try:
            action()
        except AccountError as exc:
            raise HTTPException(422, str(exc)) from exc
        except OSError as exc:
            raise HTTPException(500, "Anmeldung konnte nicht gespeichert werden. Rechte des Config-Volumes prüfen.") from exc
        return account_status()

    @app.post("/api/accounts/{service}/browser")
    def login_browser(service: Service) -> dict[str, Any]:
        return account_action(lambda: accounts.import_from_browser(service))

    @app.post("/api/accounts/{service}/cookies")
    def login_cookies(service: Service, body: CookieRequest) -> dict[str, Any]:
        return account_action(lambda: accounts.import_cookies(service, body.cookies))

    @app.post("/api/accounts/soundcloud/token")
    def login_token(body: TokenRequest) -> dict[str, Any]:
        return account_action(lambda: accounts.import_token(body.token))

    @app.delete("/api/accounts/{service}")
    def logout(service: Service) -> dict[str, Any]:
        return account_action(lambda: accounts.logout(service))

    def with_account(service: Service, action: Callable[[Path], Any]) -> Any:
        """Führt eine Abfrage mit der gespeicherten Anmeldung aus."""
        if not accounts.status(service)["logged_in"]:
            raise HTTPException(409, "Nicht angemeldet")
        try:
            with accounts.session(service) as cookies:
                return action(cookies)
        except Exception as exc:
            log.warning("%s-Konto: %s", service, friendly_error(exc))
            raise HTTPException(502, friendly_error(exc)) from exc

    @app.post("/api/accounts/{service}/test")
    def test_login(service: Service) -> dict[str, str]:
        def probe(cookies: Path) -> str:
            options = {"quiet": True, "no_warnings": True, "extract_flat": True, "playlist_items": "1",
                       "socket_timeout": 20, "cookiefile": str(cookies), "logger": logging.getLogger("yt-dlp-test")}
            with yt_dlp.YoutubeDL(options) as ydl:
                if service == "soundcloud":
                    return f"Angemeldet als {soundcloud_profile(ydl).get('username') or 'SoundCloud-Konto'}"
                # „Videos, die ich mag“ ist nur mit gültiger Anmeldung lesbar.
                ydl.extract_info("https://www.youtube.com/playlist?list=LL", download=False)
                return "Anmeldung funktioniert"

        return {"message": with_account(service, probe)}

    @app.get("/api/accounts/{service}/playlists")
    def list_playlists(service: Service) -> dict[str, Any]:
        return {"playlists": with_account(service, lambda cookies: library(service, cookies))}

    return app


def selftest() -> None:
    """Prüft in einer Wegwerf-Umgebung, ob diese Version samt yt-dlp startfähig ist."""
    with tempfile.TemporaryDirectory() as temp:
        for name in ("MUSIC_DIR", "CONFIG_DIR", "LOG_DIR", "WORK_DIR", "LOGIN_PROFILE_DIR", "MOUNTS_DIR"):
            os.environ[name] = str(Path(temp) / name.lower())
        application = create_app()
        application.state.templates.get_template("index.html")
        for name in ("app.js", "styles.css"):
            (BASE / "static" / name).read_bytes()
        with yt_dlp.YoutubeDL({"quiet": True, "allowed_extractors": ["youtube.*", "soundcloud.*"]}):
            pass
    print(json.dumps({"app": VERSION, "ytdlp": _package_version("yt-dlp")}))


def main() -> int:
    import uvicorn

    if "--selftest" in sys.argv:
        selftest()
        return 0
    os.umask(int(os.environ.get("UMASK") or "002", 8))
    print(f"NoiseDock {VERSION} startet ({time.strftime('%Y-%m-%d %H:%M')})", flush=True)
    application = create_app()
    server = uvicorn.Server(uvicorn.Config(
        application, host=os.environ.get("APP_HOST", "0.0.0.0"), port=int(os.environ.get("APP_PORT") or 8080),
        log_level="warning", timeout_graceful_shutdown=3,
    ))
    application.state.server = server
    server.run()
    if not server.started:
        return 1
    return RESTART_CODE if getattr(application.state, "restart_requested", False) else 0


if __name__ == "__main__":
    sys.exit(main())
