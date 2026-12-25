"""Prüfung des Zielverzeichnisses, sichere Dateinamen und atomares Ablegen."""

from __future__ import annotations

import errno
import logging
import os
import re
import shutil
import unicodedata
import uuid
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

log = logging.getLogger("noisedock.storage")

# Auf SMB/Windows verboten: < > : " / \ | ? * und Steuerzeichen.
_REPLACEMENTS = str.maketrans({":": "-", '"': "'", "/": "-", "\\": "-", "|": "-", "<": "(", ">": ")", "?": "", "*": ""})
_RESERVED = re.compile(r"(con|prn|aux|nul|com[0-9]|lpt[0-9])(\..*)?", re.IGNORECASE)
_NETWORK_FS = ("cifs", "smb3", "smbfs", "nfs", "nfs4", "fuse.sshfs", "9p", "virtiofs")
MAX_NAME_BYTES = 200
MIN_FREE_BYTES = 200 * 1024**2


class StorageError(Exception):
    """Das Zielverzeichnis ist nicht nutzbar."""


@dataclass(frozen=True, slots=True)
class TargetStatus:
    ok: bool
    message: str
    path: str
    filesystem: str = ""
    is_network: bool = False
    free_bytes: int | None = None
    total_bytes: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def filesystem_type(path: Path) -> str:
    """Dateisystemtyp des tiefsten Mounts, z. B. 'cifs', 'nfs4' oder 'ext4'."""
    try:
        lines = Path("/proc/self/mountinfo").read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    target = path.resolve()
    best_length, best_type = -1, ""
    for line in lines:
        left, _, right = line.partition(" - ")
        fields = left.split()
        if len(fields) < 5 or not right:
            continue
        mount = Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), fields[4]))
        if (mount == target or mount in target.parents) and len(mount.parts) >= best_length:
            best_length, best_type = len(mount.parts), right.split()[0]
    return best_type


def check_target(path: Path, marker: str = "") -> TargetStatus:
    """Prüft Existenz, optional Markerdatei, Schreibrecht (mit Testdatei) und Speicherplatz."""
    shown = str(path)
    try:
        if not path.exists():
            return TargetStatus(False, "Zielverzeichnis existiert nicht. Ist das Volume gemountet?", shown)
        if not path.is_dir():
            return TargetStatus(False, "Zielpfad ist kein Verzeichnis.", shown)
        fs = filesystem_type(path)
        network = fs in _NETWORK_FS
        if marker and not (path / marker).exists():
            return TargetStatus(
                False, f"Markerdatei „{marker}“ fehlt. Die NAS-Freigabe ist vermutlich nicht gemountet.",
                shown, fs, network,
            )
        probe = path / f".noisedock-{uuid.uuid4().hex}.tmp"
        try:
            probe.write_bytes(b"ok")
        finally:
            probe.unlink(missing_ok=True)
        usage = shutil.disk_usage(path)
    except PermissionError:
        return TargetStatus(
            False, f"Keine Schreibrechte für UID {os.getuid()} / GID {os.getgid()}. PUID/PGID oder Mount-Optionen anpassen.",
            shown,
        )
    except OSError as exc:
        reasons = {
            errno.EROFS: "Zielverzeichnis ist schreibgeschützt gemountet.",
            errno.ENOSPC: "Zielverzeichnis ist voll.",
            errno.ESTALE: "NAS-Verbindung veraltet (stale handle). Freigabe neu mounten.",
            errno.EHOSTDOWN: "NAS nicht erreichbar.",
        }
        return TargetStatus(False, reasons.get(exc.errno or 0, f"Zielverzeichnis nicht nutzbar: {exc.strerror}"), shown)
    if usage.free < MIN_FREE_BYTES:
        return TargetStatus(False, "Weniger als 200 MB frei.", shown, fs, network, usage.free, usage.total)
    return TargetStatus(True, "Erreichbar und beschreibbar", shown, fs, network, usage.free, usage.total)


def check_location(base: Path, folder: str, marker: str = "", create: bool = False) -> TargetStatus:
    """Prüft einen Speicherort. Der Unterordner darf fehlen, sein Laufwerk nicht."""
    status = check_target(base, marker)
    path = base / folder
    if not status.ok or not folder:
        return replace(status, path=str(path))
    if not path.exists():
        if not create:
            return replace(status, path=str(path), message="Bereit, der Ordner entsteht beim ersten Download")
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return TargetStatus(False, f"Ordner konnte nicht angelegt werden: {exc.strerror}", str(path), status.filesystem, status.is_network)
    return check_target(path)


def truncate_bytes(text: str, limit: int) -> str:
    """Kürzt auf eine UTF-8-Bytelänge, ohne ein Zeichen zu zerschneiden."""
    return text.encode("utf-8")[:limit].decode("utf-8", "ignore")


def sanitize_component(value: str, *, ascii_only: bool = False, fallback: str = "Unbenannt") -> str:
    """Macht einen einzelnen Datei- oder Ordnernamen sicher für Linux und SMB."""
    text = unicodedata.normalize("NFC", value)
    if ascii_only:
        for source, target in {"ä": "ae", "ö": "oe", "ü": "ue", "Ä": "Ae", "Ö": "Oe", "Ü": "Ue", "ß": "ss",
                               "–": "-", "—": "-", "’": "'", "ø": "o", "Ø": "O", "æ": "ae", "Æ": "Ae"}.items():
            text = text.replace(source, target)
        text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    text = re.sub(r"\s*:\s+", " - ", text)  # "Best of: 2021" -> "Best of - 2021", aber "12:30" -> "12-30"
    text = text.translate(_REPLACEMENTS)
    text = "".join(c for c in text if unicodedata.category(c) not in {"Cc", "Cf", "Cs"} or c == "\u200d")
    text = re.sub(r"\s+", " ", text).strip()
    text = truncate_bytes(text, MAX_NAME_BYTES).strip().rstrip(". ").lstrip(".")
    text = text.strip()
    if _RESERVED.fullmatch(text):
        text = f"_{text}"
    return text or fallback


def resolve_inside(root: Path, relative: Path) -> Path:
    """Verhindert, dass ein Name aus dem Zielverzeichnis herausführt."""
    base = root.resolve()
    target = (base / relative).resolve()
    if base != target and base not in target.parents:
        raise StorageError("Dateiname führt aus dem Zielverzeichnis heraus")
    return target


def free_name(target: Path) -> Path:
    """Hängt (2), (3) … an, bis der Name frei ist."""
    counter = 2
    candidate = target
    while candidate.exists():
        candidate = target.with_name(f"{target.stem} ({counter}){target.suffix}")
        counter += 1
    return candidate


def store_file(source: Path, target: Path) -> None:
    """Kopiert neben das Ziel und benennt dann um: Auf dem NAS liegt nie eine halbe Datei."""
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(f".{uuid.uuid4().hex}.part")
    try:
        with source.open("rb") as reader, partial.open("wb") as writer:
            shutil.copyfileobj(reader, writer, 1024 * 1024)
            writer.flush()
            os.fsync(writer.fileno())
        if partial.stat().st_size != source.stat().st_size:
            raise StorageError("Datei wurde unvollständig aufs Ziel geschrieben")
        partial.replace(target)
    except OSError as exc:
        raise StorageError(f"Schreiben ins Zielverzeichnis fehlgeschlagen: {exc.strerror or exc}") from exc
    finally:
        try:
            partial.unlink(missing_ok=True)
        except OSError:
            log.warning("Temporäre Datei konnte nicht entfernt werden: %s", partial)
    source.unlink(missing_ok=True)
