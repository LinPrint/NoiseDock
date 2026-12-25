"""Ganzer Ablauf gegen einen lokalen HTTP-Server statt gegen echte Plattformen."""

import functools
import http.server
import subprocess
import threading
import time

import pytest
from fastapi.testclient import TestClient
from mutagen import File

import downloader
from app import create_app
from config import Paths
from sources import Collection, TrackRef, YtDlp

HEADERS = {"X-Requested-With": "klangdock"}
PLAYLIST = "https://www.youtube.com/playlist?list=PLtest"


class LocalYtDlp(YtDlp):
    """Echtes yt-dlp, aber mit festen Links auf den Testserver."""

    base = ""
    names = ["Erster Song", "fehlt", "Dritter Song"]

    def __init__(self, **kw):
        super().__init__(**kw, allowed_extractors=("generic", "html5"))

    def list(self, source, url):
        return Collection("Testliste", [
            TrackRef(source, f"id{n}", f"{self.base}/{'404' if t == 'fehlt' else 'ton'}.webm?{n}", t, "Testliste", "", n, len(self.names))
            for n, t in enumerate(self.names, 1)])

    def probe(self, url):
        info = super().probe(url)
        n = int(url[-1])
        info.update(id=f"id{n}", title=f"Band - {self.names[n - 1]}", thumbnail=f"{self.base}/cover.webp", upload_date="20240506")
        return info


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *_args):
        pass


@pytest.fixture
def client(tmp_path, monkeypatch):
    web = tmp_path / "web"
    web.mkdir()
    run = functools.partial(subprocess.run, check=True, capture_output=True)
    run(["ffmpeg", "-f", "lavfi", "-i", "sine=440:duration=3", "-c:a", "libopus", str(web / "ton.webm")])
    run(["ffmpeg", "-f", "lavfi", "-i", "testsrc=size=1280x720", "-frames:v", "1", str(web / "cover.webp")])
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=str(web)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    LocalYtDlp.base = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setattr(downloader, "YtDlp", LocalYtDlp)
    for name in ("MUSIC_DIR", "CONFIG_DIR", "LOG_DIR", "WORK_DIR", "LOGIN_PROFILE_DIR"):
        monkeypatch.setenv(name, str(tmp_path / name.lower()))
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    monkeypatch.delenv("APP_PASSWORD", raising=False)
    (tmp_path / "music_dir").mkdir()
    with TestClient(create_app(Paths()), headers=HEADERS) as test_client:
        test_client.put("/api/config", json={"min_delay_sec": 0, "max_delay_sec": 0, "max_retries": 0, "rate_limit": ""})
        yield test_client
    server.shutdown()


def run_job(client, **body):
    result = client.post("/api/jobs", json={"urls": [PLAYLIST], **body}).json()
    assert result["errors"] == []
    return wait(client, result["created"][0])


def wait(client, job_id, seconds=40):
    job = client.app.state.jobs.get(job_id)
    deadline = time.monotonic() + seconds
    while job.state in downloader.ACTIVE_JOB_STATES and time.monotonic() < deadline:
        time.sleep(0.05)
    return job


@pytest.mark.parametrize("fmt", ["mp3", "flac", "wav", "m4a", "ogg"])
def test_formats_tags_and_isolation(client, tmp_path, fmt):
    job = run_job(client, output_format=fmt, bitrate="192k")
    assert [t.state for t in job.tracks] == ["done", "failed", "done"], [t.message for t in job.tracks]
    assert job.state == "partial"
    music = tmp_path / "music_dir"
    assert sorted(p.name for p in music.iterdir()) == [f"Band - Dritter Song.{fmt}", f"Band - Erster Song.{fmt}"]
    audio = File(music / f"Band - Erster Song.{fmt}")
    assert audio.info.length == pytest.approx(3, abs=0.2)
    text = str(dict(audio.tags) if audio.tags else "") + str(getattr(audio, "pictures", ""))
    assert "Erster Song" in text and "Band" in text
    assert any(key in text for key in ("APIC", "covr", "metadata_block_picture", "Picture"))
    # Archiv: zweiter Lauf lädt nur den fehlgeschlagenen Track erneut.
    again = run_job(client, output_format=fmt)
    assert [t.state for t in again.tracks] == ["skipped", "failed", "skipped"]
    assert (tmp_path / "config_dir/archive.txt").read_text().splitlines() == ["youtube id1", "youtube id3"]
    forced = run_job(client, output_format=fmt, ignore_archive=True)
    assert [t.state for t in forced.tracks] == ["done", "failed", "done"] and len(list(music.iterdir())) == 2
    assert not any((tmp_path / "work_dir/jobs").iterdir())


def test_retry_and_rename(client, tmp_path):
    client.put("/api/config", json={"on_exists": "rename"})
    (tmp_path / "music_dir/Band - Erster Song.mp3").write_bytes(b"alt")
    job = run_job(client)
    assert (tmp_path / "music_dir/Band - Erster Song (2).mp3").exists()
    assert client.post(f"/api/jobs/{job.id}/retry").status_code == 200
    assert [t.state for t in wait(client, job.id).tracks] == ["done", "failed", "done"]


def test_cancel_during_pause(client):
    client.put("/api/config", json={"min_delay_sec": 60, "max_delay_sec": 60})
    job_id = client.post("/api/jobs", json={"urls": [PLAYLIST]}).json()["created"][0]
    job = client.app.state.jobs.get(job_id)
    deadline = time.monotonic() + 20
    while job.state != "waiting" and time.monotonic() < deadline:
        time.sleep(0.05)
    client.post(f"/api/jobs/{job_id}/cancel")
    wait(client, job_id, 5)
    assert job.state == "cancelled" and [t.state for t in job.tracks] == ["done", "cancelled", "cancelled"]


def test_target_missing(client, tmp_path):
    (tmp_path / "music_dir").rmdir()
    response = client.post("/api/jobs", json={"urls": [PLAYLIST]})
    assert response.status_code == 503 and "existiert nicht" in response.json()["detail"]
    assert client.get("/api/status").json()["target"]["ok"] is False


def test_api_guards(client, monkeypatch):
    assert client.post("/api/jobs", json={"urls": [PLAYLIST]}, headers={"X-Requested-With": ""}).status_code == 403
    assert client.put("/api/config", json={"filename_template": "../{title}"}).status_code == 422
    assert client.put("/api/config", json={"rate_limit": "viel"}).json()["detail"].startswith("Ungültiges Bandbreitenlimit")
    bad = client.post("/api/accounts/soundcloud/token", json={"token": "x" * 700})
    assert bad.status_code == 422 and "xxx" not in bad.text
    assert "Klangdock" in client.get("/").text


def test_password(client, monkeypatch):
    monkeypatch.setenv("APP_PASSWORD", "pässwort")
    with TestClient(create_app(Paths()), headers=HEADERS) as locked:
        assert locked.get("/api/health").status_code == 200
        assert locked.get("/").status_code == 401
        assert locked.get("/api/status", auth=("admin", "falsch")).status_code == 401
        assert locked.get("/api/status", auth=("admin".encode(), "pässwort".encode())).status_code == 200
