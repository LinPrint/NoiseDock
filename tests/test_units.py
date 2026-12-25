"""Namen, Drosselung, Speicher, Links und Konten – ohne Netzwerk."""

import os
import sqlite3
import threading
import time
from pathlib import Path

import pytest

import naming
from accounts import AccountError, AccountStore
from config import SECRET_PLACEHOLDER, ConfigStore, Location, Settings
from nas_storage import StorageError, check_target, resolve_inside, sanitize_component, store_file
from naming import NameOptions, TrackMeta, render, validate_template
from sources import SourceError, TrackRef, library, meta_from_info, parse_url, split_title
from throttle import Bandwidth, Cancelled, Throttle, is_retryable, parse_rate

FULL = "{album_artist}/{album}/{track:02d} - {artist} - {title}.{ext}"


@pytest.mark.parametrize(("template", "meta", "expected"), [
    (FULL, TrackMeta(title="T", artist="A", album="B", track=3), "A/B/03 - A - T.mp3"),
    (FULL, TrackMeta(title="T", artist="A"), "A/A - T.mp3"),
    ("{artist} - {title}", TrackMeta(title="Back/Slash?", artist="AC/DC"), "AC-DC - Back-Slash.mp3"),
    ("{title} ({year}).{ext}", TrackMeta(title="T"), "T.mp3"),
    ("{title} [{genre}] - {id}.{ext}", TrackMeta(title="T", id="x"), "T - x.mp3"),
    ("{artist}/{title}.{ext}", TrackMeta(title="T", artist=".."), "_/T.mp3"),
    ("{title}.{ext}", TrackMeta(title="CON"), "_CON.mp3"),
])
def test_render(template, meta, expected):
    assert render(template, meta, "mp3").as_posix() == expected


def test_render_options_and_length():
    meta = TrackMeta(title="Über McCoy straße", artist="Föhn")
    assert render("{artist} - {title}", meta, "ogg", NameOptions("title", True, "underscore")).name == "Foehn_-_Ueber_McCoy_Strasse.ogg"
    long = render("{artist} - {title}", TrackMeta(title="ü" * 400, artist="é" * 400), "flac").name
    assert len(long.encode()) <= 255 and long.endswith(".flac")


@pytest.mark.parametrize("bad", ["", "/x/{title}", "../{title}", "a//{title}", "{nope}", "{title:02d}", "{title", "{artist}.{ext}", "{ext}{title}", "{title.__class__}"])
def test_template_rejected(bad):
    with pytest.raises(naming.TemplateError):
        validate_template(bad)


def test_sanitize():
    assert sanitize_component("  a\x00b<c>|d. ") == "ab(c)-d"
    assert sanitize_component("???") == "Unbenannt"
    assert sanitize_component("Best of: 12:30") == "Best of - 12-30"


def test_storage(tmp_path):
    assert check_target(tmp_path).ok
    assert not check_target(tmp_path / "fehlt").ok
    assert not check_target(tmp_path, ".marker").ok
    (tmp_path / ".marker").touch()
    assert check_target(tmp_path, ".marker").ok
    with pytest.raises(StorageError):
        resolve_inside(tmp_path, Path("../x"))
    source = tmp_path / "quelle"
    source.write_bytes(b"abc")
    store_file(source, tmp_path / "a/b/ziel.mp3")
    assert [p.name for p in (tmp_path / "a/b").iterdir()] == ["ziel.mp3"] and not source.exists()


def test_rates():
    assert parse_rate("") is None and parse_rate("500K") == 512000 and parse_rate("1.5m") == 1572864
    for bad in ("schnell", "-1M", "5", "0K"):
        with pytest.raises(ValueError):
            parse_rate(bad)


def test_bandwidth_is_shared():
    rates = {}
    bandwidth = Bandwidth()
    bandwidth.set_total(2_000_000)
    bandwidth.enter("a", lambda r: rates.update(a=r))
    bandwidth.enter("b", lambda r: rates.update(b=r))
    assert rates == {"a": 1_000_000, "b": 1_000_000}
    bandwidth.leave("b")
    assert rates["a"] == 2_000_000
    bandwidth.set_total(None)
    assert rates["a"] is None


def _throttle(cancel, **kw):
    return Throttle(min_delay=0, max_delay=0, max_retries=2, backoff_base=0.01, backoff_max=0.05, cancel=cancel, **kw)


