"""opencode_bridge.py: OpenCode behind Claude Code's CLI contract.

The sample events are the real JSON lines that OpenCode 2.6.6 printed for
`opencode run --format json --auto` on 2026-12-21.
"""
import importlib
import json
import os
import stat
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import opencode_bridge as bridge

BRIDGE = Path(__file__).parent.parent / "opencode_bridge.py"

TOOL_SAMPLE = [
    '{"type":"step_start","timestamp":1797872581160,"sessionID":"ses_d66718853ffeHV0KkZXuYD3CLg","part":{"id":"prt_2998e7a280012QPcO59JL0bzQc","sessionID":"ses_d66718853ffeHV0KkZXuYD3CLg","messageID":"msg_2998e77cf001fi5qk6QPY0oqQ2","type":"step-start"}}',
    '{"type":"tool_use","timestamp":1797872581189,"sessionID":"ses_d66718853ffeHV0KkZXuYD3CLg","part":{"partID":"prt_2998e7a2d001STeggiHrvj8AKs","sessionID":"ses_d66718853ffeHV0KkZXuYD3CLg","messageID":"msg_2998e77cf001fi5qk6QPY0oqQ2","type":"tool","id":"call-012d9cba-d3d2-4e1a-9101-8ff4b51d14bd","tool":"shell","state":{"status":"completed","input":{"command":"echo hello"},"output":"hello\\n","title":"shell","metadata":{"metadata":{"status":"completed","truncated":false,"exit":0},"content":[{"type":"text","text":"hello\\n"}],"providerCall":{"executed":false},"providerResult":{"executed":false},"rawInput":"{\\"command\\": \\"echo hello\\"}"},"time":{"start":1797872581165,"end":1797872581189}}}}',
    '{"type":"step_finish","timestamp":1797872581190,"sessionID":"ses_d66718853ffeHV0KkZXuYD3CLg","part":{"id":"prt_2998e7a460011YxKUfC1W4vVUq","sessionID":"ses_d66718853ffeHV0KkZXuYD3CLg","messageID":"msg_2998e77cf001fi5qk6QPY0oqQ2","type":"step-finish","reason":"tool-calls","cost":0,"tokens":{"input":3514,"output":39,"reasoning":0,"cache":{"read":2688,"write":0}}}}',
    '{"type":"step_start","timestamp":1797872581783,"sessionID":"ses_d66718853ffeHV0KkZXuYD3CLg","part":{"id":"prt_2998e7c97001TFhzvBPjhDHPbl","sessionID":"ses_d66718853ffeHV0KkZXuYD3CLg","messageID":"msg_2998e7a4d0019dE3dyYPTEjMR8","type":"step-start"}}',
    '{"type":"text","timestamp":1797872581791,"sessionID":"ses_d66718853ffeHV0KkZXuYD3CLg","part":{"id":"prt_2998e7c9c001klyhlcG6Yn65qR","sessionID":"ses_d66718853ffeHV0KkZXuYD3CLg","messageID":"msg_2998e7a4d0019dE3dyYPTEjMR8","type":"text","text":"done","time":{"start":1797872581788,"end":1797872581791}}}',
    '{"type":"step_finish","timestamp":1797872581794,"sessionID":"ses_d66718853ffeHV0KkZXuYD3CLg","part":{"id":"prt_2998e7ca1001maohD941ZvQzBs","sessionID":"ses_d66718853ffeHV0KkZXuYD3CLg","messageID":"msg_2998e7a4d0019dE3dyYPTEjMR8","type":"step-finish","reason":"stop","cost":0,"tokens":{"input":110,"output":3,"reasoning":0,"cache":{"read":6144,"write":0}}}}',
]

ERROR_SAMPLE = ('{"type":"error","timestamp":1797872581919,"sessionID":"ses_d667182fcffed2zv71Cy7dnilf",'
                '"error":{"type":"provider.no-route","message":"Model unavailable: nope/nope"}}')


