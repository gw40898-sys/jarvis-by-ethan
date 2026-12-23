"""StarNet — the local pixel-art AI agent station (github.com/androoAGI/starnet).

StarNet is a separate local app: a Node sidecar that serves its UI and agent
engine on http://127.0.0.1:8787 (`node sidecar/index.js`). This module lets
the JARVIS dashboard check whether it is installed and running, install it
from the public GitHub repo, start it, and stop the process JARVIS started.

Only a fixed repo URL and a fixed command are used. The folder is
`JARVIS_STARNET_DIR` or `<data_dir>/starnet` (data_paths.starnet_dir()).
"""

from __future__ import annotations

import atexit
import logging
import os
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx

import data_paths

log = logging.getLogger("jarvis.starnet")

REPO_URL = "https://github.com/androoAGI/starnet.git"
DEFAULT_PORT = 8787
START_TIMEOUT = 25.0


class StarNetError(Exception):
    """A StarNet problem with a sentence the dashboard can show."""


class StarNetNotInstalled(StarNetError):
    """The StarNet source folder is not there yet."""


class StarNetConflict(StarNetError):
    """The request does not fit the current state (nothing to stop)."""


def base_url() -> str:
    raw = os.getenv("JARVIS_STARNET_URL", "").strip()
    return raw.rstrip("/") if raw else f"http://127.0.0.1:{DEFAULT_PORT}"


def _port(url: str) -> int:
    try:
        parts = urlsplit(url)
        return parts.port or DEFAULT_PORT
    except ValueError:
        return DEFAULT_PORT


def _last_line(path: Path, limit: int = 300) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return lines[-1][:limit] if lines else ""


