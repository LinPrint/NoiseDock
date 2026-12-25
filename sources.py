"""Quellenanbindung: yt-dlp für YouTube/SoundCloud, spotdl für Spotify-Metadaten."""

from __future__ import annotations

import concurrent.futures
import logging
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qs, urlsplit

import requests
import yt_dlp
from yt_dlp.utils import DownloadCancelled, DownloadError

from naming import TrackMeta

log = logging.getLogger("noisedock.sources")

Source = Literal["youtube", "soundcloud", "spotify"]
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_NOISE = re.compile(
    r"[\s\-–|]*[(\[][^)\]]*(?:official|offizielles?|lyrics?|audio|video|visuali[sz]er|\bhd\b|\bhq\b|\b4k\b)[^)\]]*[)\]]",
    re.IGNORECASE,
)
SPOTIFY_TIMEOUT = 180


class SourceError(Exception):
    """Fehler mit einer für Benutzer verständlichen Meldung."""


@dataclass(slots=True)
class TrackRef:
    """Ein noch nicht geladener Eintrag aus einem Link."""

    source: Source
    id: str
    url: str
    title: str
    playlist: str = ""
    album: str = ""
    position: int | None = None
    total: int | None = None
    song: Any = field(default=None, repr=False)

    @property
    def archive_key(self) -> str:
        return f"{self.source} {self.id}"


@dataclass(slots=True)
class Collection:
    title: str
    tracks: list[TrackRef]


# --- Links ------------------------------------------------------------------------


def parse_url(raw: str) -> tuple[Source, str]:
    """Erlaubt nur bekannte Hosts und Link-Typen und liefert einen bereinigten Link."""
    text = raw.strip()
    if text.startswith("spotify:"):
        kind_id = text.split(":")
        if len(kind_id) == 3:
            text = f"https://open.spotify.com/{kind_id[1]}/{kind_id[2]}"
    if "://" not in text:
        text = f"https://{text}"
    try:
        parts = urlsplit(text)
        host = (parts.hostname or "").lower().removeprefix("www.").removeprefix("m.")
    except ValueError as exc:
        raise SourceError("Ungültiger Link") from exc
    if parts.scheme not in {"http", "https"}:
        raise SourceError("Nur http- und https-Links sind möglich")
    path = parts.path.rstrip("/")
    query = parse_qs(parts.query)

    if host == "youtu.be":
        return "youtube", _youtube_watch(path.strip("/"))
    if host in {"youtube.com", "music.youtube.com"}:
        if path == "/watch" and query.get("v"):
            return "youtube", _youtube_watch(query["v"][0])
        if match := re.fullmatch(r"/(?:shorts|live|embed)/([\w-]{11})", path):
            return "youtube", _youtube_watch(match[1])
        if path == "/playlist" and query.get("list"):
            if not re.fullmatch(r"[\w-]+", query["list"][0]):
                raise SourceError("Ungültige Playlist-ID")
            return "youtube", f"https://{'music' if host.startswith('music') else 'www'}.youtube.com/playlist?list={query['list'][0]}"
        if host == "music.youtube.com" and re.fullmatch(r"/browse/MPRE[\w-]+", path):
            return "youtube", f"https://music.youtube.com{path}"
        raise SourceError("YouTube: nur Videos, Playlists und Alben werden unterstützt, keine Kanäle")

    if host == "on.soundcloud.com" and path:
        return parse_url(_resolve_short_link(f"https://{host}{path}", "soundcloud.com"))
    if host == "soundcloud.com":
        if len([p for p in path.split("/") if p]) < 2:
            raise SourceError("SoundCloud: bitte einen Track oder ein Set verlinken, kein Profil")
        token = query.get("secret_token", [""])[0]
        suffix = f"?secret_token={token}" if re.fullmatch(r"s-\w+", token) else ""
        return "soundcloud", f"https://soundcloud.com{path}{suffix}"

    if host == "open.spotify.com":
        if match := re.fullmatch(r"(?:/intl-[\w-]+)?/(track|album|playlist)/([A-Za-z0-9]{22})", path):
            return "spotify", f"https://open.spotify.com/{match[1]}/{match[2]}"
        raise SourceError("Spotify: nur Tracks, Alben und Playlists werden unterstützt")
    if host in {"spotify.link", "spotify.app.link"}:
        return parse_url(_resolve_short_link(f"https://{host}{path}", "open.spotify.com"))
    raise SourceError("Nur Links von YouTube, SoundCloud und Spotify werden unterstützt")