def _translate(lines):
    tr = bridge.Translator(model_label="ollama/qwen3:8b",
                           tools=["mcp__jarvis__see"], servers=["jarvis"])
    out = []
    for line in lines:
        out.extend(tr.handle(json.loads(line)))
    return tr, out


def test_recorded_tool_sample_translates_to_stream_json():
    tr, events = _translate(TOOL_SAMPLE)
    init = events[0]
    assert init["type"] == "system" and init["subtype"] == "init"
    assert init["session_id"] == "ses_d66718853ffeHV0KkZXuYD3CLg"
    assert init["model"] == "ollama/qwen3:8b"
    assert init["mcp_servers"] == [{"name": "jarvis", "status": "connected"}]

    tools = [b for e in events if e["type"] == "assistant"
             for b in e["message"]["content"] if b["type"] == "tool_use"]
    assert len(tools) == 1
    assert tools[0]["name"] == "Bash"
    assert tools[0]["input"] == {"command": "echo hello"}

    deltas = [e["event"]["delta"]["text"] for e in events if e["type"] == "stream_event"]
    assert "".join(deltas) == "done"
    assistant_text = "".join(b["text"] for e in events if e["type"] == "assistant"
                             for b in e["message"]["content"] if b["type"] == "text")
    assert assistant_text == "done"

    result = tr.result_event(0)
    assert result["is_error"] is False
    assert result["result"] == "done"
    assert result["session_id"] == "ses_d66718853ffeHV0KkZXuYD3CLg"
    assert result["num_turns"] == 2
    assert result["usage"]["input_tokens"] == 110
    assert result["usage"]["cache_read_input_tokens"] == 6144
    assert result["usage"]["output_tokens"] == 42


def test_recorded_error_event_becomes_error_result():
    tr, events = _translate([ERROR_SAMPLE])
    assert events[0]["type"] == "system" and events[0]["subtype"] == "init"
    result = tr.result_event(1)
    assert result["is_error"] is True
    assert result["subtype"] == "error"
    assert result["result"] == "Model unavailable: nope/nope"


def test_auth_error_gets_fatal_wording_for_brain():
    line = json.dumps({"type": "error", "sessionID": "ses_x",
                       "error": {"type": "provider.auth", "message": "invalid api key"}})
    tr, _ = _translate([line])
    result = tr.result_event(1)
    assert result["result"].startswith("Failed to authenticate:")


def test_mcp_config_translation_writes_private_opencode_json(tmp_path):
    claude = tmp_path / "mcp.json"
    claude.write_text(json.dumps({"mcpServers": {
        "jarvis": {"command": sys.executable, "args": ["jarvis_mcp.py"],
                   "env": {"JARVIS_TOOL_URL": "http://127.0.0.1:8340/internal/tool"}},
        "notion": {"type": "http", "url": "https://mcp.notion.example/mcp",
                   "headers": {"Authorization": "Bearer secret"}},
    }}))
    servers = bridge.write_opencode_config(tmp_path, claude)
    assert servers == ["jarvis", "notion"]
    path = tmp_path / "opencode.json"
    written = json.loads(path.read_text())
    jarvis = written["mcp"]["servers"]["jarvis"]
    assert jarvis["type"] == "local"
    assert jarvis["command"] == [sys.executable, "jarvis_mcp.py"]
    assert jarvis["environment"] == {"JARVIS_TOOL_URL": "http://127.0.0.1:8340/internal/tool"}
    assert jarvis["codemode"] is False
    notion = written["mcp"]["servers"]["notion"]
    assert notion["type"] == "remote"
    assert notion["url"] == "https://mcp.notion.example/mcp"
    assert notion["headers"] == {"Authorization": "Bearer secret"}
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_tool_names_map_to_the_names_the_taint_gate_reads():
    assert bridge.claude_tool_name("jarvis_see", ["jarvis"]) == "mcp__jarvis__see"
    assert bridge.claude_tool_name("notion_search", ["notion", "jarvis"]) == "mcp__notion__search"
    assert bridge.claude_tool_name("webfetch", []) == "WebFetch"
    assert bridge.claude_tool_name("websearch", []) == "WebSearch"
    assert bridge.claude_tool_name("read", []) == "Read"
    assert bridge.claude_tool_name("mcp__x__y", ["x"]) == "mcp__x__y"


