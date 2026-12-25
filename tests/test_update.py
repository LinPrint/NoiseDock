"""Updates: Launcher mit echten Prozessen, Paketprüfung und Rollback."""

import hashlib
import io
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.request
import zipfile
from pathlib import Path

import pytest

import updater
from updater import UpdateError, Updater, same_version, unpack_zip, version_key
from version import VERSION

ROOT = Path(__file__).resolve().parents[1]


def package(version, /, **replace):
    """Baut ein Release-Paket aus dem aktuellen Code."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for file in [*ROOT.glob("*.py"), *ROOT.glob("templates/*"), *ROOT.glob("static/*")]:
            text = file.read_text(encoding="utf-8")
            if file.name == "version.py":
                text = text.replace(f'"{VERSION}"', f'"{version}"')
            archive.writestr(file.relative_to(ROOT).as_posix(), replace.get(file.stem, text))
    return buffer.getvalue()


@pytest.fixture
def make(tmp_path, monkeypatch):
    monkeypatch.setenv("NOISEDOCK_LAUNCHER", "1")
    monkeypatch.setenv("NOISEDOCK_IMAGE", json.dumps({"app": VERSION, "ytdlp": "1.0"}))

    def build(version, data, checksum=None):
        instance = Updater(tmp_path / "updates", tmp_path / "config.json", "a/b", "", lambda *_a: None)
        instance._releases = {"ytdlp": (time.time(), []), "app": (time.time(), [
            {"version": version, "date": "", "url": "", "notes": "", "prerelease": "-" in version, "package": "p", "checksum": "c"}])}
        digest = checksum or hashlib.sha256(data).hexdigest()
        monkeypatch.setattr(instance, "_download", lambda url: data if url == "p" else f"{digest}  datei\n".encode())
        return instance
    return build


def install(instance, version, channel="stable"):
    restarted = []
    instance.start("app", version, channel, lambda: restarted.append(1))
    deadline = time.monotonic() + 60
    while instance._busy and time.monotonic() < deadline:
        time.sleep(0.05)
    return bool(restarted), instance._progress["error"]


def test_versions():
    assert version_key("2026.10.2") > version_key("2026.9.30") and same_version("2026.06.09", "2026.6.9")
    assert version_key("1.2.0-rc1") < version_key("1.2.0") < version_key("1.2.1-rc1")


def test_install_confirm_rollback(make, tmp_path):
    instance = make("9.0.0", package("9.0.0"))
    assert instance.info("stable")["components"]["app"]["available"]
    assert install(instance, "9.0.0") == (True, "")
    state = instance._state()
    assert state["app"] == "9.0.0" and state["pending"]["from"] == VERSION
    with pytest.raises(UpdateError):
        instance.rollback(lambda: None)
    instance.confirm()
    assert instance.info("stable")["history"][0]["result"] == "ok"
    instance.rollback(lambda: None)
    assert instance._state()["app"] is None


@pytest.mark.parametrize(("version", "data", "checksum", "message"), [
    ("9.0.0", package("9.0.0"), "0" * 64, "Prüfsumme"),
    ("9.0.0", package("9.0.1"), None, "erwartete Version"),
    ("9.0.0", package("9.0.0", version='VERSION = "9.0.0"\nRUNTIME = 99\n'), None, "neues Docker-Image"),
    ("9.0.0", package("9.0.0", naming="kaputt("), None, "Selbsttest"),
    ("9.0.0", b"kein zip", None, "beschädigt"),
])
def test_bad_packages(make, tmp_path, version, data, checksum, message):
    instance = make(version, data, checksum)
    restarted, error = install(instance, version)
    assert not restarted and message in error
    assert not instance._state().get("app") and not (tmp_path / "updates/app" / version).exists()


def test_zip_traversal(tmp_path):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("../boese.py", "x")
    with pytest.raises(UpdateError):
        unpack_zip(buffer.getvalue(), tmp_path / "ziel")
    assert not (tmp_path / "boese.py").exists()


def test_prerelease_needs_test_channel(make):
    instance = make("9.0.0-rc1", package("9.0.0-rc1"))
    assert not instance.info("stable")["components"]["app"]["available"]
    with pytest.raises(UpdateError):
        instance.start("app", "9.0.0-rc1", "stable", lambda: None)
    assert install(instance, "9.0.0-rc1", "test") == (True, "")


# --- Launcher ---------------------------------------------------------------------


@pytest.fixture
def launched(tmp_path):
    """Startet launcher.py wie im Container, aus einer Kopie als „Image“."""
    image = tmp_path / "image"
    image.mkdir()
    for item in ROOT.glob("*.py"):
        shutil.copy2(item, image)
    for name in ("templates", "static"):
        shutil.copytree(ROOT / name, image / name)
    (tmp_path / "music").mkdir()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    environment = {**os.environ, "MUSIC_DIR": str(tmp_path / "music"), "CONFIG_DIR": str(tmp_path / "config"), "LOG_DIR": str(tmp_path / "logs"),
                   "WORK_DIR": str(tmp_path / "work"), "APP_PORT": str(port), "APP_HOST": "127.0.0.1", "UPDATE_REPO": "-", "UPDATE_CONFIRM_TIMEOUT": "20"}
    process = None

    def start():
        nonlocal process
        process = subprocess.Popen([sys.executable, str(image / "launcher.py")], env=environment)

        def version(wanted, seconds=60):
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            deadline, found = time.monotonic() + seconds, None
            while time.monotonic() < deadline:
                try:
                    found = json.load(opener.open(f"http://127.0.0.1:{port}/api/status", timeout=3))["app_version"]
                    if found == wanted:
                        return found
                except OSError:
                    pass
                time.sleep(0.2)
            return found
        return process, version

    yield tmp_path / "config/updates", image, start
    if process and process.poll() is None:
        process.kill()


def put_update(updates, version, broken=False):
    folder = updates / "app" / version
    folder.mkdir(parents=True)
    unpack_zip(package(version, **({"app": "raise SystemExit(3)"} if broken else {})), folder)
    (updates / "state.json").write_text(json.dumps({
        "base": None, "app": version, "ytdlp": None, "previous": {"app": None, "ytdlp": None},
        "pending": {"component": "app", "from": VERSION, "to": version, "starts": 0}}))


def set_base(updates):
    import launcher
    state = json.loads((updates / "state.json").read_text())
    state["base"] = launcher.image_versions()
    (updates / "state.json").write_text(json.dumps(state))


def wait_state(updates, check, seconds=40):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        state = json.loads((updates / "state.json").read_text())
        if check(state):
            return state
        time.sleep(0.2)
    return state


def test_launcher_runs_and_confirms_update(launched):
    updates, _image, start = launched
    put_update(updates, "9.0.0")
    set_base(updates)
    process, version = start()
    assert version("9.0.0") == "9.0.0"
    state = wait_state(updates, lambda s: s["pending"] is None)
    assert state["app"] == "9.0.0" and state["history"][0]["result"] == "ok"
    process.send_signal(signal.SIGTERM)
    assert process.wait(15) == 0


def test_launcher_rolls_back_broken_update(launched):
    updates, _image, start = launched
    put_update(updates, "9.0.0", broken=True)
    set_base(updates)
    _process, version = start()
    assert version(VERSION) == VERSION
    state = json.loads((updates / "state.json").read_text())
    assert state["app"] is None and state["history"][0]["result"] == "auto-rollback"


def test_new_image_replaces_overlay(launched):
    updates, _image, start = launched
    put_update(updates, "9.0.0")  # base passt nicht: Das Image wurde seither neu gebaut
    _process, version = start()
    assert version(VERSION) == VERSION
