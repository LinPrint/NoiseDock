"""Job-Warteschlange und Track-Pipeline: laden, konvertieren, taggen, ablegen."""

from __future__ import annotations

import logging
import queue
import shutil
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import requests

import naming
import tagging
from accounts import AccountStore
from config import ConfigStore, Paths, Settings
from nas_storage import StorageError, check_target, free_name, resolve_inside, store_file
from sources import (
    Collection, DownloadCancelled, Source, SourceError, Spotify, TrackRef, YtDlp,
    friendly_error, meta_from_info, parse_url,
)
from throttle import Cancelled, Throttle, parse_rate

log = logging.getLogger("klangdock.jobs")

TrackState = Literal["pending", "searching", "downloading", "converting", "saving", "done", "skipped", "failed", "cancelled"]
JobState = Literal["queued", "reading", "running", "waiting", "done", "partial", "failed", "cancelled"]
ACTIVE_JOB_STATES: frozenset[str] = frozenset({"queued", "reading", "running", "waiting"})
MAX_FINISHED_JOBS = 50
MAX_COVER_BYTES = 20 * 1024**2
Emit = Callable[[str, dict[str, Any]], None]


class Archive:
    """Deduplizierung über archive.txt (eine Zeile je Track, kompatibel zu yt-dlp)."""

    def __init__(self, file: Path) -> None:
        self._file = file
        self._lock = threading.Lock()
        self._keys: set[str] = set()
        self.reload()

    def reload(self) -> None:
        with self._lock:
            try:
                lines = self._file.read_text(encoding="utf-8").splitlines()
            except FileNotFoundError:
                lines = []
            self._keys = {line.strip() for line in lines if line.strip()}

    def __contains__(self, key: str) -> bool:
        with self._lock:
            return key in self._keys

    def __len__(self) -> int:
        with self._lock:
            return len(self._keys)

    def add(self, *keys: str) -> None:
        with self._lock:
            new = [k for k in dict.fromkeys(keys) if k not in self._keys]
            if not new:
                return
            self._file.parent.mkdir(parents=True, exist_ok=True)
            with self._file.open("a", encoding="utf-8") as handle:
                handle.writelines(f"{key}\n" for key in new)
            self._keys.update(new)


@dataclass(slots=True)
class Track:
    ref: TrackRef
    index: int
    state: TrackState = "pending"
    title: str = ""
    message: str = ""
    file: str = ""
    percent: float = 0.0
    speed: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"index": self.index, "state": self.state, "title": self.title or self.ref.title, "message": self.message,
                "file": self.file, "percent": round(self.percent, 1), "speed": self.speed}


@dataclass(slots=True)
class Job:
    url: str
    source: Source
    settings: Settings
    ignore_archive: bool = False
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    created: float = field(default_factory=time.time)
    state: JobState = "queued"
    title: str = ""
    message: str = ""
    tracks: list[Track] = field(default_factory=list)
    cancel: threading.Event = field(default_factory=threading.Event)

    def summary(self) -> dict[str, Any]:
        counts = {"done": 0, "skipped": 0, "failed": 0, "cancelled": 0}
        for track in self.tracks:
            if track.state in counts:
                counts[track.state] += 1
        return {"id": self.id, "url": self.url, "source": self.source, "created": self.created, "state": self.state,
                "title": self.title or self.url, "message": self.message, "total": len(self.tracks), "counts": counts,
                "format": self.settings.output_format, "bitrate": self.settings.bitrate}

    def to_dict(self) -> dict[str, Any]:
        return {**self.summary(), "tracks": [t.to_dict() for t in self.tracks]}


