"""Anmeldung bei YouTube und SoundCloud.

Passwörter gelangen nie in diese App. Gespeichert werden nur die Sitzungs-Cookies
der jeweiligen Domain, je Dienst in einer eigenen Datei mit Rechten 0600.
"""

from __future__ import annotations

import logging
import re
import shutil
import sqlite3
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import requests

from config import write_private

log = logging.getLogger("klangdock.accounts")

Service = Literal["youtube", "soundcloud"]
SERVICES: tuple[Service, ...] = ("youtube", "soundcloud")
_DOMAINS: dict[str, str] = {"youtube": "youtube.com", "soundcloud": "soundcloud.com"}
_LABELS: dict[str, str] = {"youtube": "YouTube", "soundcloud": "SoundCloud"}
_HEADER = "# Netscape HTTP Cookie File\n# Von Klangdock verwaltet. Nicht weitergeben!\n\n"
_YEAR = 365 * 24 * 3600


class AccountError(Exception):
    """Anmeldung konnte nicht übernommen werden."""


@dataclass(frozen=True, slots=True)
class Cookie:
    domain: str
    path: str
    secure: bool
    expires: int
    name: str
    value: str

    def to_line(self) -> str:
        return "\t".join((
            self.domain, "TRUE" if self.domain.startswith(".") else "FALSE", self.path or "/",
            "TRUE" if self.secure else "FALSE", str(self.expires), self.name, self.value,
        ))


def _matches(domain: str, wanted: str) -> bool:
    host = domain.lstrip(".").lower()
    return host == wanted or host.endswith(f".{wanted}")


def parse_netscape(text: str) -> list[Cookie]:
    """Liest das cookies.txt-Format; unbrauchbare Zeilen werden übergangen."""
    cookies: list[Cookie] = []
    for raw in text.splitlines():
        line = raw.strip("\r\n").removeprefix("#HttpOnly_")
        if not line or line.startswith("#"):
            continue
        fields = line.split("\t")
        if len(fields) != 7:
            continue
        domain, _sub, path, secure, expires, name, value = fields
        try:
            expiry = int(float(expires or 0))
        except ValueError:
            continue
        cookies.append(Cookie(domain, path, secure.upper() == "TRUE", expiry, name, value))
    return cookies


def _missing_login(service: Service, cookies: list[Cookie]) -> bool:
    now = time.time()
    names = {c.name for c in cookies if c.value and (c.expires == 0 or c.expires > now)}
    if service == "soundcloud":
        return "oauth_token" not in names
    return "LOGIN_INFO" not in names or not names & {"SAPISID", "__Secure-1PAPISID", "__Secure-3PAPISID"}


