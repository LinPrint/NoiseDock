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
from throttle import parse_rate

log = logging.getLogger("klangdock.config")

AudioFormat = Literal["mp3", "flac", "wav", "m4a", "ogg"]
Bitrate = Literal["auto", "96k", "128k", "160k", "192k", "256k", "320k"]
Theme = Literal["dark", "grey", "light"]

FORMATS: tuple[str, ...] = ("mp3", "flac", "wav", "m4a", "ogg")
LOSSLESS_FORMATS: tuple[str, ...] = ("flac", "wav")
BITRATES: tuple[str, ...] = ("auto", "96k", "128k", "160k", "192k", "256k", "320k")
THEMES: tuple[str, ...] = ("dark", "grey", "light")
RATE_PRESETS: tuple[str, ...] = ("", "500K", "1M", "2M", "5M")
SECRET_PLACEHOLDER = "********"


def _env_path(name: str, default: str) -> Path:
    return Path(os.environ.get(name) or default)


class Paths:
    """Alle Pfade im Container; über Umgebungsvariablen übersteuerbar."""

    def __init__(self) -> None:
        self.music: Path = _env_path("MUSIC_DIR", "/data/music")
        self.config: Path = _env_path("CONFIG_DIR", "/data/config")
        self.logs: Path = _env_path("LOG_DIR", "/app/logs")
        self.work: Path = _env_path("WORK_DIR", "/tmp/klangdock")
        self.login_profile: Path = _env_path("LOGIN_PROFILE_DIR", "/data/login-browser")

    @property
    def config_file(self) -> Path:
        return self.config / "config.json"

    @property
    def archive_file(self) -> Path:
        return self.config / "archive.txt"

    @property
    def auth_dir(self) -> Path:
        return self.config / "auth"


class Settings(BaseModel):
    """Alle in der Web-UI änderbaren Einstellungen."""

    model_config = ConfigDict(extra="ignore")

    output_format: AudioFormat = "mp3"
    bitrate: Bitrate = "320k"
    embed_cover: bool = True
    crop_cover: bool = True

    filename_template: str = naming.DEFAULT_TEMPLATE
    name_case: naming.NameCase = "keep"
    name_ascii: bool = False
    name_spaces: naming.SpaceMode = "keep"
    on_exists: Literal["skip", "rename", "overwrite"] = "skip"

    rate_limit: str = "2M"
    min_delay_sec: float = Field(default=3.0, ge=0, le=3600)
    max_delay_sec: float = Field(default=10.0, ge=0, le=3600)
    max_retries: int = Field(default=4, ge=0, le=10)
    backoff_base_sec: float = Field(default=15.0, ge=1, le=600)
    backoff_max_sec: float = Field(default=600.0, ge=1, le=7200)

    default_theme: Theme = "dark"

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

    @model_validator(mode="after")
    def _check_ranges(self) -> "Settings":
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