def test_model_resolution(monkeypatch):
    monkeypatch.delenv("JARVIS_OPENCODE_MODEL", raising=False)
    assert bridge.resolve_model("ollama/qwen3:8b") == "ollama/qwen3:8b"
    assert bridge.resolve_model("sonnet") == ""
    monkeypatch.setenv("JARVIS_OPENCODE_MODEL", "ollama/qwen3:8b")
    assert bridge.resolve_model("sonnet") == "ollama/qwen3:8b"


def test_parse_args_reads_brain_flags():
    opts = bridge.parse_args([
        "-p", "--input-format", "stream-json", "--output-format", "stream-json",
        "--verbose", "--include-partial-messages", "--model", "sonnet",
        "--effort", "low", "--name", "jarvis", "--tools", "mcp__jarvis__see,Read",
        "--settings", '{"crossSessionInbound": "accept"}',
        "--dangerously-skip-permissions", "--append-system-prompt", "You are JARVIS.",
        "--mcp-config", "/tmp/m.json", "--strict-mcp-config",
    ])
    assert opts["input_format"] == "stream-json"
    assert opts["model"] == "sonnet"
    assert opts["tools"] == ["mcp__jarvis__see", "Read"]
    assert opts["auto"] is True
    assert opts["system_prompt"] == "You are JARVIS."
    assert opts["mcp_config"] == "/tmp/m.json"


def test_parse_args_reads_run_flags():
    opts = bridge.parse_args(["-p", "--output-format", "stream-json", "--verbose",
                              "--session-id", "run-1", "--resume", "run-0",
                              "--fork-session", "--model", "haiku",
                              "--dangerously-skip-permissions"])
    assert opts["session_id"] == "run-1"
    assert opts["resume"] == "run-0"
    assert opts["fork"] is True
    assert opts["auto"] is True
    assert opts["positional"] == []


FAKE_OPENCODE = r'''
import json, os, sys
args = sys.argv[1:]
log = os.environ.get("FAKE_OPENCODE_LOG")
if log:
    with open(log, "a") as fh:
        fh.write(json.dumps(args) + "\n")
sid = "ses_fake_0001"
if "--session" in args:
    sid = args[args.index("--session") + 1]
msg = args[args.index("--") + 1] if "--" in args else ""

def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

if "FAIL" in msg:
    emit({"type": "error", "sessionID": sid,
          "error": {"type": "provider.no-route", "message": "Model unavailable: nope/nope"}})
    sys.exit(1)
model = args[args.index("--model") + 1] if "--model" in args else ""
if "LIMIT" in msg and not model.startswith("ollama/"):
    # What OpenCode 2.6.6 really does: a retry event, then a long wait.
    emit({"type": "retry", "sessionID": sid, "attempt": 1, "retryAfterMs": 390000,
          "error": {"type": "provider.rate-limit",
                    "message": "3 keys are paused by provider free limits, and the first comes back in about 6 minutes."}})
    import time as _t
    _t.sleep(60)
    sys.exit(1)
if "OLLAMA_DOWN" in msg:
    emit({"type": "retry", "sessionID": sid, "timestamp": 1000, "attempt": 1,
          "nextRetryAt": 13000,
          "error": {"type": "provider.transport",
                    "message": "ECONNREFUSED: Unable to connect. Is the computer able to access the url?"}})
    sys.exit(1)
if "TRANSPORT" in msg and not model.startswith("ollama/"):
    # Measured 2026-12-21: transport retry event with nextRetryAt, then wait.
    emit({"type": "retry", "sessionID": sid, "timestamp": 1000, "attempt": 1,
          "nextRetryAt": 13000,
          "error": {"type": "provider.transport",
                    "message": "ECONNREFUSED: Unable to connect. Is the computer able to access the url?"}})
    import time as _t
    _t.sleep(60)
    sys.exit(1)
emit({"type": "step_start", "sessionID": sid, "part": {"type": "step-start"}})
if "TOOL" in msg:
    emit({"type": "tool_use", "sessionID": sid, "part": {
        "id": "call-1", "tool": "shell",
        "state": {"status": "completed", "input": {"command": "echo hello"}, "output": "hello\n"}}})
    emit({"type": "step_finish", "sessionID": sid, "part": {
        "type": "step-finish", "reason": "tool-calls", "cost": 0,
        "tokens": {"input": 100, "output": 10, "cache": {"read": 50, "write": 0}}}})
    emit({"type": "step_start", "sessionID": sid, "part": {"type": "step-start"}})
reply = "Echo: " + msg.splitlines()[-1][:40]
emit({"type": "text", "sessionID": sid, "part": {"id": "txt-1", "type": "text", "text": reply}})
emit({"type": "step_finish", "sessionID": sid, "part": {
    "type": "step-finish", "reason": "stop", "cost": 0,
    "tokens": {"input": 200, "output": 5, "cache": {"read": 60, "write": 0}}}})
'''