class StarNetManager:
    """One StarNet station per JARVIS data dir."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._log_file = None
        self._install_thread: threading.Thread | None = None
        self._install_error = ""
        self._start_error = ""

    # ── Probes ──────────────────────────────────────────────────────────

    def _probe(self, timeout: float = 1.5) -> bool:
        """True when StarNet answers its unauthenticated health probe."""
        try:
            with httpx.Client(timeout=timeout) as client:
                res = client.get(f"{base_url()}/api/health")
            return res.status_code == 200 and res.text.strip() == "ok"
        except Exception:
            return False

    def _has_source(self) -> bool:
        return (data_paths.starnet_dir() / "sidecar" / "index.js").is_file()

    def _has_deps(self) -> bool:
        return (data_paths.starnet_dir() / "node_modules" / "undici" / "package.json").is_file()

    def _installed(self) -> bool:
        """Source and its Node packages are both there."""
        return self._has_source() and self._has_deps()

    def _managed_alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def _installing(self) -> bool:
        return self._install_thread is not None and self._install_thread.is_alive()

    # ── Status ──────────────────────────────────────────────────────────

    def status(self) -> dict:
        url = base_url()
        directory = data_paths.starnet_dir()
        running = self._probe()
        managed = self._managed_alive() and running
        error = self._install_error or self._start_error
        return {
            "url": url,
            "repo": REPO_URL,
            "dir": str(directory),
            "installed": self._installed(),
            "running": running,
            "managed": managed,
            "installing": self._installing(),
            "node": shutil.which("node") is not None,
            "error": error,
        }

    # ── Install (shallow clone of the public repo) ──────────────────────

    def _clone(self) -> None:
        directory = data_paths.starnet_dir()
        log_path = data_paths.starnet_install_log_path()
        directory.parent.mkdir(parents=True, exist_ok=True)
        with open(log_path, "wb") as out:
            proc = subprocess.run(
                ["git", "clone", "--depth", "1", REPO_URL, str(directory)],
                stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                timeout=1800, check=False,
            )
        if proc.returncode != 0 or not (directory / "sidecar" / "index.js").is_file():
            detail = _last_line(log_path)
            # Remove only a partial copy this install made.
            if directory.exists() and not (directory / "sidecar" / "index.js").is_file():
                shutil.rmtree(directory, ignore_errors=True)
            raise StarNetError(
                "StarNet could not be downloaded."
                + (f" git said: {detail}" if detail else ""))

    def _install_deps(self) -> None:
        """Install StarNet's Node packages with one fixed npm command."""
        if self._has_deps():
            return
        npm = shutil.which("npm")
        if npm is None:
            raise StarNetError(
                "npm is needed to install StarNet's Node packages. "
                "Install Node.js from nodejs.org, then try again.")
        directory = data_paths.starnet_dir()
        log_path = data_paths.starnet_install_log_path()
        directory.parent.mkdir(parents=True, exist_ok=True)
        with open(log_path, "ab") as out:
            proc = subprocess.run(
                [npm, "ci", "--no-audit", "--no-fund"],
                cwd=str(directory), stdin=subprocess.DEVNULL, stdout=out,
                stderr=subprocess.STDOUT, timeout=1800, check=False,
            )
        if proc.returncode != 0 or not self._has_deps():
            detail = _last_line(log_path)
            raise StarNetError(
                "StarNet's Node packages could not be installed."
                + (f" npm said: {detail}" if detail else ""))

    def _run_install(self) -> None:
        try:
            if not self._has_source():
                self._clone()
            self._install_deps()
            self._install_error = ""
        except Exception as e:
            self._install_error = str(e) if isinstance(e, StarNetError) else (
                "StarNet could not be downloaded.")
            log.warning("starnet install failed: %s", e)

    def install(self) -> dict:
        with self._lock:
            if self._installed() or self._installing():
                return self.status()
            if not self._has_source() and shutil.which("git") is None:
                raise StarNetError(
                    "git is not installed. Install git, or download StarNet "
                    "from github.com/androoAGI/starnet/releases.")
            self._install_error = ""
            self._install_thread = threading.Thread(
                target=self._run_install, name="starnet-install", daemon=True)
            self._install_thread.start()
        return self.status()

    # ── Start / stop ────────────────────────────────────────────────────

    def start(self) -> dict:
        with self._lock:
            if self._probe():
                return self.status()
            if not self._installed():
                raise StarNetNotInstalled(
                    "StarNet is not installed yet. Install it first — JARVIS "
                    "clones the public GitHub repo for you.")
            node = shutil.which("node")
            if node is None:
                raise StarNetError(
                    "Node.js 18 or newer is needed to start StarNet. "
                    "Install it from nodejs.org, then try again.")
            if self._managed_alive():
                self._terminate_locked()

            directory = data_paths.starnet_dir()
            url = base_url()
            env = dict(os.environ)
            port = str(_port(url))
            env["PORT"] = port
            env["STARNET_PORT"] = port
            log_path = data_paths.starnet_log_path()
            log_path.parent.mkdir(parents=True, exist_ok=True)
            self._log_file = open(log_path, "wb")
            try:
                self._proc = subprocess.Popen(
                    [node, str(directory / "sidecar" / "index.js")],
                    cwd=str(directory), stdin=subprocess.DEVNULL,
                    stdout=self._log_file, stderr=subprocess.STDOUT,
                    start_new_session=True, env=env,
                )
            except OSError as e:
                self._close_log_locked()
                raise StarNetError(f"StarNet could not start: {e}")

            self._start_error = ""
            deadline = time.monotonic() + START_TIMEOUT
            while time.monotonic() < deadline:
                if self._probe(timeout=0.6):
                    return self.status()
                if not self._managed_alive():
                    break
                time.sleep(0.3)

            code = self._proc.poll() if self._proc is not None else None
            self._terminate_locked()
            detail = _last_line(log_path)
            self._start_error = (
                "StarNet did not start"
                + (f" (exit {code})" if code is not None else " in time")
                + (f": {detail}" if detail else "."))
            raise StarNetError(self._start_error)

    def _close_log_locked(self) -> None:
        if self._log_file is not None:
            try:
                self._log_file.close()
            except OSError:
                pass
            self._log_file = None

    def _terminate_locked(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None and proc.poll() is None:
            try:
                if hasattr(os, "killpg"):
                    os.killpg(proc.pid, signal.SIGTERM)
                else:
                    proc.terminate()
                proc.wait(timeout=5)
            except Exception:
                try:
                    if hasattr(os, "killpg"):
                        os.killpg(proc.pid, signal.SIGKILL)
                    else:
                        proc.kill()
                except Exception:
                    pass
        self._close_log_locked()

    def stop(self) -> dict:
        with self._lock:
            if self._managed_alive():
                self._terminate_locked()
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and self._probe(timeout=0.5):
                    time.sleep(0.2)
                self._start_error = ""
                return self.status()
            if self._probe():
                raise StarNetConflict(
                    "StarNet was not started by JARVIS. Close it from its own "
                    "window or terminal.")
            self._close_log_locked()
            return self.status()

    def shutdown(self) -> None:
        """Stop the StarNet child JARVIS started, if any (on JARVIS exit)."""
        with self._lock:
            if self._managed_alive():
                self._terminate_locked()


_manager: StarNetManager | None = None


def manager() -> StarNetManager:
    global _manager
    if _manager is None:
        _manager = StarNetManager()
    return _manager


def _on_exit() -> None:
    if _manager is not None:
        try:
            _manager.shutdown()
        except Exception:
            pass


atexit.register(_on_exit)
