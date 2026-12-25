"""Bandbreitenlimit, zufällige Pausen und exponentieller Backoff."""

from __future__ import annotations

import logging
import random
import re
import threading
from collections.abc import Callable
from typing import TypeVar

log = logging.getLogger("noisedock.throttle")
T = TypeVar("T")

_RATE = re.compile(r"(\d+(?:\.\d+)?)([KMG]?)")
_FACTOR = {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3}

# Nur vorübergehende Fehler. "Nicht verfügbar", DRM usw. werden bewusst nicht wiederholt.
_RETRYABLE = re.compile(
    r"\b429\b|too many requests|rate.?limit|timed? ?out|timeout|temporar|connection (?:reset|aborted|refused|error)"
    r"|remote end closed|incompleteread|incomplete read|\b50[0234]\b|bad gateway|service unavailable"
    r"|name resolution|network is unreachable|ssl.*eof",
    re.IGNORECASE,
)
_RATE_LIMITED = re.compile(r"\b429\b|too many requests|rate.?limit", re.IGNORECASE)


class Cancelled(Exception):
    """Der Job wurde vom Benutzer abgebrochen."""


def parse_rate(value: str) -> int | None:
    """'500K', '1M', '2.5M' -> Bytes pro Sekunde. Leer oder '0' bedeutet unbegrenzt."""
    text = value.strip().upper()
    if text in {"", "0"}:
        return None
    match = _RATE.fullmatch(text)
    if not match or float(match[1]) <= 0:
        raise ValueError("Ungültiges Bandbreitenlimit. Beispiele: 500K, 1M, 2M")
    rate = int(float(match[1]) * _FACTOR[match[2]])
    if rate < 1024:
        raise ValueError("Das Bandbreitenlimit muss mindestens 1K betragen")
    return rate


def is_retryable(exc: BaseException) -> bool:
    """Prüft die Exception samt Ursachenkette auf vorübergehende Netzwerkfehler."""
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, (TimeoutError, ConnectionError)) or _RETRYABLE.search(str(current)):
            return True
        current = current.__cause__ or current.__context__
    return False


def is_rate_limited(exc: BaseException) -> bool:
    return bool(_RATE_LIMITED.search(str(exc)))


class Bandwidth:
    """Teilt das Limit auf alle gerade ladenden Aufträge auf, damit die Summe eingehalten wird."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active: dict[str, Callable[[int | None], None]] = {}
        self._total: int | None = None

    def set_total(self, rate: int | None) -> None:
        with self._lock:
            self._total = rate
            self._share()

    def enter(self, key: str, apply: Callable[[int | None], None]) -> None:
        with self._lock:
            self._active[key] = apply
            self._share()

    def leave(self, key: str) -> None:
        with self._lock:
            if self._active.pop(key, None):
                self._share()

    def _share(self) -> None:
        share = max(1024, self._total // len(self._active)) if self._total and self._active else None
        for apply in self._active.values():
            apply(share)


class Throttle:
    """Drosselung für einen Job. Alle Wartezeiten sind sofort abbrechbar."""

    def __init__(
        self,
        *,
        min_delay: float,
        max_delay: float,
        max_retries: int,
        backoff_base: float,
        backoff_max: float,
        cancel: threading.Event,
        on_wait: Callable[[str, float], None] | None = None,
    ) -> None:
        self.min_delay = min_delay
        self.max_delay = max(min_delay, max_delay)
        self.max_retries = max_retries
        self.backoff_base = backoff_base
        self.backoff_max = backoff_max
        self.cancel = cancel
        self._on_wait = on_wait or (lambda _reason, _seconds: None)

    def check(self) -> None:
        if self.cancel.is_set():
            raise Cancelled

    def sleep(self, seconds: float, reason: str) -> None:
        self.check()
        if seconds <= 0:
            return
        self._on_wait(reason, seconds)
        if self.cancel.wait(seconds):
            raise Cancelled

    def pause_between_tracks(self) -> None:
        self.sleep(random.uniform(self.min_delay, self.max_delay), "Pause zwischen Tracks")

    def backoff_seconds(self, attempt: int, rate_limited: bool = False) -> float:
        """Verdoppelt pro Versuch; bei 429 mit doppeltem Startwert, dazu bis 25 % Zufall."""
        base = self.backoff_base * (2 if rate_limited else 1)
        return min(self.backoff_max, base * 2**attempt * random.uniform(1.0, 1.25))

    def run(self, action: Callable[[], T], label: str) -> T:
        """Führt eine Aktion aus und wiederholt sie bei vorübergehenden Fehlern."""
        attempt = 0
        while True:
            self.check()
            try:
                return action()
            except Cancelled:
                raise
            except Exception as exc:
                if attempt >= self.max_retries or not is_retryable(exc):
                    raise
                limited = is_rate_limited(exc)
                seconds = self.backoff_seconds(attempt, limited)
                attempt += 1
                log.warning(
                    "%s: %s – Versuch %d/%d in %.0f s",
                    label, "Rate-Limit" if limited else "Netzwerkfehler", attempt, self.max_retries, seconds,
                )
                self.sleep(seconds, "Rate-Limit" if limited else "Netzwerkfehler")