def test_backoff_and_cancel():
    calls = []

    def flaky():
        calls.append(1)
        if len(calls) < 3:
            raise RuntimeError("HTTP Error 429: Too Many Requests")
        return "ok"

    assert _throttle(threading.Event()).run(flaky, "x") == "ok" and len(calls) == 3
    calls.clear()

    def permanent():
        calls.append(1)
        raise RuntimeError("Private video")

    with pytest.raises(RuntimeError):
        _throttle(threading.Event()).run(permanent, "x")
    assert len(calls) == 1
    cancel = threading.Event()
    threading.Timer(0.05, cancel.set).start()
    started = time.monotonic()
    with pytest.raises(Cancelled):
        _throttle(cancel).sleep(30, "x")
    assert time.monotonic() - started < 2
    assert is_retryable(TimeoutError()) and not is_retryable(ValueError("DRM"))


@pytest.mark.parametrize(("url", "expected"), [
    ("https://youtu.be/dQw4w9WgXcQ?si=x", ("youtube", "https://www.youtube.com/watch?v=dQw4w9WgXcQ")),
    ("music.youtube.com/watch?v=dQw4w9WgXcQ&list=RDAMVM", ("youtube", "https://www.youtube.com/watch?v=dQw4w9WgXcQ")),
    ("https://www.youtube.com/playlist?list=PLabc_-1", ("youtube", "https://www.youtube.com/playlist?list=PLabc_-1")),
    ("https://m.soundcloud.com/a/sets/b?utm=1", ("soundcloud", "https://soundcloud.com/a/sets/b")),
    ("https://open.spotify.com/intl-de/track/4uLU6hMCjMI75M1A2tKUQC?si=1", ("spotify", "https://open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC")),
    ("spotify:album:4uLU6hMCjMI75M1A2tKUQC", ("spotify", "https://open.spotify.com/album/4uLU6hMCjMI75M1A2tKUQC")),
])
def test_parse_url(url, expected):
    assert parse_url(url) == expected


@pytest.mark.parametrize("url", ["", "https://evil.example/watch?v=dQw4w9WgXcQ", "http://127.0.0.1/", "file:///etc/passwd",
                                 "https://youtube.com.evil.example/watch?v=dQw4w9WgXcQ", "https://www.youtube.com/@kanal",
                                 "https://soundcloud.com/profil", "https://open.spotify.com/artist/4uLU6hMCjMI75M1A2tKUQC"])
def test_parse_url_rejected(url):
    with pytest.raises(SourceError):
        parse_url(url)


def test_short_link(monkeypatch):
    target = {"Location": "https://soundcloud.com/a/sets/b?si=1"}
    monkeypatch.setattr("sources.requests.get", lambda *_a, **_k: type("R", (), {"headers": target}))
    assert parse_url("https://on.soundcloud.com/abc") == ("soundcloud", "https://soundcloud.com/a/sets/b")
    target["Location"] = "http://127.0.0.1/admin"
    with pytest.raises(SourceError):
        parse_url("https://on.soundcloud.com/abc")


def test_metadata():
    assert split_title("Artist - Song (Official Video)") == ("Artist", "Song")
    assert split_title("Nur Titel [Lyrics]") == ("", "Nur Titel")
    ref = TrackRef("youtube", "x", "u", "t", album="LP", position=4, total=9)
    meta = meta_from_info({"title": "Song", "track": "Song", "artists": ["A", "B"], "upload_date": "20240102"}, ref)
    assert (meta.artist, meta.album_artist, meta.track, meta.date, meta.album) == ("A, B", "A", 4, "2024-01-02", "LP")
    meta = meta_from_info({"title": "X - Y (Remix)", "track": "X - Y (Remix)", "uploader": "Label"}, TrackRef("soundcloud", "1", "u", "t"))
    assert (meta.artist, meta.title) == ("X", "Y (Remix)")
    assert meta_from_info({"title": "Z", "uploader": "Band - Topic"}, ref).artist == "Band"


def test_config(tmp_path):
    store = ConfigStore(tmp_path / "config.json")
    store.update({"spotify_client_id": "abc", "spotify_client_secret": "geheim1"})
    store.update({"spotify_client_secret": SECRET_PLACEHOLDER, "bitrate": "192k"})
    again = ConfigStore(tmp_path / "config.json").get()
    assert again.spotify_client_secret == "geheim1" and again.bitrate == "192k"
    assert "geheim1" not in str(again.public_dict())
    assert os.stat(tmp_path / "config.json").st_mode & 0o777 == 0o600
    with pytest.raises(ValueError):
        store.update({"min_delay_sec": 20, "max_delay_sec": 1})
    (tmp_path / "config.json").write_text("{kaputt")
    assert ConfigStore(tmp_path / "config.json").get().bitrate == "320k"
    assert (tmp_path / "config.json.defekt").exists()


