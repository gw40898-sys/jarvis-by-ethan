"""
local_whisper.py — Free, on-device speech-to-text for the microphone.

Chrome's Web Speech API streams audio to Google's speech service, and Electron
does not ship that service, so the mic is silent inside an Electron window.
This module is the fallback: it runs OpenAI's Whisper model on this machine via
`faster-whisper` (CPU, int8). No API key, no network after the one-time model
download, no per-minute cost.

`faster-whisper` is an optional dependency. It is imported lazily so JARVIS
still runs in Chrome when it is not installed; the /api/transcribe endpoint
then answers 503 with the install command.
"""
from __future__ import annotations

import io
import logging
import os
import threading

log = logging.getLogger("jarvis.whisper")

# Multi-lingual `small` is ~5x slower and larger; English-only `base.en` is the
# sweet spot for a voice assistant on a laptop (~150 MB, near real time).
DEFAULT_MODEL = "base.en"

INSTALL_HINT = "Local Whisper is not installed. Run: pip install faster-whisper"


class WhisperUnavailable(RuntimeError):
    """faster-whisper is missing, or its model could not be loaded."""


_model = None
_model_name = None
# The model is not re-entrant, and the server can take a second request while
# the first is still decoding. One transcription at a time.
_lock = threading.Lock()


def model_name() -> str:
    return (os.getenv("JARVIS_WHISPER_MODEL") or "").strip() or DEFAULT_MODEL


def available() -> bool:
    """Is faster-whisper installed? Cheap; no model is loaded."""
    try:
        import faster_whisper  # noqa: F401
    except Exception:
        return False
    return True


def _get_model():
    global _model, _model_name
    name = model_name()
    if _model is not None and _model_name == name:
        return _model
    try:
        from faster_whisper import WhisperModel
    except Exception as e:
        raise WhisperUnavailable(INSTALL_HINT) from e
    log.info("loading local Whisper model %r (the first run downloads it)", name)
    try:
        model = WhisperModel(name, device="cpu", compute_type="int8")
    except Exception as e:
        raise WhisperUnavailable(
            f"Could not load local Whisper model {name!r}: {e}") from e
    _model, _model_name = model, name
    return model


def transcribe(audio: bytes) -> str:
    """Transcribe WAV bytes to plain text. Blocking: call from a worker thread.

    Raises WhisperUnavailable when the package or its model cannot be loaded.
    """
    if not audio:
        return ""
    model = _get_model()
    language = (os.getenv("JARVIS_WHISPER_LANGUAGE") or "").strip() or None
    with _lock:
        segments, _info = model.transcribe(
            io.BytesIO(audio), language=language, beam_size=1, vad_filter=False)
        return " ".join(seg.text.strip() for seg in segments).strip()
