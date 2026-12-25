"""Job-Warteschlange und Track-Pipeline: laden, konvertieren, taggen, ablegen."""

from __future__ import annotations

import collections
import logging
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
from config import MAX_PARALLEL, ConfigStore, Location, Paths, Settings
from nas_storage import StorageError, TargetStatus, check_location, free_name, resolve_inside, store_file
from sources import (
    Collection, DownloadCancelled, Source, SourceError, Spotify, TrackRef, YtDlp,
    friendly_error, meta_from_info, parse_url,
)
from throttle import Bandwidth, Cancelled, Throttle, parse_rate

log = logging.getLogger("noisedock.jobs")

TrackState = Literal["pending", "searching", "downloading", "converting", "saving", "done", "skipped", "failed", "cancelled"]
JobState = Literal["queued", "reading", "running", "waiting", "done", "partial", "failed", "cancelled"]
ACTIVE_JOB_STATES: frozenset[str] = frozenset({"queued", "reading", "running", "waiting"})
MAX_FINISHED_JOBS = 50
SPEED_SAMPLES = 60  # eine Minute Verlauf für die Diagramme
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
    location: Location
    ignore_archive: bool = False
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    created: float = field(default_factory=time.time)
    state: JobState = "queued"
    title: str = ""
    message: str = ""
    tracks: list[Track] = field(default_factory=list)
    cancel: threading.Event = field(default_factory=threading.Event)
    received: int = 0
    speeds: collections.deque[int] = field(default_factory=lambda: collections.deque(maxlen=SPEED_SAMPLES))

    def summary(self) -> dict[str, Any]:
        counts = {"done": 0, "skipped": 0, "failed": 0, "cancelled": 0}
        for track in self.tracks:
            if track.state in counts:
                counts[track.state] += 1
        return {"id": self.id, "url": self.url, "source": self.source, "created": self.created, "state": self.state,
                "title": self.title or self.url, "message": self.message, "total": len(self.tracks), "counts": counts,
                "format": self.settings.output_format, "bitrate": self.settings.bitrate, "received": self.received,
                "location": self.location.name}

    def to_dict(self) -> dict[str, Any]:
        return {**self.summary(), "speeds": list(self.speeds), "tracks": [t.to_dict() for t in self.tracks]}


