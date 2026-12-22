#!/usr/bin/env python3
"""Check the brain's local fallback path and print one short report.

Run from the repo folder:

    .venv/bin/python scripts/check_local_brain.py

Paste the whole output. No secrets are printed: only the JARVIS_* lines
that choose the brain and the model.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FALLBACK = "ollama/qwen3:8b"
OLLAMA_MODEL = "qwen3:8b"
PROMPT = "Reply with exactly: OK"


def section(title: str) -> None:
    print(f"\n== {title} ==", flush=True)


def run(cmd: list[str], timeout: float, cwd: Path | None = None) -> tuple[int, str, float]:
    """Run a command with a time limit; return (code, combined output, seconds)."""
    start = time.monotonic()
    try:
        proc = subprocess.run(
            cmd, cwd=str(cwd or ROOT), stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, errors="replace", timeout=timeout,
        )
        return proc.returncode, proc.stdout, time.monotonic() - start
    except subprocess.TimeoutExpired as e:
        out = e.output if isinstance(e.output, str) else (e.output or b"").decode(errors="replace")
        return 124, out + f"\n[TIMED OUT after {timeout:.0f}s]", time.monotonic() - start
    except OSError as e:
        return 127, f"[could not start: {e}]", time.monotonic() - start


def tail(text: str, lines: int = 8, width: int = 1200) -> str:
    text = "\n".join(text.strip().splitlines()[-lines:])
    return text[-width:]


def main() -> int:
    section("tools")
    for name in ("opencode", "ollama"):
        path = shutil.which(name)
        print(f"{name}: {path or 'NOT ON PATH'}")
        if path:
            code, out, _ = run([name, "--version"], 10)
            print(f"  version: {tail(out, 1, 80)} (exit {code})")

    section(".env brain/model lines")
    env_file = ROOT / ".env"
    keys = ("JARVIS_CLAUDE_PATH", "JARVIS_OPENCODE_", "JARVIS_BRAIN_", "JARVIS_WHISPER_")
    if env_file.exists():
        found = [ln.strip() for ln in env_file.read_text(errors="replace").splitlines()
                 if ln.strip().startswith(keys)]
        print("\n".join(found) if found else "(none)")
    else:
        print(f"(no {env_file})")

    section("ollama server (127.0.0.1:11434)")
    try:
        with urllib.request.urlopen("http://127.0.0.1:11434/api/tags", timeout=5) as resp:
            data = json.loads(resp.read().decode())
        names = [m.get("name", "?") for m in data.get("models", [])]
        print("reachable; models:", ", ".join(names) or "(none)")
    except Exception as e:
        print(f"NOT reachable: {e}")
        print("Fix: brew services start ollama   (or run: ollama serve)")

    section(f"ollama run {OLLAMA_MODEL} (limit 120s)")
    code, out, secs = run(["ollama", "run", OLLAMA_MODEL, "Say OK"], 120)
    print(f"exit={code}  time={secs:.1f}s")
    print(tail(out, 6))

    section(f"opencode -> {FALLBACK} (limit 200s)")
    code, out, secs = run(["opencode", "run", "--format", "json", "--model",
                           FALLBACK, "--", PROMPT], 200)
    print(f"exit={code}  time={secs:.1f}s")
    print(tail(out, 8))

    section("opencode default model (limit 60s)")
    code, out, secs = run(["opencode", "run", "--format", "json", "--", PROMPT], 60)
    print(f"exit={code}  time={secs:.1f}s")
    print(tail(out, 6))

    print("\n== done ==")
    return 0


if __name__ == "__main__":
    sys.exit(main())
