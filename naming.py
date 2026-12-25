"""Template-Engine für einheitliche Dateinamen und Ordnerstrukturen."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from nas_storage import sanitize_component, truncate_bytes

NameCase = Literal["keep", "title", "lower", "upper"]
SpaceMode = Literal["keep", "underscore", "dash"]

DEFAULT_TEMPLATE = "{artist} - {title}.{ext}"
TEMPLATE_PRESETS: tuple[dict[str, str], ...] = (
    {"label": "Einfach", "template": "{artist} - {title}.{ext}"},
    {"label": "Nach Künstler", "template": "{artist}/{title}.{ext}"},
    {"label": "Album-Bibliothek", "template": "{album_artist}/{album}/{track:02d} - {artist} - {title}.{ext}"},
    {"label": "Playlist-Ordner", "template": "{playlist}/{position:03d} - {artist} - {title}.{ext}"},
)
FIELDS: dict[str, str] = {
    "artist": "Künstler",
    "title": "Titel",
    "album": "Album",
    "album_artist": "Album-Künstler",
    "track": "Tracknummer",
    "disc": "CD-Nummer",
    "year": "Jahr",
    "genre": "Genre",
    "playlist": "Playlist",
    "position": "Position in der Playlist",
    "source": "Quelle",
    "id": "Track-ID",
    "ext": "Dateiendung",
}
_NUMERIC = {"track", "disc", "position"}
_TOKEN = re.compile(r"\{([a-z_]+)(?::(0?\d)d)?\}")
# Trenner, die um ein leeres Feld herum mit verschwinden.
_SEPARATOR = r"[\s\-–_.]*"
_EMPTY = "\x00"


class TemplateError(ValueError):
    """Ungültige Namensvorlage."""


@dataclass(slots=True)
class TrackMeta:
    """Metadaten eines Tracks – gemeinsame Basis für Dateinamen und Tags."""

    title: str = ""
    artist: str = ""
    album: str = ""
    album_artist: str = ""
    track: int | None = None
    track_total: int | None = None
    disc: int | None = None
    date: str = ""
    genre: str = ""
    playlist: str = ""
    position: int | None = None
    source: str = ""
    id: str = ""
    cover_url: str = ""
    duration: int | None = None
    isrc: str = ""
    url: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def year(self) -> str:
        return self.date[:4] if re.match(r"\d{4}", self.date) else ""


@dataclass(frozen=True, slots=True)
class NameOptions:
    case: NameCase = "keep"
    ascii_only: bool = False
    spaces: SpaceMode = "keep"


SAMPLES: tuple[TrackMeta, ...] = (
    TrackMeta(title="Nachtzug nach Chur", artist="Föhnwind", album="Über den Pass", album_artist="Föhnwind",
              track=3, disc=1, date="2024-05-17", genre="Indie", playlist="Heimfahrt", position=7,
              source="spotify", id="4uLU6hMC"),
    TrackMeta(title='Was nun? "Live" 12:30', artist="AC/HZ", album="", album_artist="", date="2021",
              playlist="Best of: 2021", position=12, source="youtube", id="dQw4w9Wg"),
)


def validate_template(template: str) -> str:
    """Prüft Platzhalter und Pfad und ergänzt bei Bedarf '.{ext}'."""
    text = template.strip().replace("\\", "/")
    if not text:
        raise TemplateError("Die Namensvorlage ist leer")
    if len(text) > 300:
        raise TemplateError("Die Namensvorlage ist zu lang (max. 300 Zeichen)")
    for name, spec in _TOKEN.findall(text):
        if name not in FIELDS:
            raise TemplateError(f"Unbekannter Platzhalter {{{name}}}")
        if spec and name not in _NUMERIC:
            raise TemplateError(f"Zahlenformat ist bei {{{name}}} nicht möglich")
    rest = _TOKEN.sub("", text)
    if "{" in rest or "}" in rest:
        raise TemplateError("Fehlerhafte Klammer oder unbekanntes Zahlenformat. Beispiel: {track:02d}")
    if text.startswith("/"):
        raise TemplateError("Die Vorlage darf nicht mit / beginnen")
    if any(part.strip() in {"", ".", ".."} for part in text.split("/")):
        raise TemplateError("Leere Ordnernamen sowie . und .. sind nicht erlaubt")
    if not text.endswith(".{ext}"):
        if "{ext}" in text:
            raise TemplateError("{ext} darf nur am Ende als .{ext} stehen")
        text += ".{ext}"
    if text.count("{ext}") != 1:
        raise TemplateError("{ext} darf nur einmal vorkommen")
    if not {"title", "id"} & {name for name, _ in _TOKEN.findall(text.rsplit("/", 1)[-1])}:
        raise TemplateError("Der Dateiname braucht {title} oder {id}, sonst überschreiben sich Tracks")
    return text


def _values(meta: TrackMeta) -> dict[str, str | int | None]:
    artist = meta.artist or "Unbekannter Künstler"
    return {
        "artist": artist,
        "title": meta.title or meta.id or "Unbenannt",
        "album": meta.album,
        "album_artist": meta.album_artist or artist,
        "track": meta.track,
        "disc": meta.disc,
        "year": meta.year,
        "genre": meta.genre,
        "playlist": meta.playlist,
        "position": meta.position,
        "source": meta.source,
        "id": meta.id,
    }


def _apply_case(text: str, case: NameCase) -> str:
    if case == "lower":
        return text.lower()
    if case == "upper":
        return text.upper()
    if case == "title":
        # Nur Wortanfänge anheben, damit "DJ" oder "McCoy" erhalten bleiben.
        return re.sub(r"(^|[\s(\[\-/])(\w)", lambda m: m[1] + m[2].upper(), text)
    return text


def _render_part(part: str, values: dict[str, str | int | None], options: NameOptions) -> str:
    def substitute(match: re.Match[str]) -> str:
        value = values[match[1]]
        if value is None or value == "":
            return _EMPTY
        if isinstance(value, int):
            return format(value, f"{match[2]}d") if match[2] else str(value)
        # Vor dem Einsetzen bereinigen: "AC/DC" darf keinen Ordner erzeugen.
        return sanitize_component(value, ascii_only=options.ascii_only, fallback="_")

    text = _TOKEN.sub(substitute, part)
    text = re.sub(rf"[(\[]\s*{_EMPTY}\s*[)\]]", _EMPTY, text)
    text = re.sub(rf"^(?:{_EMPTY}{_SEPARATOR})+", "", text)
    text = re.sub(rf"(?:{_SEPARATOR}{_EMPTY})+", "", text)
    text = _apply_case(text.strip(), options.case)
    if options.spaces != "keep":
        text = re.sub(r"\s+", "_" if options.spaces == "underscore" else "-", text)
        if options.spaces == "dash":
            text = re.sub(r"-{2,}", "-", text)
    return text


def render(template: str, meta: TrackMeta, ext: str, options: NameOptions | None = None) -> Path:
    """Erzeugt den relativen Zielpfad. Leere Felder fallen samt Trenner bzw. Ordner weg."""
    options = options or NameOptions()
    template = validate_template(template)
    values = _values(meta)
    *folders, filename = template.removesuffix(".{ext}").split("/")
    parts = [
        sanitize_component(rendered, ascii_only=options.ascii_only)
        for folder in folders
        if (rendered := _render_part(folder, values, options))
    ]
    stem = sanitize_component(_render_part(filename, values, options), ascii_only=options.ascii_only)
    stem = truncate_bytes(stem, 200).rstrip(". ") or "Unbenannt"
    return Path(PurePosixPath(*parts, f"{stem}.{ext}"))


def preview(template: str, ext: str, options: NameOptions | None = None) -> list[str]:
    """Beispielnamen für die Live-Vorschau."""
    return [render(template, sample, ext, options).as_posix() for sample in SAMPLES]
