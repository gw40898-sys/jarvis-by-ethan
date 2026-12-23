"""StarNet station manager (starnet.py) and its API endpoints.

No real Node process and no real git clone: process spawning, the health
probe and the clone are faked at the module seam, so every state transition
is checked without touching the network or the host.
"""

import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import data_paths  # noqa: E402
import starnet  # noqa: E402


class FakeProc:
    def __init__(self, pid=4242, exit_code=None):
        self.pid = pid
        self.exit_code = exit_code
        self.returncode = None
        self.waited = False

    def poll(self):
        return self.returncode if self.returncode is not None else self.exit_code

    def wait(self, timeout=None):
        self.returncode = -15
        return self.returncode


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("JARVIS_STARNET_DIR", raising=False)
    monkeypatch.delenv("JARVIS_STARNET_URL", raising=False)
    monkeypatch.setattr(starnet, "START_TIMEOUT", 0.4)
    mgr = starnet.StarNetManager()
    probe = {"up": False}
    monkeypatch.setattr(mgr, "_probe", lambda timeout=1.5: probe["up"])
    return tmp_path, mgr, probe


def fake_source(tmp_path):
    sidecar = data_paths.starnet_dir() / "sidecar"
    sidecar.mkdir(parents=True, exist_ok=True)
    (sidecar / "index.js").write_text("// fake station\n", encoding="utf-8")


def fake_deps(tmp_path):
    undici = data_paths.starnet_dir() / "node_modules" / "undici"
    undici.mkdir(parents=True, exist_ok=True)
    (undici / "package.json").write_text('{"name": "undici"}\n', encoding="utf-8")


def fake_install(tmp_path):
    fake_source(tmp_path)
    fake_deps(tmp_path)