def _fake_opencode(tmp_path: Path, monkeypatch) -> str:
    script = tmp_path / "fake_opencode.py"
    script.write_text(FAKE_OPENCODE)
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("JARVIS_OPENCODE_BIN", f"{sys.executable} {script}")
    monkeypatch.delenv("JARVIS_OPENCODE_MODEL", raising=False)
    return str(script)


@pytest.mark.asyncio
async def test_brain_runs_on_the_bridge(tmp_path, monkeypatch):
    import brain
    _fake_opencode(tmp_path, monkeypatch)
    home = tmp_path / "jarvis"
    home.mkdir(parents=True, exist_ok=True)
    mcp = tmp_path / "mcp.json"
    mcp.write_text(json.dumps({"mcpServers": {
        "jarvis": {"command": sys.executable, "args": ["-c", "pass"], "env": {"X": "1"}}}}))
    cfg = brain.BrainConfig(home=home, claude_path=f"{sys.executable} {BRIDGE}",
                            model="sonnet", turn_timeout=10.0, warmup_timeout=15.0,
                            mcp_config=mcp)
    b = brain.Brain(cfg)
    try:
        assert await b.start() is True
        assert b.ready
        assert b.connected_servers == ["jarvis"]
        assert json.loads((home / "opencode.json").read_text())["mcp"]["servers"]["jarvis"]["type"] == "local"

        result = await b.turn("hello there")
        assert result.stop_reason == "result"
        assert result.text == "Echo: hello there"
        assert result.output_tokens == 5

        result = await b.turn("TOOL now")
        assert result.stop_reason == "result"
        assert "Bash" in result.tools
        assert result.text == "Echo: TOOL now"

        failed = await b.turn("FAIL please")
        assert failed.stop_reason == "error"
        assert "Model unavailable" in (failed.error or "")
    finally:
        await b.stop()


@pytest.fixture
def run_env(monkeypatch, tmp_path):
    monkeypatch.setenv("JARVIS_DATA_DIR", str(tmp_path))
    import data_paths
    importlib.reload(data_paths)
    import run_store
    importlib.reload(run_store)
    run_store.init_db()
    import run_executor
    importlib.reload(run_executor)
    return run_store, run_executor, tmp_path