class JobManager:
    """Arbeitet Jobs nacheinander ab. Ein einziger Worker, damit die Drosselung greift."""

    def __init__(self, paths: Paths, config: ConfigStore, accounts: AccountStore, emit: Emit, marker: str = "") -> None:
        self.paths = paths
        self.config = config
        self.accounts = accounts
        self.archive = Archive(paths.archive_file)
        self.marker = marker
        self._emit = emit
        self._spotify = Spotify()
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()
        self._queue: queue.Queue[Job | None] = queue.Queue()
        self._worker = threading.Thread(target=self._work, name="worker", daemon=True)

    # --- Steuerung ----------------------------------------------------------------

    def start(self) -> None:
        # Reste eines abgebrochenen Laufs entfernen; hier liegen nur eigene Temp-Dateien.
        shutil.rmtree(self.paths.work / "jobs", ignore_errors=True)
        (self.paths.work / "jobs").mkdir(parents=True, exist_ok=True)
        self._worker.start()

    def stop(self) -> None:
        with self._lock:
            jobs = list(self._jobs.values())
        for job in jobs:
            job.cancel.set()
        self._queue.put(None)
        if self._worker.is_alive():
            self._worker.join(timeout=8)

    def add(self, url: str, overrides: dict[str, Any] | None = None, ignore_archive: bool = False) -> Job:
        source, clean = parse_url(url)
        settings = self.config.get()
        if overrides:
            settings = Settings.model_validate({**settings.model_dump(), **overrides})
        job = Job(clean, source, settings, ignore_archive)
        with self._lock:
            self._jobs[job.id] = job
            finished = [j for j in self._jobs.values() if j.state not in ACTIVE_JOB_STATES]
            for old in finished[: max(0, len(finished) - MAX_FINISHED_JOBS)]:
                del self._jobs[old.id]
        self._emit("job", job.to_dict())
        self._queue.put(job)
        return job

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            return self._jobs.get(job_id)

    def list(self) -> list[dict[str, Any]]:
        with self._lock:
            jobs = list(self._jobs.values())
        return [job.to_dict() for job in reversed(jobs)]

    def cancel(self, job: Job) -> bool:
        if job.state not in ACTIVE_JOB_STATES:
            return False
        job.cancel.set()
        if job.state == "queued":
            self._finish(job)
        return True

    def retry(self, job: Job) -> bool:
        """Nimmt fehlgeschlagene und abgebrochene Tracks erneut in die Warteschlange."""
        with self._lock:
            if job.state in ACTIVE_JOB_STATES:
                return False
            open_tracks = [t for t in job.tracks if t.state in {"failed", "cancelled", "pending"}]
            if job.tracks and not open_tracks:
                return False
            for track in open_tracks:
                track.state, track.message, track.percent = "pending", "", 0.0
            job.cancel = threading.Event()
            job.state, job.message = "queued", ""
        self._emit("job", job.to_dict())
        self._queue.put(job)
        return True

    def remove_finished(self) -> None:
        with self._lock:
            for job_id in [j.id for j in self._jobs.values() if j.state not in ACTIVE_JOB_STATES]:
                del self._jobs[job_id]
        self._emit("jobs", {"jobs": self.list()})

    # --- Worker -------------------------------------------------------------------

    def _work(self) -> None:
        while (job := self._queue.get()) is not None:
            if job.state != "queued":
                continue
            try:
                self._run_job(job)
            except Cancelled:
                log.info("Job abgebrochen: %s", job.title or job.url)
            except (SourceError, StorageError) as exc:
                job.message = str(exc)
                log.error("Job gestoppt: %s", exc)
            except Exception as exc:
                job.message = friendly_error(exc)
                log.error("Job fehlgeschlagen: %s", job.message, exc_info=log.isEnabledFor(logging.DEBUG))
            finally:
                self._finish(job)

    def _finish(self, job: Job) -> None:
        for track in job.tracks:
            if track.state not in {"done", "skipped", "failed"}:
                track.state, track.speed = "cancelled", None
        states = {t.state for t in job.tracks}
        if job.cancel.is_set():
            job.state = "cancelled"
        elif job.message or not job.tracks:
            job.state = "partial" if "done" in states else "failed"
        elif states <= {"done", "skipped"}:
            job.state = "done"
        else:
            job.state = "partial" if states & {"done", "skipped"} else "failed"
        self._emit("job", job.to_dict())
        counts = job.summary()["counts"]
        log.info("Job beendet: %s – %d geladen, %d übersprungen, %d fehlgeschlagen",
                 job.title or job.url, counts["done"], counts["skipped"], counts["failed"])

    def _set_job(self, job: Job, state: JobState, message: str = "") -> None:
        job.state, job.message = state, message
        self._emit("job_state", job.summary())

    def _set_track(self, job: Job, track: Track, state: TrackState | None = None, message: str | None = None) -> None:
        if state:
            track.state = state
            if state != "downloading":
                track.speed = None
        if message is not None:
            track.message = message
        self._emit("track", {"job": job.id, "track": track.to_dict(), "counts": job.summary()["counts"]})

    def _require_target(self) -> None:
        status = check_target(self.paths.music, self.marker)
        if not status.ok:
            raise StorageError(status.message)

    def _run_job(self, job: Job) -> None:
        settings = job.settings
        self.archive.reload()
        self._require_target()

        def waiting(reason: str, seconds: float) -> None:
            if job.tracks:
                self._set_job(job, "waiting", f"{reason}: {seconds:.0f} s")

        throttle = Throttle(
            min_delay=settings.min_delay_sec, max_delay=settings.max_delay_sec, max_retries=settings.max_retries,
            backoff_base=settings.backoff_base_sec, backoff_max=settings.backoff_max_sec,
            cancel=job.cancel, on_wait=waiting,
        )
        current: list[Track | None] = [None]
        last_emit = [0.0]

        def progress(event: dict[str, Any]) -> None:
            if job.cancel.is_set():
                raise DownloadCancelled("Abgebrochen")
            track = current[0]
            if track is None or event.get("status") != "downloading":
                return
            total = event.get("total_bytes") or event.get("total_bytes_estimate")
            if total:
                track.percent = min(100.0, event.get("downloaded_bytes", 0) * 100 / total)
            track.speed = event.get("speed")
            if time.monotonic() - last_emit[0] >= 0.4:
                last_emit[0] = time.monotonic()
                self._set_track(job, track)

        with ExitStack() as stack:
            work = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=self.paths.work / "jobs")))
            # Spotify-Tracks kommen von YouTube und verwenden daher dessen Anmeldung.
            cookies = stack.enter_context(
                self.accounts.session("soundcloud" if job.source == "soundcloud" else "youtube"))
            ytdlp = self._make_ytdlp(work, cookies, parse_rate(settings.rate_limit), progress)
            stack.callback(ytdlp.close)

            if not job.tracks:
                self._set_job(job, "reading", "Link wird gelesen")
                collection = throttle.run(lambda: self._read(job, ytdlp), "Link lesen")
                if not collection.tracks:
                    raise SourceError("Der Link enthält keine ladbaren Tracks")
                job.title = collection.title
                job.tracks = [Track(ref, i) for i, ref in enumerate(collection.tracks)]
                log.info("Job gestartet: %s (%d Tracks)", job.title, len(job.tracks))
            job.state, job.message = "running", ""
            self._emit("job", job.to_dict())

            contacted = False
            for track in job.tracks:
                if track.state != "pending":
                    continue
                throttle.check()
                if not job.ignore_archive and track.ref.archive_key in self.archive:
                    self._set_track(job, track, "skipped", "Bereits im Archiv")
                    continue
                if contacted:
                    throttle.pause_between_tracks()
                contacted = True
                current[0] = track
                self._set_job(job, "running")
                self._process_isolated(job, track, ytdlp, throttle, work)
                current[0] = None

    def _make_ytdlp(self, work: Path, cookies: Path | None, rate: int | None,
                    progress: Callable[[dict[str, Any]], None]) -> YtDlp:
        return YtDlp(work=work, cache=self.paths.work / "cache", cookies=cookies, rate_limit=rate, on_progress=progress)

    def _read(self, job: Job, ytdlp: YtDlp) -> Collection:
        if job.source == "spotify":
            settings = job.settings
            return self._spotify.list(job.url, settings.spotify_client_id, settings.spotify_client_secret)
        return ytdlp.list(job.source, job.url)

    def _process_isolated(self, job: Job, track: Track, ytdlp: YtDlp, throttle: Throttle, work: Path) -> None:
        """Fehler bleiben beim Track. Nur Abbruch oder ein ausgefallenes Ziel beenden den Job."""
        try:
            self._process(job, track, ytdlp, throttle, work)
        except (Cancelled, DownloadCancelled) as exc:
            raise Cancelled from exc
        except StorageError as exc:
            self._set_track(job, track, "failed", str(exc))
            log.error("Fehlgeschlagen: %s – %s", track.to_dict()["title"], exc)
            self._require_target()
        except Exception as exc:
            if job.cancel.is_set():
                raise Cancelled from exc
            message = friendly_error(exc)
            self._set_track(job, track, "failed", message)
            log.error("Fehlgeschlagen: %s – %s", track.to_dict()["title"], message)
            log.debug("Details", exc_info=exc)
        finally:
            for leftover in work.iterdir():
                if leftover.is_file() and leftover.name != "cookies.txt":
                    leftover.unlink(missing_ok=True)

    def _process(self, job: Job, track: Track, ytdlp: YtDlp, throttle: Throttle, work: Path) -> None:
        settings, ref = job.settings, track.ref
        label = ref.title
        keys = [ref.archive_key]
        self._set_track(job, track, "searching", "")

        if ref.source == "spotify":
            meta, media_url = throttle.run(lambda: self._spotify.match(ref), label)
            info = throttle.run(lambda: ytdlp.probe(media_url), label)
            keys.append(f"youtube {info.get('id')}")
            if meta.duration and info.get("duration") and abs(meta.duration - info["duration"]) > 15:
                log.warning("%s: Länge weicht vom Spotify-Original ab (%d s statt %d s), Treffer prüfen",
                            label, info["duration"], meta.duration)
        else:
            info = throttle.run(lambda: ytdlp.probe(ref.url), label)
            meta = meta_from_info(info, ref)
            keys.append(f"{ref.source} {info.get('id')}")
        track.title = f"{meta.artist} - {meta.title}" if meta.artist else meta.title

        options = naming.NameOptions(settings.name_case, settings.name_ascii, settings.name_spaces)
        relative = naming.render(settings.filename_template, meta, settings.output_format, options)
        target = resolve_inside(self.paths.music, relative)
        track.file = relative.as_posix()
        if target.exists() and settings.on_exists == "skip" and not job.ignore_archive:
            self._set_track(job, track, "skipped", "Datei existiert bereits")
            return

        def fetch() -> Path:
            # Vor einer Wiederholung neu abfragen: Medien-Links laufen ab.
            nonlocal info
            self._set_job(job, "running")
            self._set_track(job, track, "downloading")
            fresh, info = info, None
            return ytdlp.download(fresh or ytdlp.probe(media_url if ref.source == "spotify" else ref.url), work)

        source_file = throttle.run(fetch, label)
        throttle.check()
        track.percent = 100.0
        self._set_track(job, track, "converting")
        output = work / f"output.{settings.output_format}"
        tagging.convert(source_file, output, settings.output_format, settings.bitrate)
        cover = self._cover(meta.cover_url, work, settings.crop_cover) if settings.embed_cover else None
        tagging.write_tags(output, meta, cover)
        tagging.verify(output)

        throttle.check()
        self._set_track(job, track, "saving")
        if target.exists() and settings.on_exists == "rename":
            target = free_name(target)
            track.file = target.relative_to(self.paths.music.resolve()).as_posix()
        store_file(output, target)
        self.archive.add(*keys)
        self._set_track(job, track, "done", "")
        log.info("Gespeichert: %s", track.file)

    @staticmethod
    def _cover(url: str, work: Path, crop: bool) -> bytes | None:
        """Ein fehlendes Cover ist kein Grund, den Track zu verwerfen."""
        if not url.startswith(("https://", "http://")):
            return None
        raw = work / "cover.raw"
        try:
            with requests.get(url, timeout=20, stream=True) as response:
                response.raise_for_status()
                size = 0
                with raw.open("wb") as handle:
                    for chunk in response.iter_content(65536):
                        size += len(chunk)
                        if size > MAX_COVER_BYTES:
                            raise ValueError("Cover zu gross")
                        handle.write(chunk)
            return tagging.prepare_cover(raw, work / "cover.jpg", crop)
        except (requests.RequestException, tagging.ConversionError, OSError, ValueError) as exc:
            log.warning("Cover konnte nicht übernommen werden: %s", exc)
            return None