def _youtube_watch(video_id: str) -> str:
    if not re.fullmatch(r"[\w-]{11}", video_id):
        raise SourceError("Ungültige YouTube-Video-ID")
    return f"https://www.youtube.com/watch?v={video_id}"


def _resolve_short_link(url: str, expected_host: str) -> str:
    """Liest nur das Weiterleitungsziel und folgt ihm nicht."""
    try:
        target = requests.get(url, allow_redirects=False, timeout=15).headers.get("Location", "")
    except requests.RequestException as exc:
        raise SourceError("Der Kurzlink konnte nicht aufgelöst werden") from exc
    if (urlsplit(target).hostname or "").removeprefix("www.").removeprefix("m.") != expected_host:
        raise SourceError("Der Kurzlink führt nicht zum erwarteten Dienst. Bitte den vollständigen Link verwenden.")
    return target


# --- yt-dlp -----------------------------------------------------------------------


class _YtdlpLogger:
    """Leitet yt-dlp-Meldungen ins App-Log um."""

    def debug(self, message: str) -> None:
        log.debug("yt-dlp: %s", _ANSI.sub("", message))

    info = debug

    def warning(self, message: str) -> None:
        log.warning("yt-dlp: %s", _ANSI.sub("", message))

    def error(self, message: str) -> None:
        # Fehler werden als Exception gemeldet und dort einmal protokolliert.
        log.debug("yt-dlp: %s", _ANSI.sub("", message))


_FRIENDLY: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(pattern, re.IGNORECASE), text)
    for pattern, text in (
        (r"not a bot", "YouTube verlangt eine Bestätigung. Unter „Konten“ bei YouTube anmelden."),
        (r"confirm your age|age.restricted|inappropriate for some users", "Altersbeschränkt. Unter „Konten“ anmelden."),
        (r"drm", "DRM-geschützt, kein Download möglich"),
        (r"private video|private playlist|is private", "Privat. Mit einem berechtigten Konto unter „Konten“ anmelden."),
        (r"playlist does not exist", "Playlist existiert nicht oder ist privat"),
        (r"members.only|join this channel", "Nur für Kanalmitglieder"),
        (r"geo.?restrict|not available (?:in|from) your (?:country|location)|blocked it in your country",
         "In deinem Land nicht verfügbar"),
        (r"video unavailable|no longer available|has been removed|has been terminated|HTTP Error 404", "Nicht mehr verfügbar"),
        (r"\b429\b|too many requests", "Rate-Limit erreicht. Später erneut versuchen oder längere Pausen einstellen."),
        (r"HTTP Error 403", "Zugriff verweigert (403). Oft hilft ein Update von yt-dlp (Image neu bauen)."),
        (r"requested format is not available|no video formats", "Kein Audioformat gefunden. Oft hilft ein Update von yt-dlp (Image neu bauen)."),
        (r"timed? ?out|name resolution|network is unreachable|connection", "Netzwerkfehler"),
    )
)


def friendly_error(exc: BaseException) -> str:
    """Übersetzt technische Fehler in eine kurze Meldung."""
    text = _ANSI.sub("", str(exc)).strip()
    if isinstance(exc, SourceError):
        return text
    for pattern, message in _FRIENDLY:
        if pattern.search(text):
            return message
    text = re.sub(r"^ERROR:\s*", "", text).split("; please report", 1)[0]
    return text[:300] or type(exc).__name__