@pytest.mark.asyncio
async def test_run_executor_runs_through_the_bridge_and_forks_on_resume(run_env, monkeypatch):
    store, mod, tmp = run_env
    _fake_opencode(tmp, monkeypatch)
    log = tmp / "opencode_args.log"
    monkeypatch.setenv("FAKE_OPENCODE_LOG", str(log))
    ex = mod.RunExecutor(store, claude_path=f"{sys.executable} {BRIDGE}")

    first = await ex.spawn("do a thing", "proj", str(tmp), "api")
    row = await ex.wait_for(first, timeout=20)
    assert row["status"] == store.RunStatus.SUCCEEDED
    assert row["result_text"].startswith("Echo:")
    assert row["model"]  # system/init reported one

    second = await ex.spawn("TOOL again", "proj", str(tmp), "api", resume_from=first)
    row2 = await ex.wait_for(second, timeout=20)
    assert row2["status"] == store.RunStatus.SUCCEEDED
    assert row2["result_text"].startswith("Echo:")

    calls = [json.loads(l) for l in log.read_text().splitlines()]
    assert calls[0][:3] == ["run", "--format", "json"]
    assert "--auto" in calls[0] and "--fork" not in calls[0]
    assert "--session" not in calls[0]  # a fresh run starts a fresh session
    assert "--fork" in calls[1]
    idx = calls[1].index("--session")
    assert calls[1][idx + 1] == "ses_fake_0001"


@pytest.mark.asyncio
async def test_run_executor_reports_opencode_error_as_failed_run(run_env, monkeypatch):
    store, mod, tmp = run_env
    _fake_opencode(tmp, monkeypatch)
    ex = mod.RunExecutor(store, claude_path=f"{sys.executable} {BRIDGE}")
    run_id = await ex.spawn("FAIL this", "proj", str(tmp), "api")
    row = await ex.wait_for(run_id, timeout=20)
    assert row["status"] == store.RunStatus.FAILED
    assert "Model unavailable" in row["error"]


def test_retry_event_on_a_paused_free_limit_aborts_for_the_fallback():
    line = json.dumps({
        "type": "retry", "sessionID": "ses_x", "attempt": 1, "retryAfterMs": 390000,
        "error": {"type": "provider.rate-limit",
                  "message": "3 keys are paused by provider free limits, and the first comes back in about 6 minutes."}})
    tr, _ = _translate([line])
    assert tr.saw_error and tr.abort
    assert "paused by provider free limits" in tr.error_text
    assert bridge.is_quota_error(tr.error_text)
    assert bridge.is_quota_error("rate-limited by provider.rate-limit")
    # A short transient retry is left to OpenCode to handle itself.
    short = json.dumps({"type": "retry", "sessionID": "ses_x", "attempt": 1,
                        "retryAfterMs": 1000,
                        "error": {"type": "server-error", "message": "try again"}})
    tr2, _ = _translate([short])
    assert not tr2.saw_error and not tr2.abort


def test_a_transport_retry_aborts_for_the_fallback():
    line = '{"type":"retry","sessionID":"ses_x","timestamp":1000,"attempt":1,' \
           '"nextRetryAt":13000,"error":{"type":"provider.transport",' \
           '"message":"ECONNREFUSED: Unable to connect. Is the computer able to access the url?"}}'
    tr, _ = _translate([line])
    assert tr.saw_error and tr.abort
    assert bridge.is_transport_error(tr.error_text)
    assert not bridge.is_quota_error(tr.error_text)
    assert bridge.should_fallback(tr.error_text)
    assert bridge.should_fallback("Free usage limit reached")
    assert not bridge.should_fallback("Model unavailable: nope/nope")


def test_ollama_down_error_names_the_cause_and_remedy():
    tr = bridge.Translator(model_label="ollama/qwen3:8b", tools=[], servers=[])
    tr.saw_error = True
    tr.error_text = "ECONNREFUSED: Unable to connect. Is the computer able to access the url?"
    assert bridge.note_ollama_unreachable(tr, "ollama/qwen3:8b") is True
    assert "Ollama is not running" in tr.error_text
    assert "ollama serve" in tr.error_text
    # A cloud model's transport error is left exactly as it was.
    tr2 = bridge.Translator(model_label="x", tools=[], servers=[])
    tr2.saw_error = True
    tr2.error_text = "ECONNREFUSED"
    assert bridge.note_ollama_unreachable(tr2, "opencode/free") is False
    assert tr2.error_text == "ECONNREFUSED"


def test_fatal_failure_classifies_ollama_down():
    import brain
    assert brain._classify_fatal_failure(
        "opencode: Ollama is not running at http://127.0.0.1:11434 (refused)") == "ollama"
    assert brain._classify_fatal_failure("timeout; stderr: provider error") is None


