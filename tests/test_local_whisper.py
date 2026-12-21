"""Local Whisper mic: the free, on-device speech-to-text fallback for Electron.

The endpoint is tested with a stand-in transcriber so no model is downloaded
and no package beyond the app's own is needed.
"""

import importlib
import sys
import types
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent.parent))

DASHBOARD_ORIGIN = "http://localhost:5173"
HOSTILE_ORIGIN = "http://evil.example"


@pytest.fixture
def server_client(monkeypatch, tmp_path):
    monkeypatch.setenv("JARVIS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("JARVIS_PORT", "8340")
    monkeypatch.delenv("JARVIS_ALLOWED_ORIGINS", raising=False)
    import data_paths
    importlib.reload(data_paths)
    import run_store
    importlib.reload(run_store)
    import server
    importlib.reload(server)
    run_store.init_db()
    with TestClient(server.app) as c:
        yield c, server


def test_transcribe_endpoint_returns_text(server_client, monkeypatch):
    c, server = server_client
    monkeypatch.setattr(server.local_whisper, "available", lambda: True)
    seen = {}

    def fake_transcribe(audio: bytes) -> str:
        seen["audio"] = audio
        return "  Good evening, sir.  "

    monkeypatch.setattr(server.local_whisper, "transcribe", fake_transcribe)

    r = c.post("/api/transcribe", content=b"RIFFfake-wav",
               headers={"Origin": DASHBOARD_ORIGIN})
    assert r.status_code == 200
    assert r.json()["text"] == "  Good evening, sir.  "
    assert seen["audio"] == b"RIFFfake-wav"


def test_transcribe_endpoint_is_gated_like_every_other_post(server_client,
                                                            monkeypatch):
    c, server = server_client
    monkeypatch.setattr(server.local_whisper, "available", lambda: True)
    called = []

    def fake_transcribe(audio: bytes) -> str:
        called.append(audio)
        return "nope"

    monkeypatch.setattr(server.local_whisper, "transcribe", fake_transcribe)

    assert c.post("/api/transcribe", content=b"abc").status_code == 403
    assert c.post("/api/transcribe", content=b"abc",
                  headers={"Origin": HOSTILE_ORIGIN}).status_code == 403
    assert called == []


def test_transcribe_endpoint_rejects_empty_and_oversize(server_client,
                                                         monkeypatch):
    c, server = server_client
    monkeypatch.setattr(server.local_whisper, "available", lambda: True)
    headers = {"Origin": DASHBOARD_ORIGIN}

    assert c.post("/api/transcribe", content=b"", headers=headers).status_code == 400
    big = b"x" * (server.MAX_TRANSCRIBE_BYTES + 1)
    assert c.post("/api/transcribe", content=big, headers=headers).status_code == 413


def test_transcribe_endpoint_says_how_to_install_when_missing(server_client):
    c, server = server_client
    r = c.post("/api/transcribe", content=b"abc",
               headers={"Origin": DASHBOARD_ORIGIN})
    assert r.status_code in (503, 200)
    if r.status_code == 503:
        assert "faster-whisper" in r.json()["error"]


def test_unavailable_model_is_a_clear_503(server_client, monkeypatch):
    c, server = server_client
    monkeypatch.setattr(server.local_whisper, "available", lambda: True)

    def boom(audio: bytes) -> str:
        raise server.local_whisper.WhisperUnavailable("model download failed")

    monkeypatch.setattr(server.local_whisper, "transcribe", boom)
    r = c.post("/api/transcribe", content=b"abc",
               headers={"Origin": DASHBOARD_ORIGIN})
    assert r.status_code == 503
    assert "model download failed" in r.json()["error"]


def test_transcribe_uses_faster_whisper_model_and_joins_segments(monkeypatch):
    import local_whisper

    monkeypatch.setattr(local_whisper, "_model", None)
    monkeypatch.setattr(local_whisper, "_model_name", None)
    monkeypatch.setenv("JARVIS_WHISPER_MODEL", "tiny.en")
    monkeypatch.setenv("JARVIS_WHISPER_LANGUAGE", "en")
    seen = {}

    class FakeSegment:
        def __init__(self, text):
            self.text = text

    class FakeModel:
        def __init__(self, name, device, compute_type):
            seen["init"] = (name, device, compute_type)

        def transcribe(self, audio, **kwargs):
            seen["audio"] = audio.read()
            seen["kwargs"] = kwargs
            return iter([FakeSegment(" Hello, "), FakeSegment("sir. ")]), None

    fake_module = types.ModuleType("faster_whisper")
    fake_module.WhisperModel = FakeModel
    monkeypatch.setitem(sys.modules, "faster_whisper", fake_module)

    assert local_whisper.available() is True
    assert local_whisper.transcribe(b"wav-bytes") == "Hello, sir."
    assert seen["init"] == ("tiny.en", "cpu", "int8")
    assert seen["audio"] == b"wav-bytes"
    assert seen["kwargs"]["language"] == "en"


def test_available_is_false_without_the_package(monkeypatch):
    import local_whisper
    monkeypatch.setitem(sys.modules, "faster_whisper", None)
    assert local_whisper.available() is False
    monkeypatch.setattr(local_whisper, "_model", None)
    monkeypatch.setattr(local_whisper, "_model_name", None)
    with pytest.raises(local_whisper.WhisperUnavailable):
        local_whisper.transcribe(b"wav")