def test_locations(tmp_path):
    base = {"id": "a1", "name": "Hörbücher"}
    entry = Location(**base, folder="Hör:bücher/ Krimi ", output_format="m4a", fixed_artist="Fest")
    assert entry.folder == "Hör-bücher/Krimi" and entry.overrides() == {"output_format": "m4a", "fixed_artist": "Fest"}
    for bad in ({"folder": "../x"}, {"drive": "../x"}, {"name": " "}, {"filename_template": "{nix}"}):
        with pytest.raises(ValueError):
            Location(**{**base, **bad})
    settings = Settings(locations=[Location(**base)], default_location="weg")
    assert settings.default_location == "a1" and settings.location("unbekannt").id == "a1"
    with pytest.raises(ValueError):
        Settings(locations=[Location(**base), Location(id="b", name="hörbücher")])
    with pytest.raises(ValueError):
        Settings(locations=[])


def test_library(monkeypatch, tmp_path):
    feed = [{"url": "https://www.youtube.com/playlist?list=PLeins", "title": "Eins"}, {"url": "https://www.youtube.com/@kanal", "title": "x"},
            {"url": "https://www.youtube.com/playlist?list=LL", "title": "doppelt"}, None]
    monkeypatch.setattr("sources.yt_dlp.YoutubeDL.extract_info", lambda *_a, **_k: {"entries": feed})
    file = tmp_path / "c.txt"
    file.write_text("# Netscape HTTP Cookie File\n")
    assert [i["title"] for i in library("youtube", file)] == ["Videos, die ich mag", "Musik, die ich mag (YouTube Music)", "Eins"]


LOGIN = [(".youtube.com", "LOGIN_INFO"), (".youtube.com", "SAPISID"), (".google.com", "SID"), (".soundcloud.com", "oauth_token")]


def _netscape(expires):
    return "\n".join(f"{d}\tTRUE\t/\tTRUE\t{expires}\t{n}\tgeheim" for d, n in LOGIN)


def test_accounts_cookies(tmp_path):
    store = AccountStore(tmp_path / "auth", tmp_path / "profil")
    future = int(time.time()) + 9999
    store.import_cookies("youtube", _netscape(future))
    file = tmp_path / "auth/youtube.cookies.txt"
    assert "google.com" not in file.read_text() and "soundcloud" not in file.read_text()
    assert file.stat().st_mode & 0o777 == 0o600
    status = store.status("youtube")
    assert status["logged_in"] and "geheim" not in str(status)
    for text in ("Unsinn", _netscape(1000)):
        with pytest.raises(AccountError):
            store.import_cookies("youtube", text)
    # Erneuerte Cookies werden zurückgeschrieben, nach Abmelden aber nicht wiederbelebt.
    with store.session("youtube") as copy:
        copy.write_text(copy.read_text().replace("geheim", "neu"))
    assert "neu" in file.read_text()
    with store.session("youtube") as copy:
        store.logout("youtube")
        copy.write_text(copy.read_text().replace("neu", "zombie"))
    assert not file.exists()
    store.import_token("OAuth 2-123456-789-abcDEF")
    assert "oauth_token\t2-123456-789-abcDEF" in (tmp_path / "auth/soundcloud.cookies.txt").read_text()
    with pytest.raises(AccountError):
        store.import_token("a\tb\nc-------------")


def test_accounts_browser_wal(tmp_path):
    profile = tmp_path / "ff/profile"
    profile.mkdir(parents=True)
    db = sqlite3.connect(profile / "cookies.sqlite")
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("CREATE TABLE moz_cookies (host TEXT, path TEXT, isSecure INT, expiry INT, name TEXT, value TEXT)")
    expires = int(time.time() + 9999) * 1000
    db.executemany("INSERT INTO moz_cookies VALUES (?, '/', 1, ?, ?, 'v')", [(d, expires, n) for d, n in LOGIN])
    db.commit()  # Verbindung bleibt offen: Die Daten liegen nur im WAL.
    store = AccountStore(tmp_path / "auth", tmp_path / "ff")
    store.import_from_browser("youtube")
    store.import_from_browser("soundcloud")
    assert store.status("youtube")["logged_in"] and store.status("soundcloud")["logged_in"]
    db.close()