class YtDlp:
    """Eine yt-dlp-Instanz pro Job und Konto, damit Sitzung und Anmeldung erhalten bleiben."""

    def __init__(
        self,
        *,
        work: Path,
        cache: Path,
        cookies: Path | None,
        rate_limit: int | None,
        on_progress: Callable[[dict[str, Any]], None],
        allowed_extractors: tuple[str, ...] = (r"youtube.*", r"soundcloud.*"),
    ) -> None:
        self._common: dict[str, Any] = {
            "quiet": True,
            "noprogress": True,
            "logger": _YtdlpLogger(),
            "cachedir": str(cache),
            "socket_timeout": 30,
            "allowed_extractors": list(allowed_extractors),
            "cookiefile": str(cookies) if cookies else None,
        }
        self._ydl = yt_dlp.YoutubeDL({
            **self._common,
            "format": "bestaudio/best",
            "noplaylist": True,
            "outtmpl": {"default": str(work / "source.%(ext)s")},
            "overwrites": True,
            "ratelimit": rate_limit,
            "retries": 3,
            "fragment_retries": 5,
            "skip_unavailable_fragments": False,
            "progress_hooks": [on_progress],
        })

    def close(self) -> None:
        self._ydl.close()

    def set_rate_limit(self, rate: int | None) -> None:
        """Wirkt auch auf laufende Downloads: yt-dlp liest den Wert bei jedem Datenblock neu."""
        self._ydl.params["ratelimit"] = rate

    def list(self, source: Source, url: str) -> Collection:
        """Liest Playlist oder Einzeltrack, ohne die Tracks selbst abzufragen."""
        with yt_dlp.YoutubeDL({**self._common, "extract_flat": True}) as ydl:
            info = ydl.extract_info(url, download=False)
        if not info:
            raise SourceError("Unter diesem Link wurde nichts gefunden")
        if info.get("_type") != "playlist":
            title = str(info.get("title") or url)
            return Collection(title, [TrackRef(source, str(info.get("id")), str(info.get("webpage_url") or url), title)])
        name = str(info.get("title") or "Playlist")
        album = ""
        if source == "youtube" and name.startswith("Album - "):
            name = album = name.removeprefix("Album - ")
        entries = [e for e in info.get("entries") or [] if e]
        tracks: list[TrackRef] = []
        for number, entry in enumerate(entries, 1):
            entry_url = str(entry.get("url") or entry.get("webpage_url") or "")
            if not entry_url or not entry.get("id") or entry.get("_type") == "playlist" or "/sets/" in entry_url:
                log.warning("Eintrag %d in „%s“ ist kein Track und wird übergangen", number, name)
                continue
            tracks.append(TrackRef(source, str(entry["id"]), entry_url, str(entry.get("title") or f"Track {number}"),
                                   playlist=name, album=album, position=number, total=len(entries)))
        return Collection(name, tracks)

    def probe(self, url: str) -> dict[str, Any]:
        """Metadaten und Formatwahl ohne Download."""
        if self._common["cookiefile"]:
            # Die Premium-Formate mit 256 kbit/s gibt YouTube nur über YouTube Music heraus.
            url = re.sub(r"^https://(?:www\.)?youtube\.com/watch", "https://music.youtube.com/watch", url)
        info = self._ydl.extract_info(url, download=False)
        if not info:
            raise SourceError("Keine Metadaten erhalten")
        if info.get("is_live") or info.get("live_status") in {"is_live", "is_upcoming"}:
            raise SourceError("Livestreams werden nicht unterstützt")
        if "preview" in str(info.get("format_id", "")):
            raise SourceError("SoundCloud liefert hier nur eine 30-Sekunden-Vorschau")
        return info

    def download(self, info: dict[str, Any], work: Path) -> Path:
        """Lädt einen zuvor mit probe() gelesenen Track."""
        clean = self._ydl.sanitize_info(info, remove_private_keys=True)
        self._ydl.process_ie_result(clean, download=True)
        files = [p for p in work.glob("source.*") if p.suffix not in {".part", ".ytdl"} and p.stat().st_size]
        if not files:
            raise SourceError("Der Download hat keine Datei erzeugt")
        return max(files, key=lambda p: p.stat().st_size)


def library(service: Source, cookies: Path) -> list[dict[str, Any]]:
    """Eigene Playlists des angemeldeten Kontos."""
    options = {"quiet": True, "noprogress": True, "logger": _YtdlpLogger(), "extract_flat": True, "socket_timeout": 30,
               "cookiefile": str(cookies), "allowed_extractors": [r"youtube.*", r"soundcloud.*"]}
    with yt_dlp.YoutubeDL(options) as ydl:
        if service == "youtube":
            items = [{"title": "Videos, die ich mag", "url": "https://www.youtube.com/playlist?list=LL", "count": None},
                     {"title": "Musik, die ich mag (YouTube Music)", "url": "https://music.youtube.com/playlist?list=LM", "count": None}]
            page = "https://www.youtube.com/feed/playlists"
        else:
            permalink = soundcloud_profile(ydl)["permalink"]
            items = [{"title": "Tracks, die ich mag", "url": f"https://soundcloud.com/{permalink}/likes", "count": None}]
            page = f"https://soundcloud.com/{permalink}/sets"
        info = ydl.extract_info(page, download=False) or {}
        entries = [entry for entry in info.get("entries") or [] if entry]
    known = {item["url"] for item in items}
    for entry in entries:
        try:
            _source, url = parse_url(str(entry.get("url") or entry.get("webpage_url") or ""))
        except SourceError:
            continue
        if url in known or not ("list=" in url or "/sets/" in url):
            continue
        known.add(url)
        items.append({"title": str(entry.get("title") or url), "url": url, "count": entry.get("playlist_count") or entry.get("track_count")})
    return items