class AccountStore:
    """Verwaltet die Cookie-Dateien beider Dienste."""

    def __init__(self, directory: Path, browser_profile: Path) -> None:
        self._dir = directory
        self._browser_profile = browser_profile
        self._lock = threading.Lock()

    def _file(self, service: Service) -> Path:
        return self._dir / f"{service}.cookies.txt"

    # --- Anmelden -----------------------------------------------------------------

    def _save(self, service: Service, cookies: list[Cookie]) -> None:
        own = [c for c in cookies if _matches(c.domain, _DOMAINS[service])]
        if _missing_login(service, own):
            raise AccountError(
                f"Keine gültige {_LABELS[service]}-Anmeldung gefunden. Bitte zuerst vollständig anmelden "
                f"und {_DOMAINS[service]} einmal öffnen."
            )
        with self._lock:
            write_private(self._file(service), _HEADER + "\n".join(c.to_line() for c in own) + "\n")
        log.info("%s: Anmeldung gespeichert", _LABELS[service])

    def import_cookies(self, service: Service, text: str) -> None:
        self._save(service, parse_netscape(text))

    def import_token(self, token: str) -> None:
        """SoundCloud-OAuth-Token; yt-dlp liest ihn aus dem gleichnamigen Cookie."""
        value = re.sub(r"^OAuth\s+", "", token.strip(), flags=re.IGNORECASE)
        if not re.fullmatch(r"[A-Za-z0-9._~+/=-]{10,512}", value):
            raise AccountError("Das sieht nicht nach einem SoundCloud-Token aus (Beispiel: 2-123456-…)")
        self._save("soundcloud", [
            Cookie(".soundcloud.com", "/", True, int(time.time()) + _YEAR, "oauth_token", value)
        ])

    def browser_available(self) -> bool:
        return self._find_cookie_db() is not None

    def _find_cookie_db(self) -> Path | None:
        try:
            found = list(self._browser_profile.rglob("cookies.sqlite"))
            return max(found, key=lambda p: p.stat().st_mtime, default=None)
        except OSError:
            return None

    def import_from_browser(self, service: Service) -> None:
        """Übernimmt die Sitzung aus dem Firefox-Profil des Login-Browsers."""
        database = self._find_cookie_db()
        if database is None:
            raise AccountError("Kein Login-Browser-Profil gefunden. Läuft der Container „login-browser“?")
        with tempfile.TemporaryDirectory() as temp:
            copy = Path(temp) / "cookies.sqlite"
            try:
                shutil.copyfile(database, copy)
                # Frische Logins stehen oft nur im Write-Ahead-Log.
                wal = database.with_name("cookies.sqlite-wal")
                if wal.exists():
                    shutil.copyfile(wal, copy.with_name("cookies.sqlite-wal"))
                with closing(sqlite3.connect(copy)) as connection:
                    rows = connection.execute(
                        "SELECT host, path, isSecure, expiry, name, value FROM moz_cookies"
                    ).fetchall()
            except (OSError, sqlite3.Error) as exc:
                raise AccountError(f"Browser-Profil ist nicht lesbar: {exc}") from exc
        # Neuere Firefox-Versionen speichern das Ablaufdatum in Millisekunden.
        self._save(service, [
            Cookie(host, path, bool(secure), int(expiry / 1000 if expiry > 10**11 else expiry), name, value)
            for host, path, secure, expiry, name, value in rows
        ])

    def logout(self, service: Service) -> None:
        with self._lock:
            self._file(service).unlink(missing_ok=True)
        log.info("%s: Anmeldung entfernt", _LABELS[service])

    # --- Verwenden ----------------------------------------------------------------

    @contextmanager
    def session(self, service: Service) -> Iterator[Path | None]:
        """Arbeitskopie der Cookies.

        yt-dlp schreibt erneuerte Cookies zurück. Sie werden nur übernommen, wenn sich
        die Anmeldung inzwischen nicht geändert hat (Abmelden oder neuer Login).
        """
        source = self._file(service)
        with self._lock:
            original = source.read_text(encoding="utf-8") if source.exists() else None
        if original is None:
            yield None
            return
        with tempfile.TemporaryDirectory() as temp:
            copy = Path(temp) / "cookies.txt"
            write_private(copy, original)
            try:
                yield copy
            finally:
                updated = copy.read_text(encoding="utf-8")
                with self._lock:
                    unchanged = source.exists() and source.read_text(encoding="utf-8") == original
                    if unchanged and updated != original and not _missing_login(service, parse_netscape(updated)):
                        write_private(source, updated)

    def status(self, service: Service) -> dict[str, Any]:
        """Zustand ohne jegliche Cookie-Werte."""
        file = self._file(service)
        try:
            cookies = parse_netscape(file.read_text(encoding="utf-8"))
            saved_at = file.stat().st_mtime
        except OSError:
            return {"service": service, "logged_in": False, "expired": False, "saved_at": None}
        expired = _missing_login(service, cookies)
        return {"service": service, "logged_in": not expired, "expired": expired, "saved_at": saved_at}

    def soundcloud_token(self) -> str | None:
        try:
            cookies = parse_netscape(self._file("soundcloud").read_text(encoding="utf-8"))
        except OSError:
            return None
        return next((c.value for c in cookies if c.name == "oauth_token"), None)

    def test_soundcloud(self) -> str:
        """Fragt das eigene Profil ab. Liefert den Benutzernamen."""
        token = self.soundcloud_token()
        if not token:
            raise AccountError("Nicht angemeldet")
        try:
            response = requests.get(
                "https://api-v2.soundcloud.com/me", headers={"Authorization": f"OAuth {token}"}, timeout=20
            )
        except requests.RequestException as exc:
            raise AccountError("SoundCloud ist gerade nicht erreichbar") from exc
        if response.status_code == 401:
            raise AccountError("SoundCloud lehnt die Anmeldung ab. Bitte neu anmelden.")
        if not response.ok:
            raise AccountError(f"SoundCloud konnte die Anmeldung nicht bestätigen (HTTP {response.status_code})")
        try:
            return str(response.json().get("username") or "SoundCloud-Konto")
        except ValueError as exc:
            raise AccountError("Unerwartete Antwort von SoundCloud") from exc