def test_fallback_that_finds_ollama_down_says_so(tmp_path, monkeypatch):
    import subprocess
    _fake_opencode(tmp_path, monkeypatch)
    monkeypatch.setenv("JARVIS_OPENCODE_FALLBACK_MODEL", "ollama/qwen3:8b")
    msg = json.dumps({"type": "user", "message": {"role": "user",
                                                 "content": "OLLAMA_DOWN please"}})
    proc = subprocess.run(
        [sys.executable, str(BRIDGE), "-p", "--input-format", "stream-json",
         "--output-format", "stream-json"],
        input=msg + "\n", capture_output=True, text=True, timeout=30)
    assert "Ollama is not running" in proc.stderr
    assert "ollama serve" in proc.stderr
    results = [json.loads(l) for l in proc.stdout.splitlines() if l.strip()]
    result = [r for r in results if r.get("type") == "result"][-1]
    assert result["is_error"] is True
    assert "Ollama is not running" in result["result"]


def test_quota_detection_and_fallback_model(monkeypatch):
    assert bridge.is_quota_error("Free usage limit reached")
    assert bridge.is_quota_error("You've used today's free messages")
    assert bridge.is_quota_error("HTTP 429 Too Many Requests")
    assert not bridge.is_quota_error("Model unavailable: nope/nope")
    monkeypatch.delenv("JARVIS_OPENCODE_FALLBACK_MODEL", raising=False)
    assert bridge.fallback_model("opencode/minimax-m3.1-flash-free") == ""
    monkeypatch.setenv("JARVIS_OPENCODE_FALLBACK_MODEL", "ollama/qwen3:8b")
    assert bridge.fallback_model("opencode/minimax-m3.1-flash-free") == "ollama/qwen3:8b"
    assert bridge.fallback_model("ollama/qwen3:8b") == ""


@pytest.mark.asyncio
async def test_brain_falls_back_to_local_model_on_the_free_limit(tmp_path, monkeypatch):
    import brain
    _fake_opencode(tmp_path, monkeypatch)
    monkeypatch.setenv("JARVIS_OPENCODE_FALLBACK_MODEL", "ollama/qwen3:8b")
    home = tmp_path / "jarvis"
    home.mkdir(parents=True, exist_ok=True)
    cfg = brain.BrainConfig(home=home, claude_path=f"{sys.executable} {BRIDGE}",
                            model="sonnet", turn_timeout=10.0, warmup_timeout=15.0)
    b = brain.Brain(cfg)
    try:
        assert await b.start() is True
        result = await b.turn("LIMIT please")
        assert result.stop_reason == "result"
        assert "Echo: LIMIT please" in result.text
    finally:
        await b.stop()


@pytest.mark.asyncio
async def test_brain_falls_back_to_local_model_on_a_transport_error(tmp_path, monkeypatch):
    import brain
    _fake_opencode(tmp_path, monkeypatch)
    monkeypatch.setenv("JARVIS_OPENCODE_FALLBACK_MODEL", "ollama/qwen3:8b")
    home = tmp_path / "jarvis"
    home.mkdir(parents=True, exist_ok=True)
    cfg = brain.BrainConfig(home=home, claude_path=f"{sys.executable} {BRIDGE}",
                            model="sonnet", turn_timeout=10.0, warmup_timeout=15.0)
    b = brain.Brain(cfg)
    try:
        assert await b.start() is True
        result = await b.turn("TRANSPORT please")
        assert result.stop_reason == "result"
        assert "Echo: TRANSPORT please" in result.text
    finally:
        await b.stop()


def test_run_executor_honours_jarvis_claude_path(run_env, monkeypatch):
    store, mod, _tmp = run_env
    monkeypatch.setenv("JARVIS_CLAUDE_PATH", "python3 /x/opencode_bridge.py")
    ex = mod.RunExecutor(store)
    assert ex._claude_path == "python3 /x/opencode_bridge.py"
