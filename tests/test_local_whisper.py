"""Local Whisper mic: the free, on-device speech-to-text fallback for Electron.

Runs whisper.cpp's `whisper-cli` binary. The tests use a stand-in shell script
as the binary and a dummy model file, so no real model is downloaded.
"""

import importlib
import os
import stat
import sys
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


def _fake_cli(tmp_path: Path, stdout: str = " Hello, sir. \n\nHow can I help?\n") -> Path:
    """A stand-in whisper-cli that records its argv and prints fixed lines."""
    args_file = tmp_path / "args.txt"
    script = tmp_path / "whisper-cli"
    script.write_text(
        "#!/bin/sh\n"
        f"printf '%s\\n' \"$@\" > '{args_file}'\n"
        f"printf '{stdout}'\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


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
    assert r.status_code == 503
    assert "brew install whisper.cpp" in r.json()["error"]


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


def test_transcribe_runs_whisper_cli_on_a_temp_wav(monkeypatch, tmp_path):
    import local_whisper

    monkeypatch.setenv("JARVIS_DATA_DIR", str(tmp_path))
    cli = _fake_cli(tmp_path)
    monkeypatch.setenv("JARVIS_WHISPER_BIN", str(cli))
    monkeypatch.delenv("JARVIS_WHISPER_MODEL", raising=False)
    model = tmp_path / "whisper" / "ggml-base.en.bin"
    model.parent.mkdir(parents=True)
    model.write_bytes(b"fake model")

    assert local_whisper.available() is True
    assert local_whisper.model_path() == model
    assert local_whisper.transcribe(b"RIFFwav") == "Hello, sir. How can I help?"

    args = (tmp_path / "args.txt").read_text().splitlines()
    assert args[0] == "-m" and args[1] == str(model)
    assert args[2] == "-f" and args[3].endswith(".wav")
    assert "-l" in args and args[args.index("-l") + 1] == "en"
    # The temporary WAV is cleaned up after the call.
    assert not Path(args[3]).exists()


def test_model_env_can_be_a_full_bin_path(monkeypatch, tmp_path):
    import local_whisper

    custom = tmp_path / "my-model.bin"
    monkeypatch.setenv("JARVIS_WHISPER_MODEL", str(custom))
    assert local_whisper.model_path() == custom

    cli = _fake_cli(tmp_path)
    monkeypatch.setenv("JARVIS_WHISPER_BIN", str(cli))
    with pytest.raises(local_whisper.WhisperUnavailable) as exc:
        local_whisper.transcribe(b"RIFFwav")
    assert "not found" in str(exc.value)


def test_missing_binary_is_unavailable(monkeypatch, tmp_path):
    import local_whisper

    monkeypatch.setenv("JARVIS_WHISPER_BIN", str(tmp_path / "no-such-cli"))
    assert local_whisper.available() is False
    with pytest.raises(local_whisper.WhisperUnavailable) as exc:
        local_whisper.transcribe(b"RIFFwav")
    assert "brew install whisper.cpp" in str(exc.value)


def test_nonzero_exit_is_an_error(monkeypatch, tmp_path):
    import local_whisper

    monkeypatch.setenv("JARVIS_DATA_DIR", str(tmp_path))
    model = tmp_path / "whisper" / "ggml-base.en.bin"
    model.parent.mkdir(parents=True)
    model.write_bytes(b"fake model")
    script = tmp_path / "whisper-fail"
    script.write_text("#!/bin/sh\necho 'cannot load model' >&2\nexit 1\n")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("JARVIS_WHISPER_BIN", str(script))

    with pytest.raises(RuntimeError) as exc:
        local_whisper.transcribe(b"RIFFwav")
    assert "cannot load model" in str(exc.value)