def wait_until(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


# ── Paths ───────────────────────────────────────────────────────────────────


def test_default_paths_live_under_the_data_dir(env):
    tmp_path, _mgr, _probe = env
    assert data_paths.starnet_dir() == tmp_path / "starnet"
    assert data_paths.starnet_log_path() == tmp_path / "starnet.log"
    assert data_paths.starnet_install_log_path() == tmp_path / "starnet-install.log"


def test_starnet_dir_can_be_overridden(env, monkeypatch, tmp_path):
    custom = tmp_path / "elsewhere" / "station"
    monkeypatch.setenv("JARVIS_STARNET_DIR", str(custom))
    assert data_paths.starnet_dir() == custom


def test_status_before_anything_is_installed(env):
    _tmp, mgr, _probe = env
    s = mgr.status()
    assert s["installed"] is False
    assert s["running"] is False
    assert s["managed"] is False
    assert s["installing"] is False
    assert s["repo"] == "https://github.com/androoAGI/starnet.git"
    assert s["url"] == "http://127.0.0.1:8787"
    assert s["error"] == ""


def test_url_override_from_environment(env, monkeypatch):
    monkeypatch.setenv("JARVIS_STARNET_URL", "http://127.0.0.1:9999/")
    _tmp, mgr, _probe = env
    assert mgr.status()["url"] == "http://127.0.0.1:9999"


# ── Start ───────────────────────────────────────────────────────────────────


def test_start_refuses_when_not_installed(env):
    _tmp, mgr, _probe = env
    with pytest.raises(starnet.StarNetNotInstalled):
        mgr.start()


def test_start_refuses_without_node(env, monkeypatch):
    _tmp, mgr, _probe = env
    fake_install(_tmp)
    monkeypatch.setattr(starnet.shutil, "which", lambda name: None)
    with pytest.raises(starnet.StarNetError) as err:
        mgr.start()
    assert "Node.js" in str(err.value)


def test_start_spawns_node_sidecar_and_reports_managed(env, monkeypatch):
    tmp_path, mgr, probe = env
    fake_install(tmp_path)
    calls = []
    proc = FakeProc()

    def fake_popen(args, **kwargs):
        calls.append((args, kwargs))
        probe["up"] = True
        return proc

    monkeypatch.setattr(starnet.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(starnet.subprocess, "Popen", fake_popen)

    s = mgr.start()
    assert s["running"] is True
    assert s["managed"] is True
    args, kwargs = calls[0]
    assert args[0] == "/usr/bin/node"
    assert args[1] == str(tmp_path / "starnet" / "sidecar" / "index.js")
    assert kwargs["cwd"] == str(tmp_path / "starnet")
    assert kwargs["env"]["PORT"] == "8787"
    assert kwargs["env"]["STARNET_PORT"] == "8787"
    assert kwargs["stdin"] is starnet.subprocess.DEVNULL
    assert data_paths.starnet_log_path().exists()
    mgr.shutdown()


def test_start_already_running_is_a_noop(env, monkeypatch):
    _tmp, mgr, probe = env
    probe["up"] = True
    called = []
    monkeypatch.setattr(starnet.subprocess, "Popen", lambda *a, **k: called.append(1))
    s = mgr.start()
    assert s["running"] is True
    assert s["managed"] is False
    assert called == []


def test_start_timeout_terminates_the_child_and_reports_log_tail(env, monkeypatch):
    tmp_path, mgr, probe = env
    fake_install(tmp_path)
    log_path = data_paths.starnet_log_path()
    log_path.write_text("booting\nstill booting\n", encoding="utf-8")
    killed = []
    proc = FakeProc()

    def fake_popen(args, **kwargs):
        kwargs["stdout"].write(b"final failure line\n")
        kwargs["stdout"].flush()
        return proc

    monkeypatch.setattr(starnet.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(starnet.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(os, "killpg", lambda pid, sig: (killed.append((pid, sig)), proc.wait()))
    with pytest.raises(starnet.StarNetError) as err:
        mgr.start()
    assert "did not start" in str(err.value)
    assert "final failure line" in str(err.value)
    assert killed and killed[0][0] == proc.pid
    assert mgr.status()["managed"] is False
    assert "final failure line" in mgr.status()["error"]


def test_start_early_exit_reports_exit_code(env, monkeypatch):
    tmp_path, mgr, _probe = env
    fake_install(tmp_path)
    proc = FakeProc(exit_code=1)
    monkeypatch.setattr(starnet.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(starnet.subprocess, "Popen", lambda *a, **k: proc)
    with pytest.raises(starnet.StarNetError) as err:
        mgr.start()
    assert "exit 1" in str(err.value)
    assert mgr._proc is None


# ── Stop ────────────────────────────────────────────────────────────────────


def test_stop_refuses_a_station_jarvis_did_not_start(env):
    _tmp, mgr, probe = env
    probe["up"] = True
    with pytest.raises(starnet.StarNetConflict):
        mgr.stop()


def test_stop_is_fine_when_nothing_is_running(env):
    _tmp, mgr, _probe = env
    s = mgr.stop()
    assert s["running"] is False


def test_stop_terminates_the_managed_child(env, monkeypatch):
    tmp_path, mgr, probe = env
    fake_install(tmp_path)
    proc = FakeProc()
    mgr._proc = proc
    probe["up"] = True
    killed = []

    def fake_killpg(pid, sig):
        killed.append((pid, sig))
        probe["up"] = False
        proc.wait()

    monkeypatch.setattr(os, "killpg", fake_killpg)
    s = mgr.stop()
    assert killed == [(proc.pid, starnet.signal.SIGTERM)]
    assert s["running"] is False
    assert s["managed"] is False
    assert mgr._proc is None


# ── Install ─────────────────────────────────────────────────────────────────


def test_install_clones_in_the_background_and_lands_installed(env, monkeypatch):
    tmp_path, mgr, _probe = env
    clone_calls = []

    def fake_clone():
        clone_calls.append(1)
        fake_install(tmp_path)

    monkeypatch.setattr(mgr, "_clone", fake_clone)
    first = mgr.install()
    assert first["installing"] is True or first["installed"] is True
    assert wait_until(lambda: not mgr.status()["installing"])
    assert clone_calls == [1]
    s = mgr.status()
    assert s["installed"] is True
    assert s["error"] == ""


def test_status_needs_node_packages_too(env):
    tmp_path, mgr, _probe = env
    fake_source(tmp_path)
    assert mgr.status()["installed"] is False
    fake_deps(tmp_path)
    assert mgr.status()["installed"] is True


def test_install_repairs_missing_packages_without_cloning(env, monkeypatch):
    tmp_path, mgr, _probe = env
    fake_source(tmp_path)
    cloned = []
    monkeypatch.setattr(mgr, "_clone", lambda: cloned.append(1))
    monkeypatch.setattr(mgr, "_install_deps", lambda: fake_deps(tmp_path))
    s = mgr.install()
    assert wait_until(lambda: not mgr.status()["installing"])
    assert cloned == []
    assert s["installed"] is True or mgr.status()["installed"] is True
    assert mgr.status()["error"] == ""


def test_install_runs_one_fixed_npm_ci_command(env, monkeypatch):
    tmp_path, mgr, _probe = env
    fake_source(tmp_path)
    seen = []

    class Done:
        returncode = 0

    def fake_run(args, **kwargs):
        seen.append((args, kwargs))
        fake_deps(tmp_path)
        return Done()

    monkeypatch.setattr(starnet.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(starnet.subprocess, "run", fake_run)
    mgr._install_deps()
    args, kwargs = seen[0]
    assert args == ["/usr/bin/npm", "ci", "--no-audit", "--no-fund"]
    assert kwargs["cwd"] == str(tmp_path / "starnet")
    assert kwargs["stdin"] is starnet.subprocess.DEVNULL
    assert data_paths.starnet_install_log_path().exists()


def test_install_deps_reports_npm_failure(env, monkeypatch):
    tmp_path, mgr, _probe = env
    fake_source(tmp_path)
    log_path = data_paths.starnet_install_log_path()

    class Failed:
        returncode = 1

    def fake_run(args, **kwargs):
        kwargs["stdout"].write(b"npm ERR! network\n")
        kwargs["stdout"].flush()
        return Failed()

    monkeypatch.setattr(starnet.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(starnet.subprocess, "run", fake_run)
    with pytest.raises(starnet.StarNetError) as err:
        mgr._install_deps()
    assert "could not be installed" in str(err.value)
    assert "npm ERR! network" in str(err.value)
    assert log_path.exists()


def test_install_deps_needs_npm(env, monkeypatch):
    tmp_path, mgr, _probe = env
    fake_source(tmp_path)
    monkeypatch.setattr(starnet.shutil, "which", lambda name: None)
    with pytest.raises(starnet.StarNetError) as err:
        mgr._install_deps()
    assert "npm" in str(err.value)


def test_install_failure_is_reported_not_raised(env, monkeypatch):
    _tmp, mgr, _probe = env

    def fake_clone():
        raise starnet.StarNetError("StarNet could not be downloaded.")

    monkeypatch.setattr(mgr, "_clone", fake_clone)
    mgr.install()
    assert wait_until(lambda: not mgr.status()["installing"])
    s = mgr.status()
    assert s["installed"] is False
    assert s["error"] == "StarNet could not be downloaded."


def test_install_needs_git(env, monkeypatch):
    _tmp, mgr, _probe = env
    monkeypatch.setattr(starnet.shutil, "which", lambda name: None)
    with pytest.raises(starnet.StarNetError) as err:
        mgr.install()
    assert "git" in str(err.value)


def test_install_is_skipped_when_already_installed(env, monkeypatch):
    tmp_path, mgr, _probe = env
    fake_install(tmp_path)
    called = []
    monkeypatch.setattr(mgr, "_clone", lambda: called.append(1))
    s = mgr.install()
    assert s["installed"] is True
    assert called == []


def test_clone_runs_one_fixed_git_command(env, monkeypatch):
    tmp_path, mgr, _probe = env
    seen = []

    class Done:
        returncode = 0

    def fake_run(args, **kwargs):
        seen.append((args, kwargs))
        fake_install(tmp_path)
        return Done()

    monkeypatch.setattr(starnet.subprocess, "run", fake_run)
    mgr._clone()
    args, kwargs = seen[0]
    assert args == [
        "git", "clone", "--depth", "1",
        "https://github.com/androoAGI/starnet.git", str(tmp_path / "starnet"),
    ]
    assert kwargs["stdin"] is starnet.subprocess.DEVNULL
    assert data_paths.starnet_install_log_path().exists()


def test_failed_clone_removes_the_partial_copy(env, monkeypatch):
    tmp_path, mgr, _probe = env
    partial = tmp_path / "starnet"
    partial.mkdir()

    class Failed:
        returncode = 128

    monkeypatch.setattr(starnet.subprocess, "run", lambda *a, **k: Failed())
    with pytest.raises(starnet.StarNetError):
        mgr._clone()
    assert not partial.exists()


# ── API ─────────────────────────────────────────────────────────────────────


@pytest.fixture
def client(env, monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    import server

    _tmp, mgr, probe = env
    monkeypatch.setattr(server.starnet, "_manager", mgr)
    with TestClient(server.app) as c:
        yield c, mgr, probe, tmp_path


def test_api_status(client):
    c, _mgr, _probe, _tmp = client
    r = c.get("/api/starnet/status")
    assert r.status_code == 200
    body = r.json()
    assert body["url"] == "http://127.0.0.1:8787"
    assert body["running"] is False


def test_api_errors_map_to_status_codes(client):
    c, _mgr, _probe, _tmp = client
    headers = {"Origin": "http://localhost:5173"}
    r = c.post("/api/starnet/start", headers=headers)
    assert r.status_code == 409
    assert "not installed" in r.json()["error"]
    r = c.post("/api/starnet/install", headers=headers)
    assert r.status_code in (200, 502)


def test_api_stop_conflict_is_409(client):
    c, _mgr, probe, _tmp = client
    probe["up"] = True
    r = c.post("/api/starnet/stop", headers={"Origin": "http://localhost:5173"})
    assert r.status_code == 409
    assert "not started by JARVIS" in r.json()["error"]


def test_api_mutating_route_refuses_foreign_origin(client):
    c, _mgr, _probe, _tmp = client
    r = c.post("/api/starnet/start", headers={"Origin": "http://evil.example"})
    assert r.status_code == 403
