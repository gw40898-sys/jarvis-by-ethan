"""
local_whisper.py — Free, on-device speech-to-text for the microphone.

Chrome's Web Speech API streams audio to Google's speech service, and Electron
does not ship that service, so the mic is silent inside an Electron window.
This module is the fallback: it runs OpenAI's Whisper model on this machine
with `whisper-cli` (Homebrew `whisper.cpp`). No API key, no network after the
one-time model download, no per-minute cost.

Why the CLI and not `pip install faster-whisper`: faster-whisper needs PyAV
and onnxruntime, which have no wheels for Python 3.15 yet, so the install
fails on a current macOS Python. whisper.cpp is a native binary, uses Metal
on Apple Silicon, and has no Python dependencies.

Setup:  brew install whisper.cpp
The model (ggml-base.en.bin, ~148 MB) downloads on first use into
`$JARVIS_DATA_DIR/whisper/` (default `data/whisper/`).
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Optional

import httpx

import data_paths

log = logging.getLogger("jarvis.whisper")

DEFAULT_MODEL = "base.en"
MODEL_URL = "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/{filename}"

INSTALL_HINT = ("Local Whisper is not installed. Run: brew install whisper.cpp"
                " (then try again; the model downloads on first use)")

# Whisper on a short sentence finishes in a second or two. This cap only stops
# a wedged process from holding the worker thread forever.
TRANSCRIBE_TIMEOUT_SEC = 120

_lock = threading.Lock()


def model_name() -> str:
    return (os.getenv("JARVIS_WHISPER_MODEL") or "").strip() or DEFAULT_MODEL


def model_path() -> Path:
    """Where the ggml model file lives.

    JARVIS_WHISPER_MODEL may be a short name ("base.en", "tiny.en",
    "small.en") that resolves into the data dir, or a path to a .bin file.
    """
    raw = model_name()
    if raw.endswith(".bin") or os.sep in raw or "/" in raw:
        return Path(raw).expanduser()
    return data_paths.data_dir() / "whisper" / f"ggml-{raw}.bin"


def binary() -> Optional[str]:
    """Path to the whisper.cpp CLI, or None when it is not installed."""
    override = (os.getenv("JARVIS_WHISPER_BIN") or "").strip()
    if override:
        return override if Path(override).exists() else None
    for name in ("whisper-cli", "whisper-cpp"):
        found = shutil.which(name)
        if found:
            return found
    return None


def available() -> bool:
    """Is the whisper.cpp CLI installed? Cheap; nothing is downloaded."""
    return binary() is not None


def _ensure_model() -> Path:
    """Return the model file path, downloading it once if it is missing."""
    path = model_path()
    if path.exists():
        return path
    raw = model_name()
    if raw.endswith(".bin") or os.sep in raw or "/" in raw:
        raise WhisperUnavailable(
            f"Local Whisper model file not found: {path}. Set "
            "JARVIS_WHISPER_MODEL to a valid ggml .bin file.")
    path.parent.mkdir(parents=True, exist_ok=True)
    url = MODEL_URL.format(filename=path.name)
    log.info(f"downloading local Whisper model {path.name} from {url} "
             f"(one time, ~148 MB)")
    part = path.with_suffix(path.suffix + ".part")
    try:
        with httpx.stream("GET", url, follow_redirects=True,
                          timeout=httpx.Timeout(30.0, read=300.0)) as resp:
            if resp.status_code != 200:
                raise WhisperUnavailable(
                    f"Could not download the Whisper model (HTTP {resp.status_code}).")
            with open(part, "wb") as fh:
                for chunk in resp.iter_bytes():
                    fh.write(chunk)
        os.replace(part, path)
    except WhisperUnavailable:
        raise
    except Exception as e:
        raise WhisperUnavailable(f"Could not download the Whisper model: {e}") from e
    finally:
        try:
            if part.exists():
                part.unlink()
        except OSError:
            pass
    log.info(f"local Whisper model saved to {path}")
    return path


class WhisperUnavailable(RuntimeError):
    """whisper-cli is missing, or its model could not be loaded or downloaded."""


def transcribe(audio: bytes) -> str:
    """Transcribe 16 kHz mono 16-bit WAV bytes to plain text.

    Blocking: call from a worker thread. Raises WhisperUnavailable when the
    CLI or model is missing; other failures raise RuntimeError.
    """
    if not audio:
        return ""
    exe = binary()
    if not exe:
        raise WhisperUnavailable(INSTALL_HINT)
    with _lock:
        model = _ensure_model()
        language = (os.getenv("JARVIS_WHISPER_LANGUAGE") or "").strip() or "en"
        fd, wav_path = tempfile.mkstemp(prefix="jarvis-mic-", suffix=".wav")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(audio)
            proc = subprocess.run(
                [exe, "-m", str(model), "-f", wav_path,
                 "-nt", "-np", "-l", language, "-t", "4"],
                capture_output=True, text=True, timeout=TRANSCRIBE_TIMEOUT_SEC)
        except subprocess.TimeoutExpired as e:
            raise RuntimeError("whisper-cli timed out") from e
        finally:
            try:
                os.unlink(wav_path)
            except OSError:
                pass
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip().splitlines()
            tail = detail[-1] if detail else f"exit code {proc.returncode}"
            raise RuntimeError(f"whisper-cli failed: {tail}")
        lines = [line.strip() for line in (proc.stdout or "").splitlines()]
        return " ".join(line for line in lines if line).strip()
