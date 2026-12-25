"""Persistente Konfiguration (config.json) und Umgebungs-Pfade."""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

import naming
from nas_storage import sanitize_component
from throttle import parse_rate

log = logging.getLogger("noisedock.config")

AudioFormat = Literal["mp3", "flac", "wav", "m4a", "ogg"]
Bitrate = Literal["auto", "96k", "128k", "160k", "192k", "256k", "320k"]
Theme = Literal["dark", "grey", "light"]

FORMATS: tuple[str, ...] = ("mp3", "flac", "wav", "m4a", "ogg")
LOSSLESS_FORMATS: tuple[str, ...] = ("flac", "wav")
BITRATES: tuple[str, ...] = ("auto", "96k", "128k", "160k", "192k", "256k", "320k")
THEMES: tuple[str, ...] = ("dark", "grey", "light")
RATE_PRESETS: tuple[str, ...] = ("", "500K", "1M", "2M", "5M")
MAX_PARALLEL = 6
SECRET_PLACEHOLDER = "********"


def _env_path(name: str, default: str) -> Path:
    return Path(os.environ.get(name) or default)


class Paths:
    """Alle Pfade im Container; über Umgebungsvariablen übersteuerbar."""

    def __init__(self) -> None:
        self.music: Path = _env_path("MUSIC_DIR", "/data/music")
        self.mounts: Path = _env_path("MOUNTS_DIR", "/data/targets")
        self.config: Path = _env_path("CONFIG_DIR", "/data/config")
        self.logs: Path = _env_path("LOG_DIR", "/app/logs")
        self.work: Path = _env_path("WORK_DIR", "/tmp/noisedock")
        self.login_profile: Path = _env_path("LOGIN_PROFILE_DIR", "/data/login-browser")

    @property
    def config_file(self) -> Path:
        return self.config / "config.json"

    @property
    def archive_file(self) -> Path:
        return self.config / "archive.txt"

    def drives(self) -> dict[str, Path]:
        """Musikordner ("") und alle zusätzlich unter /data/targets eingehängten Ordner."""
        found = {"": self.music}
        try:
            found.update({p.name: p for p in sorted(self.mounts.iterdir()) if p.is_dir() and not p.name.startswith(".")})
        except OSError:
            pass
        return found

    @property
    def updates_dir(self) -> Path:
        return self.config / "updates"

    @property
    def auth_dir(self) -> Path:
        return self.config / "auth"


class Location(BaseModel):
    """Fester Speicherort. Leere Vorgaben übernehmen die allgemeinen Einstellungen."""

    model_config = ConfigDict(extra="ignore")

    id: str = Field(pattern=r"^[a-z0-9]{1,16}$")
    name: str = Field(max_length=40)
    drive: str = Field(default="", max_length=100)
    folder: str = Field(default="", max_length=300)
    output_format: AudioFormat | None = None
    bitrate: Bitrate | None = None
    filename_template: str = ""
    fixed_artist: str = Field(default="", max_length=200)

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Der Speicherort braucht einen Namen")
        return value.strip()

    @field_validator("drive")
    @classmethod
    def _check_drive(cls, value: str) -> str:
        if "/" in value or value.startswith("."):
            raise ValueError("Ungültiges Laufwerk")
        return value

    @field_validator("folder")
    @classmethod
    def _check_folder(cls, value: str) -> str:
        parts = [part.strip() for part in value.replace("\\", "/").split("/") if part.strip()]
        if any(part in {".", ".."} for part in parts):
            raise ValueError("Im Unterordner sind . und .. nicht erlaubt")
        return "/".join(sanitize_component(part) for part in parts)

    @field_validator("filename_template")
    @classmethod
    def _check_template(cls, value: str) -> str:
        return naming.validate_template(value) if value.strip() else ""

    def overrides(self) -> dict[str, Any]:
        """Nur die Werte, die an diesem Ort fest vorgegeben sind."""
        return {key: value for key in ("output_format", "bitrate", "filename_template", "fixed_artist") if (value := getattr(self, key))}


