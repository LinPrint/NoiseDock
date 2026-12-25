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
from config import BITRATES, FORMATS, LOSSLESS_FORMATS, RATE_PRESETS, THEMES, AudioFormat, Bitrate, ConfigStore, Paths
from downloader import Job, JobManager
from nas_storage import check_target
from sources import SourceError, friendly_error

BASE = Path(__file__).resolve().parent
APP_VERSION = "1.0.0"
MAX_LINKS = 50
log = logging.getLogger("klangdock")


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
    root = logging.getLogger("klangdock")
    root.handlers.clear()
    root.setLevel(logging.DEBUG if os.environ.get("LOG_LEVEL", "").upper() == "DEBUG" else logging.INFO)
    root.propagate = False
    formatter = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    try:
        paths.logs.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.handlers.RotatingFileHandler(
            paths.logs / "klangdock.log", maxBytes=2 * 1024**2, backupCount=5, encoding="utf-8"))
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


class PreviewRequest(BaseModel):
    template: str = Field(max_length=300)
    output_format: AudioFormat = "mp3"
    name_case: naming.NameCase = "keep"
    name_ascii: bool = False
    name_spaces: naming.SpaceMode = "keep"


class CookieRequest(BaseModel):
    cookies: str = Field(min_length=1, max_length=2_000_000)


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
    password = os.environ.get("APP_PASSWORD", "")
    username = os.environ.get("APP_USER", "") or "admin"
    ffmpeg: dict[str, str | None] = {"version": None}

    def system_status() -> dict[str, Any]:
        target = check_target(paths.music, marker)
        return {
            "app_version": APP_VERSION,
            "ffmpeg": {"ok": bool(ffmpeg["version"]), "version": ffmpeg["version"]},
            "target": target.to_dict(),
            "archive_count": len(jobs.archive),
            "versions": {"yt-dlp": _package_version("yt-dlp"), "spotdl": _package_version("spotdl")},
            "accounts": account_status(),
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

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        bus.attach(asyncio.get_running_loop())
        ffmpeg["version"] = await asyncio.to_thread(tagging.ffmpeg_version)
        if ffmpeg["version"]:
            log.info("ffmpeg %s bereit", ffmpeg["version"])
        else:
            log.error("ffmpeg oder ffprobe fehlt, Konvertierung ist nicht möglich")
        target = await asyncio.to_thread(check_target, paths.music, marker)
        log.log(logging.INFO if target.ok else logging.ERROR, "Ziel %s: %s", target.path, target.message)
        jobs.start()
        try:
            yield
        finally:
            bus.close()
            await asyncio.to_thread(jobs.stop)

    app = FastAPI(title="Klangdock", version=APP_VERSION, lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.jobs, app.state.bus, app.state.config, app.state.accounts = jobs, bus, config, accounts
    app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")
    templates = Jinja2Templates(directory=BASE / "templates")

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
            return Response("Anmeldung erforderlich", 401, {"WWW-Authenticate": 'Basic realm="Klangdock", charset="UTF-8"'})
        # Fremde Webseiten können diesen Header nicht ohne CORS-Freigabe setzen (CSRF-Schutz).
        if request.method not in {"GET", "HEAD"} and request.headers.get("x-requested-with") != "klangdock":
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
            "version": APP_VERSION, "default_theme": config.get().default_theme,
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
                yield format_sse("snapshot", {"jobs": jobs.list(), "logs": list(bus.logs)})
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
                "rate_presets": RATE_PRESETS, "templates": naming.TEMPLATE_PRESETS, "fields": naming.FIELDS,
            },
        }

    @app.put("/api/config")
    def write_config(changes: dict[str, Any]) -> dict[str, Any]:
        try:
            return {"settings": config.update(changes).public_dict()}
        except ValidationError as exc:
            error = exc.errors()[0]
            message = error["msg"].removeprefix("Value error, ")
            location = f"{error['loc'][0]}: " if error["loc"] and error["type"] != "value_error" else ""
            raise HTTPException(422, f"{location}{message}") from exc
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
        target = check_target(paths.music, marker)
        if not target.ok:
            raise HTTPException(503, f"Ziel nicht bereit: {target.message}")
        overrides = {k: v for k in ("output_format", "bitrate") if (v := getattr(body, k)) is not None}
        created: list[str] = []
        errors: list[dict[str, str]] = []
        for url in dict.fromkeys(u.strip() for u in body.urls if u.strip()):
            try:
                created.append(jobs.add(url, overrides, body.ignore_archive).id)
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

    @app.post("/api/accounts/{service}/test")
    def test_login(service: Service) -> dict[str, str]:
        try:
            if service == "soundcloud":
                return {"message": f"Angemeldet als {accounts.test_soundcloud()}"}
            if not accounts.status("youtube")["logged_in"]:
                raise AccountError("Nicht angemeldet")
            with accounts.session("youtube") as cookies:
                # „Videos, die ich mag“ ist nur mit gültiger Anmeldung lesbar.
                options = {"quiet": True, "no_warnings": True, "extract_flat": True, "playlist_items": "1",
                           "socket_timeout": 20, "cookiefile": str(cookies), "logger": logging.getLogger("yt-dlp-test")}
                with yt_dlp.YoutubeDL(options) as ydl:
                    ydl.extract_info("https://www.youtube.com/playlist?list=LL", download=False)
            return {"message": "Anmeldung funktioniert"}
        except AccountError as exc:
            raise HTTPException(422, str(exc)) from exc
        except Exception as exc:
            log.warning("YouTube-Login konnte nicht bestätigt werden: %s", friendly_error(exc))
            raise HTTPException(502, f"YouTube konnte die Anmeldung nicht bestätigen: {friendly_error(exc)}") from exc

    return app


def main() -> None:
    import uvicorn

    os.umask(int(os.environ.get("UMASK", "002"), 8))
    started = time.strftime("%Y-%m-%d %H:%M")
    print(f"Klangdock {APP_VERSION} startet ({started})")
    uvicorn.run(create_app(), host=os.environ.get("APP_HOST", "0.0.0.0"), port=int(os.environ.get("APP_PORT") or 8080),
                log_level="warning", timeout_graceful_shutdown=3)


if __name__ == "__main__":
    main()
