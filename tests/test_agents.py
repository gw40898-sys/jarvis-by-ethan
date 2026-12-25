"""The e-commerce agents: roster, job run, reply parsing, saved history."""
import json
import sys
import time
from pathlib import Path

import pytest

import agents as mod


FAKE = r'''
import json, sys, os
args = sys.argv[1:]
# Record what the agent was launched with so the test can check the flags.
marker = os.environ.get("AGENT_MARKER_FILE")
if marker:
    with open(marker, "a") as fh:
        fh.write(json.dumps(args) + "\n")
prompt = args[-1]
if "FAIL" in prompt:
    print(json.dumps({"type": "result", "subtype": "error",
                      "is_error": True, "result": "the limit was hit"}))
    sys.exit(1)
print(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                  "result": "Scout says: candles and pet toys."}))
'''


@pytest.fixture
def fake_agent(tmp_path, monkeypatch):
    script = tmp_path / "fake_claude.py"
    script.write_text(FAKE)
    marker = tmp_path / "calls.jsonl"
    monkeypatch.setenv("AGENT_MARKER_FILE", str(marker))
    monkeypatch.setenv("JARVIS_SKIP_PERMISSIONS", "true")
    mgr = mod.AgentManager(claude_path=f"{sys.executable} {script}",
                          data_dir=tmp_path / "data")
    return mgr, marker