class Settings(BaseModel):
    """Alle in der Web-UI änderbaren Einstellungen."""

    model_config = ConfigDict(extra="ignore")

    locations: list[Location] = Field(default_factory=lambda: [Location(id="standard", name="Musik")], min_length=1, max_length=20)
    default_location: str = "standard"

    output_format: AudioFormat = "mp3"
    bitrate: Bitrate = "320k"
    embed_cover: bool = True
    crop_cover: bool = True

    filename_template: str = naming.DEFAULT_TEMPLATE
    name_case: naming.NameCase = "keep"
    name_ascii: bool = False
    name_spaces: naming.SpaceMode = "keep"
    fixed_artist: str = Field(default="", max_length=200)
    on_exists: Literal["skip", "rename", "overwrite"] = "skip"

    parallel_downloads: int = Field(default=3, ge=1, le=MAX_PARALLEL)
    rate_limit: str = "2M"
    min_delay_sec: float = Field(default=3.0, ge=0, le=3600)
    max_delay_sec: float = Field(default=10.0, ge=0, le=3600)
    max_retries: int = Field(default=4, ge=0, le=10)
    backoff_base_sec: float = Field(default=15.0, ge=1, le=600)
    backoff_max_sec: float = Field(default=600.0, ge=1, le=7200)

    default_theme: Theme = "dark"

    update_channel: Literal["stable", "test"] = "stable"
    update_check: bool = True

    spotify_client_id: str = Field(default="", max_length=128)
    spotify_client_secret: str = Field(default="", max_length=128)

    @field_validator("rate_limit")
    @classmethod
    def _check_rate(cls, value: str) -> str:
        value = value.strip().upper()
        parse_rate(value)
        return value

    @field_validator("filename_template")
    @classmethod
    def _check_template(cls, value: str) -> str:
        return naming.validate_template(value)

    @field_validator("spotify_client_id", "spotify_client_secret")
    @classmethod
    def _check_credential(cls, value: str) -> str:
        value = value.strip()
        if value and not re.fullmatch(r"[A-Za-z0-9]+", value):
            raise ValueError("Nur Buchstaben und Ziffern erlaubt")
        return value

    def location(self, location_id: str | None = None) -> Location:
        wanted = location_id or self.default_location
        return next((entry for entry in self.locations if entry.id == wanted), self.locations[0])

    @model_validator(mode="after")
    def _check_ranges(self) -> "Settings":
        if len({entry.id for entry in self.locations}) != len(self.locations):
            raise ValueError("Speicherorte müssen eindeutig sein")
        if len({entry.name.casefold() for entry in self.locations}) != len(self.locations):
            raise ValueError("Es gibt bereits einen Speicherort mit diesem Namen")
        if self.default_location not in {entry.id for entry in self.locations}:
            self.default_location = self.locations[0].id
        if self.max_delay_sec < self.min_delay_sec:
            raise ValueError("Die maximale Pause muss mindestens so lang sein wie die minimale")
        if self.backoff_max_sec < self.backoff_base_sec:
            raise ValueError("Das Backoff-Maximum muss mindestens so gross sein wie der Startwert")
        return self

    def public_dict(self) -> dict[str, Any]:
        """Für die API: das Spotify-Secret wird nie ausgegeben."""
        data = self.model_dump()
        if data["spotify_client_secret"]:
            data["spotify_client_secret"] = SECRET_PLACEHOLDER
        return data


class ConfigStore:
    """Thread-sicheres Laden und atomares Speichern der config.json."""

    def __init__(self, file: Path) -> None:
        self._file = file
        self._lock = threading.Lock()
        self._settings = self._load()

    def _load(self) -> Settings:
        if not self._file.exists():
            return Settings()
        try:
            return Settings.model_validate_json(self._file.read_text(encoding="utf-8"))
        except (OSError, ValidationError, ValueError) as exc:
            backup = self._file.with_suffix(".json.defekt")
            log.error("config.json ist ungültig, Standardwerte werden verwendet (Kopie: %s): %s", backup.name, exc)
            try:
                self._file.replace(backup)
            except OSError:
                log.warning("Defekte config.json konnte nicht gesichert werden")
            return Settings()

    def get(self) -> Settings:
        with self._lock:
            return self._settings.model_copy()

    def update(self, changes: dict[str, Any]) -> Settings:
        """Übernimmt Teil-Änderungen. Wirft ValidationError bei ungültigen Werten."""
        with self._lock:
            merged = self._settings.model_dump()
            merged.update(changes)
            if merged.get("spotify_client_secret") == SECRET_PLACEHOLDER:
                merged["spotify_client_secret"] = self._settings.spotify_client_secret
            settings = Settings.model_validate(merged)
            write_private(self._file, json.dumps(settings.model_dump(), indent=2, ensure_ascii=False) + "\n")
            self._settings = settings
            return settings.model_copy()


def write_private(path: Path, content: str) -> None:
    """Schreibt eine Datei atomar mit Rechten 0600."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())
    temp.replace(path)
