"""ffmpeg-Konvertierung sowie Tags und Cover für alle Ausgabeformate."""

from __future__ import annotations

import base64
import json
import logging
import subprocess
from pathlib import Path

from mutagen import File as MutagenFile
from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC, COMM, TALB, TCON, TDRC, TIT2, TPE1, TPE2, TPOS, TRCK, TSRC, WOAS
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4, MP4Cover
from mutagen.oggvorbis import OggVorbis
from mutagen.wave import WAVE

from naming import TrackMeta

log = logging.getLogger("noisedock.audio")
FFMPEG_TIMEOUT = 3600
# Vorbis lehnt hohe feste Bitraten bei Mono ab, die Qualitätsstufen passen sich an.
_VORBIS_QUALITY = {"auto": "7", "96k": "2", "128k": "4", "160k": "5", "192k": "6", "256k": "8", "320k": "9"}


class ConversionError(Exception):
    """ffmpeg konnte die Datei nicht verarbeiten."""


def _run(command: list[str], timeout: int = FFMPEG_TIMEOUT) -> str:
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout, check=False,
                                stdin=subprocess.DEVNULL, errors="replace")
    except subprocess.TimeoutExpired as exc:
        raise ConversionError("ffmpeg hat das Zeitlimit überschritten") from exc
    except OSError as exc:
        raise ConversionError("ffmpeg konnte nicht gestartet werden") from exc
    if result.returncode != 0:
        lines = result.stderr.strip().splitlines()
        raise ConversionError(f"ffmpeg: {lines[-1] if lines else 'unbekannter Fehler'}")
    return result.stdout


def ffmpeg_version() -> str | None:
    """Version, oder None wenn ffmpeg/ffprobe fehlt."""
    try:
        _run(["ffprobe", "-version"], 15)
        return _run(["ffmpeg", "-version"], 15).split("version ", 1)[-1].split(" ", 1)[0]
    except ConversionError:
        return None


def audio_codec(path: Path) -> str:
    output = _run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=codec_name",
                   "-of", "json", str(path)], 60)
    streams = json.loads(output).get("streams") or []
    if not streams:
        raise ConversionError("Die Datei enthält keine Tonspur")
    return str(streams[0].get("codec_name", ""))


def _codec_args(fmt: str, bitrate: str, source_codec: str) -> list[str]:
    auto = bitrate == "auto"
    if fmt == "mp3":
        if auto and source_codec == "mp3":
            return ["-c:a", "copy"]
        return ["-c:a", "libmp3lame", *(["-q:a", "0"] if auto else ["-b:a", bitrate])]
    if fmt == "m4a":
        copy = auto and source_codec == "aac"
        return [*(["-c:a", "copy"] if copy else ["-c:a", "aac", "-b:a", "256k" if auto else bitrate]),
                "-movflags", "+faststart"]
    if fmt == "ogg":
        if auto and source_codec == "vorbis":
            return ["-c:a", "copy"]
        return ["-c:a", "libvorbis", "-q:a", _VORBIS_QUALITY[bitrate]]
    if fmt == "flac":
        return ["-c:a", "flac", "-sample_fmt", "s16"]
    if fmt == "wav":
        return ["-c:a", "pcm_s16le"]
    raise ConversionError(f"Unbekanntes Format: {fmt}")


def convert(source: Path, target: Path, fmt: str, bitrate: str) -> None:
    """Konvertiert ins Zielformat. Bei 'auto' wird passendes Material verlustfrei kopiert."""
    _run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-i", str(source), "-map", "0:a:0", "-vn",
          "-map_metadata", "-1", *_codec_args(fmt, bitrate, audio_codec(source)), str(target)])


def prepare_cover(source: Path, target: Path, crop: bool) -> bytes:
    """Wandelt WebP/PNG/JPEG in ein JPEG mit max. 1200 px, wahlweise quadratisch."""
    filters = ["scale=w='min(1200,iw)':h=-2"]
    if crop:
        filters.insert(0, "crop='min(iw,ih)':'min(iw,ih)'")
    _run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-i", str(source), "-vf", ",".join(filters),
          "-frames:v", "1", "-q:v", "3", str(target)], 60)
    return target.read_bytes()


def _picture(cover: bytes) -> Picture:
    picture = Picture()
    picture.type = 3
    picture.mime = "image/jpeg"
    picture.desc = "Cover"
    picture.data = cover
    return picture


def _numbered(number: int | None, total: int | None) -> str:
    if not number:
        return ""
    return f"{number}/{total}" if total else str(number)


def write_tags(path: Path, meta: TrackMeta, cover: bytes | None) -> None:
    """Schreibt formatgerechte Tags."""
    suffix = path.suffix.lower()
    if suffix in {".mp3", ".wav"}:
        audio = MP3(path) if suffix == ".mp3" else WAVE(path)
        if audio.tags is None:
            audio.add_tags()
        tags = audio.tags
        frames = {
            TIT2: meta.title, TPE1: meta.artist, TALB: meta.album, TPE2: meta.album_artist,
            TDRC: meta.date, TCON: meta.genre, TSRC: meta.isrc,
            TRCK: _numbered(meta.track, meta.track_total), TPOS: _numbered(meta.disc, None),
        }
        for frame, value in frames.items():
            if value:
                tags.add(frame(encoding=3, text=value))
        if meta.url:
            tags.add(COMM(encoding=3, lang="deu", desc="", text=meta.url))
            tags.add(WOAS(url=meta.url))
        if cover:
            tags.add(APIC(encoding=0, mime="image/jpeg", type=3, desc="Cover", data=cover))
        if suffix == ".mp3":
            audio.save(v2_version=3)
        else:
            audio.save()
        return

    if suffix == ".m4a":
        mp4 = MP4(path)
        atoms = {"\xa9nam": meta.title, "\xa9ART": meta.artist, "\xa9alb": meta.album, "aART": meta.album_artist,
                 "\xa9day": meta.date, "\xa9gen": meta.genre, "\xa9cmt": meta.url}
        for key, value in atoms.items():
            if value:
                mp4[key] = [value]
        if meta.track:
            mp4["trkn"] = [(meta.track, meta.track_total or 0)]
        if meta.disc:
            mp4["disk"] = [(meta.disc, 0)]
        if cover:
            mp4["covr"] = [MP4Cover(cover, imageformat=MP4Cover.FORMAT_JPEG)]
        mp4.save()
        return

    vorbis: FLAC | OggVorbis = FLAC(path) if suffix == ".flac" else OggVorbis(path)
    comments = {"title": meta.title, "artist": meta.artist, "album": meta.album, "albumartist": meta.album_artist,
                "date": meta.date, "genre": meta.genre, "isrc": meta.isrc, "comment": meta.url,
                "tracknumber": str(meta.track or ""), "tracktotal": str(meta.track_total or ""),
                "discnumber": str(meta.disc or "")}
    for key, value in comments.items():
        if value:
            vorbis[key] = value
    if cover:
        if isinstance(vorbis, FLAC):
            vorbis.add_picture(_picture(cover))
        else:
            vorbis["metadata_block_picture"] = [base64.b64encode(_picture(cover).write()).decode("ascii")]
    vorbis.save()


def verify(path: Path) -> None:
    """Letzte Kontrolle vor dem Kopieren aufs NAS."""
    audio = MutagenFile(path)
    if audio is None or not audio.info.length:
        raise ConversionError("Die erzeugte Datei ist leer oder beschädigt")