def _wait(mgr, job_id, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        job = mgr.get_job(job_id)
        if job and job["status"] in ("done", "error"):
            return job
        time.sleep(0.05)
    raise AssertionError("job did not finish")


def test_seven_ecommerce_agents_ship_by_default(tmp_path):
    mgr = mod.AgentManager(data_dir=tmp_path / "data")
    names = [a["name"] for a in mgr.list_agents()]
    assert names == ["Scout", "Lister", "Pitch", "Desk", "Ledger", "Supply",
                     "Outreach"]
    assert (tmp_path / "data" / "agents" / "agents.json").exists()


def test_an_older_roster_gains_the_new_outreach_agent(tmp_path):
    home = tmp_path / "data" / "agents"
    home.mkdir(parents=True)
    old = [dict(a) for a in mod.DEFAULT_AGENTS if a["id"] != "outreach"]
    (home / "agents.json").write_text(json.dumps(old))
    mgr = mod.AgentManager(data_dir=tmp_path / "data")
    assert mgr.resolve("Outreach")["id"] == "outreach"
    assert [a["name"] for a in mgr.list_agents()] == [
        "Scout", "Lister", "Pitch", "Desk", "Ledger", "Supply", "Outreach"]


def test_resolve_by_name_id_and_prefix(fake_agent):
    mgr, _ = fake_agent
    assert mgr.resolve("Scout")["id"] == "scout"
    assert mgr.resolve("scout")["id"] == "scout"
    assert mgr.resolve("Sco")["id"] == "scout"
    assert mgr.resolve("nobody") is None


def test_a_job_runs_and_keeps_its_answer(fake_agent):
    mgr, marker = fake_agent
    job = mgr.start("scout", "Find three trending gift ideas")
    done = _wait(mgr, job["id"])
    assert done["status"] == "done"
    assert "candles and pet toys" in done["reply"]
    assert done["duration_sec"] >= 0

    calls = [json.loads(line) for line in marker.read_text().splitlines()]
    assert len(calls) == 1
    argv = calls[0]
    assert "--output-format" in argv and argv[argv.index("--output-format") + 1] == "json"
    assert "--append-system-prompt" in argv
    assert "--dangerously-skip-permissions" in argv
    assert "--session-id" in argv
    assert argv[-1] == "Find three trending gift ideas"


def test_second_task_resumes_the_agents_own_session(fake_agent):
    mgr, marker = fake_agent
    first = _wait(mgr, mgr.start("lister", "Write a title")["id"])
    assert first["status"] == "done"
    job = mgr.start("lister", "Now do another one")
    _wait(mgr, job["id"])
    calls = [json.loads(line) for line in marker.read_text().splitlines()]
    assert "--session-id" in calls[0] and "--resume" not in calls[0]
    assert "--resume" in calls[1]
    # Different agents get different sessions.
    other = mgr.start("desk", "Write a reply")
    _wait(mgr, other["id"])
    calls = [json.loads(line) for line in marker.read_text().splitlines()]
    sid = calls[0][calls[0].index("--session-id") + 1]
    other_sid = calls[2][calls[2].index("--session-id") + 1]
    assert sid != other_sid


def test_agents_disable_web_search_in_their_opencode_config(fake_agent):
    mgr, _ = fake_agent
    job = mgr.start("scout", "Find three trending gift ideas")
    _wait(mgr, job["id"])
    cfg = json.loads((mgr._home() / "opencode.json").read_text())
    assert cfg["websearch"] is False
    rules = {r["action"]: r["effect"] for r in cfg["permissions"]}
    assert rules["websearch"] == "deny"
    assert rules["question"] == "deny"


def test_a_changed_instruction_starts_a_fresh_session(fake_agent):
    mgr, _ = fake_agent
    agent = mgr.get_agent("scout")
    first = mgr._session_args(agent)
    mgr._mark_session_used(agent)
    again = mgr._session_args(agent)
    assert first[0] == "--session-id"
    assert again[0] == "--resume" and again[1] == first[1]

    edited = dict(agent, prompt=agent["prompt"] + " New rule.")
    fresh = mgr._session_args(edited)
    assert fresh[0] == "--session-id" and fresh[1] != first[1]


def test_an_error_result_is_recorded_as_an_error(fake_agent):
    mgr, _ = fake_agent
    job = mgr.start("pitch", "FAIL please")
    done = _wait(mgr, job["id"])
    assert done["status"] == "error"
    assert "limit was hit" in done["error"]


def test_snapshot_marks_working_agent_and_survives_reload(fake_agent):
    mgr, _ = fake_agent
    job = mgr.start("ledger", "Price this at 20 dollars")
    _wait(mgr, job["id"])
    snap = mgr.snapshot()
    by_name = {a["name"]: a for a in snap["agents"]}
    assert by_name["Ledger"]["status"] == "idle"
    assert "candles and pet toys" in by_name["Ledger"]["last_job"]["reply"]
    assert by_name["Scout"]["last_job"] is None

    again = mod.AgentManager(claude_path=mgr._claude, data_dir=mgr._data_dir)
    assert again.snapshot()["jobs"][0]["reply"] == snap["jobs"][0]["reply"]


def test_agents_api_lists_and_starts_a_job(fake_agent, monkeypatch):
    from fastapi.testclient import TestClient
    import server
    mgr, _ = fake_agent
    monkeypatch.setattr(server, "agent_manager", mgr)
    with TestClient(server.app,
                    headers={"Origin": "http://localhost:5173"}) as client:
        listing = client.get("/api/agents").json()
        assert [a["name"] for a in listing["agents"]] == [
            "Scout", "Lister", "Pitch", "Desk", "Ledger", "Supply",
            "Outreach"]
        assert all(a["last_job"] is None for a in listing["agents"])

        r = client.post("/api/agents/scout/ask",
                        json={"message": "Find three trending gift ideas"})
        assert r.status_code == 200
        job_id = r.json()["job"]["id"]
        done = _wait(mgr, job_id)
        assert done["status"] == "done"

        assert client.post("/api/agents/nobody/ask",
                           json={"message": "hi"}).status_code == 404
        assert client.post("/api/agents/scout/ask",
                           json={"message": "   "}).status_code == 400

        after = client.get("/api/agents").json()
        by_id = {a["id"]: a for a in after["agents"]}
        assert "candles and pet toys" in by_id["scout"]["last_job"]["reply"]
        assert after["jobs"][0]["id"] == job_id


def test_ask_agent_tool_refuses_an_unknown_name(monkeypatch):
    import asyncio
    import server
    mgr = mod.AgentManager(data_dir=Path("/tmp") / "jarvis-agents-unused")
    monkeypatch.setattr(server, "agent_manager", mgr)
    out = asyncio.run(server.tool_ask_agent({
        "name": "nobody", "message": "do a thing"}))
    assert "don't have an agent" in out.lower()
    assert "Scout" in out
    agents = asyncio.run(server.tool_list_agents({}))
    assert "Scout" in agents and "Lister" in agents


def test_ask_agent_tool_is_registered_and_gated():
    import brain
    import jarvis_mcp
    import server
    for name in ("list_agents", "ask_agent"):
        assert name in server.TOOL_HANDLERS
        assert f"mcp__jarvis__{name}" in brain.ALLOWED_TOOLS
        assert name in {t["name"] for t in jarvis_mcp.TOOL_SPECS}
    assert "ask_agent" in server.ACTING_TOOLS
    assert "ask_agent" in server.TAINTING_TOOLS
    assert "list_agents" in server.TAINT_EXEMPT_TOOLS
    assert server.AGENT_TOOL_WAIT_SEC < jarvis_mcp.TIMEOUT_SEC