class JobManager:
    """Arbeitet mehrere Jobs gleichzeitig ab. Innerhalb eines Jobs laufen die Tracks nacheinander."""

    def __init__(self, paths: Paths, config: ConfigStore, accounts: AccountStore, emit: Emit, marker: str = "") -> None:
        self.paths = paths
        self.config = config
        self.accounts = accounts
        self._archives: dict[str, Archive] = {}
        self._archive_lock = threading.Lock()
        self.marker = marker
        self._emit = emit
        self._spotify = Spotify()
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()
        self._waiting: collections.deque[Job] = collections.deque()
        self._wake = threading.Condition()
        self._running = 0
        self._stopping = threading.Event()
        self._workers = [threading.Thread(target=self._work, name=f"worker-{n}", daemon=True) for n in range(MAX_PARALLEL)]
        self._bandwidth = Bandwidth()
        self._claims: set[str] = set()
        self._claim_lock = threading.Lock()
        self._store_lock = threading.Lock()
        self._received = 0
        self.speeds: collections.deque[int] = collections.deque(maxlen=SPEED_SAMPLES)

    def archive(self, location: Location) -> Archive:
        """Jeder Speicherort hat ein eigenes Archiv, damit ein Track an mehreren Orten liegen darf."""
        name = "archive.txt" if location.id == "standard" else f"archive-{location.id}.txt"
        with self._archive_lock:
            if location.id not in self._archives:
                self._archives[location.id] = Archive(self.paths.config / name)
            return self._archives[location.id]

    def check(self, location: Location, create: bool = False) -> TargetStatus:
        base = self.paths.drives().get(location.drive)
        if base is None:
            path = str(self.paths.mounts / location.drive / location.folder)
            return TargetStatus(False, f"Laufwerk „{location.drive}“ ist nicht eingehängt", path)
        return check_location(base, location.folder, "" if location.drive else self.marker, create)

    # --- Steuerung ----------------------------------------------------------------

    def start(self) -> None:
        # Reste eines abgebrochenen Laufs entfernen; hier liegen nur eigene Temp-Dateien.
        shutil.rmtree(self.paths.work / "jobs", ignore_errors=True)
        (self.paths.work / "jobs").mkdir(parents=True, exist_ok=True)
        self.apply_settings()
        for worker in self._workers:
            worker.start()
        threading.Thread(target=self._measure, name="meter", daemon=True).start()

    def stop(self) -> None:
        with self._lock:
            jobs = list(self._jobs.values())
        for job in jobs:
            job.cancel.set()
        self._stopping.set()
        with self._wake:
            self._wake.notify_all()
        deadline = time.monotonic() + 8
        for worker in self._workers:
            if worker.is_alive():
                worker.join(timeout=max(0.0, deadline - time.monotonic()))

    def apply_settings(self) -> None:
        """Limit und Anzahl gleichzeitiger Aufträge wirken sofort, auch auf laufende."""
        self._bandwidth.set_total(parse_rate(self.config.get().rate_limit))
        with self._wake:
            self._wake.notify_all()

    def _enqueue(self, job: Job) -> None:
        with self._wake:
            self._waiting.append(job)
            self._wake.notify()

    def stats(self) -> dict[str, Any]:
        return {"speeds": list(self.speeds), "received": self._received, "limit": parse_rate(self.config.get().rate_limit)}

    def _measure(self) -> None:
        """Misst jede Sekunde die tatsächlich empfangenen Bytes, wie ein Taskmanager."""
        last: dict[str, int] = {}
        moment = time.monotonic()
        idle = SPEED_SAMPLES
        while not self._stopping.wait(1.0):
            now = time.monotonic()
            elapsed, moment = now - moment, now
            with self._lock:
                active = [j for j in self._jobs.values() if j.state in ACTIVE_JOB_STATES and j.state != "queued"]
            speeds: dict[str, int] = {}
            total = 0
            for job in active:
                speed = int(max(0, job.received - last.get(job.id, 0)) / elapsed)
                total += job.received - last.get(job.id, 0)
                job.speeds.append(speed)
                speeds[job.id] = speed
            last = {job.id: job.received for job in active}
            self._received += total
            # Nach dem letzten Auftrag noch eine Minute weiterzeichnen, dann schweigen.
            idle = 0 if active else min(SPEED_SAMPLES, idle + 1)
            if idle < SPEED_SAMPLES:
                self.speeds.append(sum(speeds.values()))
                self._emit("speed", {"total": self.speeds[-1], "jobs": speeds, "received": self._received})

    def add(self, url: str, overrides: dict[str, Any] | None = None, ignore_archive: bool = False,
            location_id: str | None = None) -> Job:
        source, clean = parse_url(url)
        settings = self.config.get()
        location = settings.location(location_id)
        # Reihenfolge: allgemein, dann Vorgaben des Speicherorts, dann die Wahl im Formular.
        settings = Settings.model_validate({**settings.model_dump(), **location.overrides(), **(overrides or {})})
        job = Job(clean, source, settings, location, ignore_archive)
        with self._lock:
            self._jobs[job.id] = job
            finished = [j for j in self._jobs.values() if j.state not in ACTIVE_JOB_STATES]
            for old in finished[: max(0, len(finished) - MAX_FINISHED_JOBS)]:
                del self._jobs[old.id]
        self._emit("job", job.to_dict())
        self._enqueue(job)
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
        self._enqueue(job)
        return True

    def busy(self) -> bool:
        with self._lock:
            return any(job.state in ACTIVE_JOB_STATES for job in self._jobs.values())

    def remove_finished(self) -> None:
        with self._lock:
            for job_id in [j.id for j in self._jobs.values() if j.state not in ACTIVE_JOB_STATES]:
                del self._jobs[job_id]
        self._emit("jobs", {"jobs": self.list()})

    # --- Worker -------------------------------------------------------------------

    def _work(self) -> None:
        while True:
            with self._wake:
                self._wake.wait_for(lambda: self._stopping.is_set() or (
                    self._waiting and self._running < self.config.get().parallel_downloads))
                if self._stopping.is_set():
                    return
                job = self._waiting.popleft()
                if job.state != "queued":
                    continue
                self._running += 1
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
                with self._wake:
                    self._running -= 1
                    self._wake.notify_all()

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

    def _require_target(self, job: Job) -> Path:
        status = self.check(job.location, create=True)
        if not status.ok:
            raise StorageError(f"{job.location.name}: {status.message}")
        return Path(status.path)

    def _run_job(self, job: Job) -> None:
        settings = job.settings
        archive = self.archive(job.location)
        archive.reload()
        self._require_target(job)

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

        seen = [0]

        def progress(event: dict[str, Any]) -> None:
            if job.cancel.is_set():
                raise DownloadCancelled("Abgebrochen")
            received = int(event.get("downloaded_bytes") or (event.get("total_bytes") if event.get("status") == "finished" else 0) or 0)
            job.received += max(0, received - seen[0])
            seen[0] = 0 if event.get("status") == "finished" else received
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
            ytdlp = YtDlp(work=work, cache=self.paths.work / "cache", cookies=cookies,
                          rate_limit=parse_rate(settings.rate_limit), on_progress=progress)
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
                if not job.ignore_archive and track.ref.archive_key in archive:
                    self._set_track(job, track, "skipped", "Bereits im Archiv")
                    continue
                if contacted:
                    throttle.pause_between_tracks()
                contacted = True
                current[0] = track
                self._set_job(job, "running")
                self._process_isolated(job, track, ytdlp, throttle, work)
                current[0] = None

    def _read(self, job: Job, ytdlp: YtDlp) -> Collection:
        if job.source == "spotify":
            settings = job.settings
            return self._spotify.list(job.url, settings.spotify_client_id, settings.spotify_client_secret)
        return ytdlp.list(job.source, job.url)

    def _process_isolated(self, job: Job, track: Track, ytdlp: YtDlp, throttle: Throttle, work: Path) -> None:
        """Fehler bleiben beim Track. Nur Abbruch oder ein ausgefallenes Ziel beenden den Job."""
        claim = f"{job.location.id} {track.ref.archive_key}"
        with self._claim_lock:
            taken = claim in self._claims
            self._claims.add(claim)
        if taken:
            self._set_track(job, track, "skipped", "Lädt bereits in einem anderen Auftrag")
            return
        try:
            self._process(job, track, ytdlp, throttle, work)
        except (Cancelled, DownloadCancelled) as exc:
            raise Cancelled from exc
        except StorageError as exc:
            self._set_track(job, track, "failed", str(exc))
            log.error("Fehlgeschlagen: %s – %s", track.to_dict()["title"], exc)
            self._require_target(job)
        except Exception as exc:
            if job.cancel.is_set():
                raise Cancelled from exc
            message = friendly_error(exc)
            self._set_track(job, track, "failed", message)
            log.error("Fehlgeschlagen: %s – %s", track.to_dict()["title"], message)
            log.debug("Details", exc_info=exc)
        finally:
            with self._claim_lock:
                self._claims.discard(claim)
            for leftover in work.iterdir():
                if leftover.is_file() and leftover.name != "cookies.txt":
                    leftover.unlink(missing_ok=True)

    def _process(self, job: Job, track: Track, ytdlp: YtDlp, throttle: Throttle, work: Path) -> None:
        settings, ref = job.settings, track.ref
        root = self._require_target(job).resolve()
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
            media_url = ref.url
            info = throttle.run(lambda: ytdlp.probe(media_url), label)
            meta = meta_from_info(info, ref)
            keys.append(f"{ref.source} {info.get('id')}")
        if settings.fixed_artist:
            meta.artist = meta.album_artist = settings.fixed_artist
        track.title = f"{meta.artist} - {meta.title}" if meta.artist else meta.title

        options = naming.NameOptions(settings.name_case, settings.name_ascii, settings.name_spaces)
        relative = naming.render(settings.filename_template, meta, settings.output_format, options)
        target = resolve_inside(root, relative)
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
            fresh = fresh or ytdlp.probe(media_url)
            self._bandwidth.enter(job.id, ytdlp.set_rate_limit)
            try:
                return ytdlp.download(fresh, work)
            finally:
                self._bandwidth.leave(job.id)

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
        # Zwei parallele Aufträge dürfen nicht gleichzeitig denselben Namen vergeben.
        with self._store_lock:
            if target.exists() and settings.on_exists == "rename":
                target = free_name(target)
                track.file = target.relative_to(root).as_posix()
            store_file(output, target)
        self.archive(job.location).add(*keys)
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