def soundcloud_profile(ydl: yt_dlp.YoutubeDL) -> dict[str, Any]:
    """Eigenes Profil. yt-dlp ergänzt dabei die nötige Client-Kennung."""
    extractor = ydl.get_info_extractor("Soundcloud")
    extractor.initialize()
    headers = extractor._HEADERS
    if not headers:
        raise SourceError("SoundCloud lehnt die Anmeldung ab. Bitte neu anmelden.")
    profile = extractor._call_api("https://api-v2.soundcloud.com/me", None, "Profil lesen", headers=headers)
    if not isinstance(profile, dict) or not re.fullmatch(r"[\w-]+", str(profile.get("permalink") or "")):
        raise SourceError("SoundCloud lieferte kein Profil")
    return profile


def split_title(title: str) -> tuple[str, str]:
    """'Künstler - Titel (Official Video)' -> ('Künstler', 'Titel')."""
    clean = _NOISE.sub("", title).strip() or title.strip()
    parts = re.split(r"\s+[-–—]\s+", clean, maxsplit=1)
    if len(parts) == 2 and all(p.strip() for p in parts):
        return parts[0].strip(), parts[1].strip()
    return "", clean


def meta_from_info(info: dict[str, Any], ref: TrackRef) -> TrackMeta:
    """Vereinheitlicht yt-dlp-Metadaten."""
    def joined(key: str) -> str:
        value = info.get(key)
        return ", ".join(str(v) for v in value if v) if isinstance(value, list) else str(value or "")

    raw_title = str(info.get("title") or ref.title)
    artist = joined("artists") or joined("artist")
    guessed_artist, guessed_title = split_title(raw_title)
    # Bei SoundCloud ist "track" nur der Rohtitel, bei YouTube Music ein echter Songtitel.
    title = str(info.get("track") or "") if ref.source == "youtube" else ""
    if not title:
        title = guessed_title if not artist or guessed_artist.casefold() == artist.casefold() else (
            _NOISE.sub("", raw_title).strip() or raw_title)
    if not artist:
        artist = guessed_artist or re.sub(r"\s+-\s+Topic$", "", str(info.get("uploader") or info.get("channel") or ""))
    date = str(info.get("release_date") or info.get("release_year") or info.get("upload_date") or "")
    if re.fullmatch(r"\d{8}", date):
        date = f"{date[:4]}-{date[4:6]}-{date[6:]}"
    album = str(info.get("album") or ref.album)
    in_album = bool(ref.album)
    return TrackMeta(
        title=title, artist=artist, album=album,
        album_artist=joined("album_artists") or joined("album_artist") or artist.split(", ")[0],
        track=info.get("track_number") or (ref.position if in_album else None),
        track_total=ref.total if in_album else None,
        disc=info.get("disc_number"), date=date, genre=joined("genres") or joined("genre"),
        playlist=ref.playlist, position=ref.position, source=ref.source, id=ref.id,
        cover_url=str(info.get("thumbnail") or ""), duration=int(info.get("duration") or 0) or None,
        url=str(info.get("webpage_url") or ref.url),
    )


# --- Spotify ----------------------------------------------------------------------


class Spotify:
    """Metadaten über spotdl; die Audiodaten stammen von einem passenden YouTube-Treffer.

    Von Spotify selbst wird kein Audio geladen (DRM).
    """

    def __init__(self) -> None:
        self._credentials: tuple[str, str] | None = None
        self._providers: list[Any] = []
        self._pool = concurrent.futures.ThreadPoolExecutor(thread_name_prefix="spotify")
        self._setup = threading.Lock()

    def _call(self, action: Callable[[], Any], what: str) -> Any:
        """spotdl kennt keine durchgehenden Timeouts, deshalb hier ein harter Deckel."""
        future = self._pool.submit(action)
        try:
            return future.result(timeout=SPOTIFY_TIMEOUT)
        except concurrent.futures.TimeoutError as exc:
            # Der hängende Thread wird aufgegeben, der nächste Aufruf erhält einen neuen Pool.
            self._pool.shutdown(wait=False, cancel_futures=True)
            self._pool = concurrent.futures.ThreadPoolExecutor(thread_name_prefix="spotify")
            raise TimeoutError(f"{what}: Zeitüberschreitung") from exc

    def _prepare(self, client_id: str, client_secret: str) -> None:
        # spotdl hält einen einzigen globalen Client, parallele Aufträge dürfen ihn nicht doppelt anlegen.
        if not self._setup.acquire(timeout=SPOTIFY_TIMEOUT):
            raise TimeoutError("Spotify: Zeitüberschreitung")
        try:
            self._connect(client_id, client_secret)
        finally:
            self._setup.release()

    def _connect(self, client_id: str, client_secret: str) -> None:
        # Import erst bei Bedarf: spotdl lädt viele Module.
        from spotdl.providers.audio import YouTube, YouTubeMusic
        from spotdl.utils.config import SPOTIFY_OPTIONS
        from spotdl.utils.spotify import SpotifyClient

        if self._credentials != (client_id, client_secret):
            official = bool(client_id and client_secret)
            SpotifyClient._instance = None  # spotdl sieht keinen Wechsel der Zugangsdaten vor
            SpotifyClient.init(
                client_id=client_id if official else SPOTIFY_OPTIONS["client_id"],
                client_secret=client_secret if official else SPOTIFY_OPTIONS["client_secret"],
                no_cache=True, headless=True, use_official_api=official,
            )
            self._credentials = (client_id, client_secret)
        if not self._providers:
            self._providers = [YouTubeMusic(), YouTube()]

    def list(self, url: str, client_id: str, client_secret: str) -> Collection:
        def work() -> Collection:
            from spotdl.utils.search import get_simple_songs

            self._prepare(client_id, client_secret)
            songs = get_simple_songs([url])
            name = str(getattr(songs[0], "list_name", None) or "") if songs else ""
            is_list = "/track/" not in url
            is_playlist = "/playlist/" in url
            tracks = [
                TrackRef("spotify", str(song.song_id), str(song.url), f"{song.artist} - {song.name}",
                         playlist=name if is_playlist else "", album="" if is_playlist else str(song.album_name or ""),
                         position=number if is_list else None, total=len(songs) if is_list else None, song=song)
                for number, song in enumerate(songs, 1)
            ]
            return Collection(name or (tracks[0].title if tracks else url), tracks)

        try:
            return self._call(work, "Spotify")
        except (KeyError, TypeError, AttributeError) as exc:
            raise SourceError("Spotify lieferte unerwartete Daten. Ist der Link öffentlich? Sonst Image neu bauen.") from exc

    def match(self, ref: TrackRef) -> tuple[TrackMeta, str]:
        """Vervollständigt die Metadaten und sucht den passenden YouTube-Track."""
        def work() -> tuple[TrackMeta, str]:
            from spotdl.utils.search import reinit_song

            song = ref.song
            if not song.cover_url or not song.album_name:
                song = ref.song = reinit_song(song)
            last_error: Exception | None = None
            for provider in self._providers:
                try:
                    if found := provider.search(song):
                        return meta_from_song(song, ref), str(found)
                except Exception as exc:  # Nächsten Anbieter versuchen
                    log.debug("Suche über %s fehlgeschlagen: %s", provider.name, exc)
                    last_error = exc
            if last_error:
                raise last_error
            raise SourceError("Kein passender Track auf YouTube gefunden")

        return self._call(work, ref.title)


def meta_from_song(song: Any, ref: TrackRef) -> TrackMeta:
    return TrackMeta(
        title=str(song.name or ""), artist=", ".join(song.artists or [song.artist or ""]),
        album=str(song.album_name or ""), album_artist=str(song.album_artist or song.artist or ""),
        track=song.track_number, track_total=song.tracks_count, disc=song.disc_number,
        date=str(song.date or song.year or ""), genre=str((song.genres or [""])[0]).title(),
        playlist=ref.playlist, position=ref.position, source="spotify", id=ref.id,
        cover_url=str(song.cover_url or ""), duration=song.duration, isrc=str(song.isrc or ""), url=ref.url,
    )


__all__ = [
    "Collection", "DownloadCancelled", "DownloadError", "Source", "SourceError", "Spotify", "TrackRef", "YtDlp",
    "friendly_error", "library", "meta_from_info", "meta_from_song", "parse_url", "soundcloud_profile", "split_title",
]
