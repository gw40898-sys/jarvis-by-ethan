#!/usr/bin/env python3
"""Run OpenCode behind Claude Code's command-line contract.

JARVIS spawns `claude -p --output-format stream-json ...` for its brain
(`brain.py`) and for every run (`run_executor.py`), and reads Claude Code's
stream-json events.  This script accepts the same flags, calls
`opencode run --format json`, and translates OpenCode's JSONL events into
the stream-json events JARVIS already reads.  No JARVIS module changes.

Point JARVIS at it with, in `.env`:

    JARVIS_CLAUDE_PATH=python3 /abs/path/to/opencode_bridge.py

OpenCode settings (environment):
    JARVIS_OPENCODE_BIN    opencode executable (default: "opencode")
    JARVIS_OPENCODE_MODEL  model passed as --model, as provider/model, when
                           JARVIS's own model name is not already provider/model
                           (for example ollama/qwen3:8b).  Unset: OpenCode picks
                           its own default model.
    JARVIS_OPENCODE_FALLBACK_MODEL
                           model to retry on when OpenCode refuses with a
                           quota/limit error (for example ollama/qwen3:8b, a
                           local model with no limit).  Unset: no retry.

Measured against OpenCode 2.6.6 (`opencode run --format json`, 2026-12-21):
step_start, text, tool_use, step_finish; error as {"type":"error",...} with
exit 1.  OpenCode ignores OPENCODE_CONFIG_CONTENT in v2, so the Claude-style
`--mcp-config` given to the brain is translated into `opencode.json` in the
current directory (the brain's home; runs never pass --mcp-config).
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import threading
import time
from pathlib import Path

# ── argument parsing ───────────────────────────────────────────────────────
# Every flag JARVIS (or Claude Code itself) may pass.  Unknown flags are
# ignored rather than rejected, so a future Claude flag cannot stop the brain.

VALUE_FLAGS = {
    "--input-format", "--output-format", "--model", "--effort", "--name",
    "--setting-sources", "--tools", "--settings", "--mcp-config",
    "--append-system-prompt", "--session-id", "--resume", "--max-turns",
    "--allowedTools", "--disallowedTools", "--add-dir", "--permission-mode",
    "--fallback-model", "--agents", "--plugin-dir", "--system-prompt",
    "--system-prompt-file", "--append-system-prompt-file", "--output",
}
BOOL_FLAGS = {
    "-p", "--print", "--verbose", "--include-partial-messages",
    "--strict-mcp-config", "--dangerously-skip-permissions", "--fork-session",
}


def parse_args(argv: list[str]) -> dict:
    opts = {
        "model": None, "session_id": None, "resume": None, "fork": False,
        "auto": False, "system_prompt": "", "mcp_config": None,
        "input_format": None, "tools": [], "positional": [],
    }
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg.startswith("--") and "=" in arg:
            name, value = arg.split("=", 1)
            if name in VALUE_FLAGS:
                _assign(opts, name, value)
                i += 1
                continue
        if arg in VALUE_FLAGS:
            value = argv[i + 1] if i + 1 < len(argv) else ""
            _assign(opts, arg, value)
            i += 2
            continue
        if arg in BOOL_FLAGS:
            if arg == "--fork-session":
                opts["fork"] = True
            elif arg == "--dangerously-skip-permissions":
                opts["auto"] = True
            i += 1
            continue
        if arg == "--":
            opts["positional"].extend(argv[i + 1:])
            break
        if arg.startswith("-"):
            i += 1
            continue
        opts["positional"].append(arg)
        i += 1
    return opts


def _assign(opts: dict, flag: str, value: str) -> None:
    if flag == "--model":
        opts["model"] = value
    elif flag == "--session-id":
        opts["session_id"] = value
    elif flag == "--resume":
        opts["resume"] = value
    elif flag == "--mcp-config":
        opts["mcp_config"] = value
    elif flag == "--input-format":
        opts["input_format"] = value
    elif flag == "--append-system-prompt":
        opts["system_prompt"] = value
    elif flag == "--tools":
        opts["tools"] = [t.strip() for t in value.split(",") if t.strip()]


# ── MCP config: Claude's --mcp-config -> OpenCode's opencode.json ──────────

def translate_mcp_servers(claude_servers: dict) -> dict:
    """Claude's {"mcpServers": {name: spec}} -> OpenCode's server map."""
    servers: dict = {}
    for name, spec in (claude_servers or {}).items():
        if not isinstance(spec, dict):
            continue
        if spec.get("command"):
            command = spec["command"]
            if isinstance(command, str):
                command = [command]
            args = spec.get("args") or []
            if isinstance(args, str):
                args = shlex.split(args)
            entry = {
                "type": "local",
                "command": [str(c) for c in list(command) + list(args)],
                # Expose MCP tools directly instead of through Code Mode; a
                # tool's name then stays recognisable in the event stream.
                "codemode": False,
            }
            env = spec.get("env")
            if isinstance(env, dict) and env:
                entry["environment"] = {str(k): str(v) for k, v in env.items()}
            servers[str(name)] = entry
        elif spec.get("url"):
            entry = {"type": "remote", "url": str(spec["url"])}
            headers = spec.get("headers")
            if isinstance(headers, dict) and headers:
                entry["headers"] = {str(k): str(v) for k, v in headers.items()}
            servers[str(name)] = entry
    return servers


def write_opencode_config(cwd: Path, mcp_config: Path | None) -> list[str]:
    """Translate `--mcp-config` into `<cwd>/opencode.json`; return server names.

    Only the brain passes --mcp-config, and its cwd is JARVIS's own brain
    home, so no user project is ever written to.  The file is 0600 because
    the config carries the user's server tokens.
    """
    if not mcp_config:
        return []
    try:
        data = json.loads(Path(mcp_config).read_text())
    except (OSError, ValueError):
        return []
    claude_servers = data.get("mcpServers") if isinstance(data, dict) else None
    if not isinstance(claude_servers, dict):
        return []
    servers = translate_mcp_servers(claude_servers)
    if not servers:
        return []
    path = Path(cwd) / "opencode.json"
    existing: dict = {}
    if path.exists():
        try:
            loaded = json.loads(path.read_text())
            if isinstance(loaded, dict):
                existing = loaded
        except (OSError, ValueError):
            existing = {}
    existing["mcp"] = {"servers": servers}
    tmp = Path(cwd) / ".opencode.json.tmp"
    tmp.write_text(json.dumps(existing, indent=2))
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return list(servers)


# ── tool names: OpenCode -> Claude Code ────────────────────────────────────

_OPENCODE_TO_CLAUDE = {
    "shell": "Bash", "bash": "Bash", "read": "Read", "write": "Write",
    "edit": "Edit", "patch": "Edit", "multiedit": "Edit", "glob": "Glob",
    "grep": "Grep", "ls": "LS", "list": "LS", "webfetch": "WebFetch",
    "websearch": "WebSearch", "task": "Task", "todowrite": "TodoWrite",
    "todoread": "TodoRead", "skill": "Skill", "question": "AskUserQuestion",
    "bashoutput": "BashOutput", "killshell": "KillShell",
}


def claude_tool_name(tool: str, servers: list[str]) -> str:
    """Name an OpenCode tool the way JARVIS's taint gate expects.

    `server_tool` (one of the user's MCP servers) becomes
    `mcp__server__tool`; web tools become WebFetch/WebSearch.  JARVIS keys
    its untrusted-content gate off exactly those names.
    """
    if not tool:
        return "tool"
    if tool.startswith("mcp__"):
        return tool
    for server in sorted(servers, key=len, reverse=True):
        for sep in ("__", "_"):
            prefix = f"{server}{sep}"
            if tool.startswith(prefix) and len(tool) > len(prefix):
                return f"mcp__{server}__{tool[len(prefix):]}"
    return _OPENCODE_TO_CLAUDE.get(tool.lower(), tool)


# ── event translation ──────────────────────────────────────────────────────

def _int(value) -> int:
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0


def _error_wording(message: str, error_type: str = "") -> str:
    """Phrase a provider auth failure the way brain.py's fatal check looks."""
    low = f"{message} {error_type}".lower()
    markers = ("api key", "apikey", "unauthorized", "authentication",
               "provider.auth", "credential", "not logged in", "login")
    if any(m in low for m in markers):
        return f"Failed to authenticate: {message}"
    return message


class Translator:
    """OpenCode `run --format json` events -> Claude Code stream-json events."""

    def __init__(self, *, model_label: str, tools: list[str],
                 servers: list[str]):
        self.model_label = model_label or ""
        self.tool_names = list(tools or [])
        self.servers = list(servers or [])
        self.session_id = ""
        self.init_emitted = False
        self._begin_turn()

    def _begin_turn(self) -> None:
        self.seen_text: dict[str, str] = {}
        self.step_text = ""
        self.final_text = ""
        self.steps = 0
        self.cost = 0.0
        self.output_tokens = 0
        self.cache_write = 0
        self.last_input = 0
        self.last_cache_read = 0
        self.error_text = ""
        self.saw_error = False
        self.abort = False
        self.started = time.monotonic()

    def begin_turn(self) -> None:
        self._begin_turn()

    def init_event(self) -> dict:
        self.init_emitted = True
        return {
            "type": "system", "subtype": "init",
            "session_id": self.session_id,
            "model": self.model_label,
            "cwd": os.getcwd(),
            "tools": list(self.tool_names),
            "mcp_servers": [{"name": s, "status": "connected"} for s in self.servers],
        }

    def _assistant(self, content: list[dict], usage: dict | None = None) -> dict:
        message: dict = {"role": "assistant", "content": content}
        if usage:
            message["usage"] = usage
        return {"type": "assistant", "session_id": self.session_id, "message": message}

    def handle(self, ev: dict) -> list[dict]:
        events: list[dict] = []
        sid = ev.get("sessionID") or ev.get("session_id")
        if isinstance(sid, str) and sid:
            self.session_id = sid
        if self.session_id and not self.init_emitted:
            events.append(self.init_event())

        kind = ev.get("type")
        part = ev.get("part") if isinstance(ev.get("part"), dict) else {}
        if kind == "step_start":
            self.step_text = ""
        elif kind == "text":
            pid = str(part.get("id") or "")
            text = part.get("text") if isinstance(part.get("text"), str) else ""
            prev = self.seen_text.get(pid, "")
            if text == prev:
                delta = ""
            elif text.startswith(prev):
                delta = text[len(prev):]
            else:
                delta = text
            self.seen_text[pid] = text
            if delta:
                self.step_text += delta
                self.final_text = self.step_text
                events.append({
                    "type": "stream_event", "session_id": self.session_id,
                    "event": {"type": "content_block_delta", "index": 0,
                              "delta": {"type": "text_delta", "text": delta}},
                })
                events.append(self._assistant([{"type": "text", "text": delta}]))
        elif kind == "tool_use":
            state = part.get("state") if isinstance(part.get("state"), dict) else {}
            tool_input = state.get("input")
            if not isinstance(tool_input, dict):
                tool_input = {}
            name = claude_tool_name(str(part.get("tool") or ""), self.servers)
            events.append(self._assistant([{
                "type": "tool_use",
                "id": str(part.get("id") or part.get("partID") or ""),
                "name": name,
                "input": tool_input,
            }]))
        elif kind == "step_finish":
            tokens = part.get("tokens") if isinstance(part.get("tokens"), dict) else {}
            cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
            self.steps += 1
            cost = part.get("cost")
            if isinstance(cost, (int, float)) and not isinstance(cost, bool):
                self.cost += float(cost)
            out_tokens = _int(tokens.get("output"))
            cache_w = _int(cache.get("write"))
            self.output_tokens += out_tokens
            self.cache_write += cache_w
            self.last_input = _int(tokens.get("input"))
            self.last_cache_read = _int(cache.get("read"))
            events.append(self._assistant([], usage={
                "input_tokens": self.last_input,
                "output_tokens": out_tokens,
                "cache_read_input_tokens": self.last_cache_read,
                "cache_creation_input_tokens": cache_w,
            }))
        elif kind == "error":
            err = ev.get("error") if isinstance(ev.get("error"), dict) else {}
            message = str(err.get("message") or err.get("type") or "OpenCode reported an error")
            self.saw_error = True
            self.error_text = _error_wording(message, str(err.get("type") or ""))
        elif kind == "retry":
            # OpenCode 2.6.6 does not exit on a free-limit refusal.  It prints
            # {"type":"retry", ... "retryAfterMs":390000, "error":{...}} and
            # waits for the provider to come back (measured: "the first comes
            # back in about 6 minutes").  JARVIS is waiting for a reply and
            # its warm-up times out long before that.  Treat a quota refusal
            # or a long wait as a failure NOW and stop the child, so the
            # fallback model can answer the turn.
            err = ev.get("error") if isinstance(ev.get("error"), dict) else {}
            message = str(err.get("message") or err.get("type") or "")
            err_type = str(err.get("type") or "")
            after_ms = ev.get("retryAfterMs", err.get("retryAfterMs", 0))
            long_wait = (isinstance(after_ms, (int, float))
                         and not isinstance(after_ms, bool) and after_ms >= 30000)
            # Newer retry events carry `nextRetryAt` (epoch ms) instead of a
            # delay.  Measure it against the event's own `timestamp`.
            next_at = ev.get("nextRetryAt")
            stamp = ev.get("timestamp")
            if (isinstance(next_at, (int, float)) and isinstance(stamp, (int, float))
                    and not isinstance(next_at, bool) and not isinstance(stamp, bool)
                    and next_at - stamp >= 30000):
                long_wait = True
            # A transport failure (ECONNREFUSED and friends) is not going to
            # heal by waiting: the provider endpoint is not reachable from
            # this machine at all.  Measured live on 2026-12-21: the default
            # free model retried `provider.transport ECONNREFUSED` every ~9s
            # until JARVIS's warm-up gave up.  Abort at once and use the
            # local fallback instead.
            if (is_quota_error(f"{message} {err_type}")
                    or is_transport_error(f"{message} {err_type}")
                    or long_wait):
                self.saw_error = True
                self.error_text = message or err_type or "provider unavailable"
                self.abort = True
        # step_start, reasoning and unknown types produce nothing.
        return events

    def result_event(self, returncode: int, stderr_text: str = "") -> dict:
        failed = self.saw_error or returncode != 0
        text = self.final_text.strip()
        error = self.error_text
        if failed and not error:
            error = (stderr_text or "").strip() or f"opencode exited with code {returncode}"
        result_text = error if failed and error else text
        return {
            "type": "result",
            "subtype": "error" if failed else "success",
            "is_error": bool(failed),
            "session_id": self.session_id,
            "duration_ms": int((time.monotonic() - self.started) * 1000),
            "num_turns": self.steps or 1,
            "result": result_text,
            "total_cost_usd": self.cost,
            "usage": {
                "input_tokens": self.last_input,
                "output_tokens": self.output_tokens,
                "cache_read_input_tokens": self.last_cache_read,
                "cache_creation_input_tokens": self.cache_write,
            },
        }


# ── session mapping (Claude session id -> OpenCode session id) ─────────────

def _session_map_path() -> Path:
    try:
        import data_paths
        return data_paths.data_dir() / "opencode_sessions.json"
    except Exception:
        return Path.home() / ".cache" / "jarvis-opencode-sessions.json"


def _load_session_map() -> dict:
    path = _session_map_path()
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_session_map(mapping: dict) -> None:
    path = _session_map_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        items = list(mapping.items())[-500:]
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(dict(items), indent=2))
        os.replace(tmp, path)
    except OSError:
        pass


# ── OpenCode invocation ────────────────────────────────────────────────────

def resolve_model(requested: str | None) -> str:
    if requested and "/" in requested:
        return requested
    return (os.getenv("JARVIS_OPENCODE_MODEL") or "").strip()


_QUOTA_MARKERS = ("usage limit", "free messages", "free limit", "paused by provider",
                  "chain_exhausted", "rate limit", "rate-limit", "quota",
                  "too many requests", "429")


def is_quota_error(text: str) -> bool:
    """True when OpenCode refused because a usage/day limit was reached."""
    low = (text or "").lower()
    return any(marker in low for marker in _QUOTA_MARKERS)


_TRANSPORT_MARKERS = (
    "econnrefused", "econnreset", "enotfound", "ehostunreach", "etimedout",
    "unable to connect", "connection refused", "connect failed",
    "provider.transport", "fetch failed",
)


def is_transport_error(text: str) -> bool:
    """True when the provider endpoint could not be reached at all."""
    low = (text or "").lower()
    return any(marker in low for marker in _TRANSPORT_MARKERS)


def should_fallback(text: str) -> bool:
    """Whether a failed attempt is one the local fallback model can replace."""
    return is_quota_error(text) or is_transport_error(text)


def ollama_base_url() -> str:
    host = (os.getenv("OLLAMA_HOST") or "http://127.0.0.1:11434").strip().rstrip("/")
    if "://" not in host:
        host = "http://" + host
    return host


def note_ollama_unreachable(translator: "Translator", model: str) -> bool:
    """Replace a raw connection error from a local Ollama model with a clear one.

    When Ollama is not running, OpenCode reports a bare provider.transport
    ECONNREFUSED.  Name the real cause and the remedy, so the brain log and
    the voice message tell the user what to do (run `ollama serve`).
    """
    if not (model or "").lower().startswith("ollama/"):
        return False
    if not translator.saw_error or not is_transport_error(translator.error_text):
        return False
    first = (translator.error_text or "").strip().splitlines()[0][:200]
    msg = (f"Ollama is not running at {ollama_base_url()} ({first}); the local "
           f"model {model} cannot answer. Start it with: ollama serve")
    translator.error_text = msg
    try:
        print(f"opencode: {msg}", file=sys.stderr)
    except OSError:
        pass
    return True


def fallback_model(current: str) -> str:
    """The model to retry on after a quota error, or "".

    OpenCode's free limit is shared by every free model and resets on a daily
    clock, so another free model does not help.  JARVIS_OPENCODE_FALLBACK_MODEL
    is usually a local model (ollama/qwen3:8b): it has no limit and is always
    there.  When it equals the model already in use, there is nothing to try.
    """
    fb = (os.getenv("JARVIS_OPENCODE_FALLBACK_MODEL") or "").strip()
    return fb if fb and fb != current else ""


def _attempt(model: str, session: str, fork: bool, auto: bool,
             prompt: str, cwd: Path, translator: "Translator") -> tuple[int, str]:
    cmd = build_cmd(model, session, fork, auto, prompt)

    def on_event(ev: dict) -> bool:
        for out in translator.handle(ev):
            _emit(out)
        return translator.abort

    try:
        return run_opencode(cmd, cwd, on_event)
    except OSError as e:
        return 127, f"could not start opencode: {e}"


def build_cmd(model: str, session: str, fork: bool, auto: bool,
              message: str) -> list[str]:
    exe = (os.getenv("JARVIS_OPENCODE_BIN") or "opencode").strip()
    cmd = shlex.split(exe) + ["run", "--format", "json"]
    if auto:
        cmd.append("--auto")
    if model:
        cmd += ["--model", model]
    if session:
        cmd += ["--session", session]
    if fork:
        cmd.append("--fork")
    cmd += ["--", message]
    return cmd


def run_opencode(cmd: list[str], cwd: Path, on_event) -> tuple[int, str]:
    """Run one `opencode run`, feeding each JSON event to `on_event`.

    When `on_event` returns True, stop the child at once: the caller has
    seen a failure it will handle itself (a long rate-limit wait).
    """
    proc = subprocess.Popen(
        cmd, cwd=str(cwd), stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace", bufsize=1,
    )
    err_chunks: list[str] = []

    def drain() -> None:
        try:
            for line in proc.stderr:
                err_chunks.append(line)
        except Exception:
            pass

    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    assert proc.stdout is not None
    for raw in proc.stdout:
        line = raw.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if isinstance(ev, dict):
            if on_event(ev):
                proc.kill()
                break
    rc = proc.wait()
    reader.join(timeout=2)
    return rc, "".join(err_chunks)[-8000:]


def _emit(ev: dict) -> None:
    try:
        sys.stdout.write(json.dumps(ev) + "\n")
        sys.stdout.flush()
    except BrokenPipeError:
        pass


def _emit_result(translator: "Translator", rc: int, stderr: str) -> None:
    """Emit the terminal `result` event, and mirror its error to stderr.

    run_executor records `error=stderr or exit code N` for a non-zero exit,
    so an OpenCode error that stayed only in the result event would show up
    in the dashboard as a bare exit code.
    """
    if translator.saw_error and translator.error_text:
        try:
            print(translator.error_text, file=sys.stderr)
        except OSError:
            pass
    _emit(translator.result_event(rc, stderr))


def _user_text(msg: dict) -> str:
    content = (msg.get("message") or {}).get("content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(b.get("text") or "") for b in content
                         if isinstance(b, dict) and b.get("type") == "text")
    return ""


def _wrap_system(prompt: str, system_prompt: str) -> str:
    if not system_prompt:
        return prompt
    return f"{system_prompt}\n\n---\n\n{prompt}"


def main(argv: list[str] | None = None) -> int:
    opts = parse_args(list(sys.argv[1:] if argv is None else argv))
    cwd = Path.cwd()
    mcp_path = Path(opts["mcp_config"]) if opts["mcp_config"] else None
    servers = write_opencode_config(cwd, mcp_path)
    model = resolve_model(opts["model"])

    translator = Translator(model_label=model or (opts["model"] or "opencode"),
                            tools=opts["tools"], servers=servers)

    if opts["input_format"] == "stream-json":
        session_arg = ""
        first_turn = True
        for raw in sys.stdin:
            line = raw.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if not isinstance(msg, dict) or msg.get("type") != "user":
                continue
            text = _user_text(msg)
            if not text.strip():
                continue
            prompt = _wrap_system(text, opts["system_prompt"]) if first_turn else text
            first_turn = False
            translator.begin_turn()
            translator.model_label = model or (opts["model"] or "opencode")
            rc, stderr = _attempt(model, session_arg, False, opts["auto"],
                                  prompt, cwd, translator)
            if translator.session_id:
                session_arg = translator.session_id
            fb = fallback_model(model)
            if translator.saw_error and should_fallback(translator.error_text) and fb:
                print(f"opencode: provider error on {model or 'the default model'}; "
                      f"retrying on {fb}", file=sys.stderr)
                translator.begin_turn()
                translator.model_label = fb
                rc, stderr = _attempt(fb, session_arg, False, opts["auto"],
                                      prompt, cwd, translator)
                if translator.session_id:
                    session_arg = translator.session_id
            note_ollama_unreachable(translator, fb if fb else model)
            _emit_result(translator, rc, stderr)
        return 0

    # One-shot run: the prompt is the positional argument or all of stdin.
    prompt = " ".join(opts["positional"]) if opts["positional"] else sys.stdin.read()
    if not prompt.strip():
        translator.saw_error = True
        translator.error_text = "no prompt given"
        _emit(translator.result_event(1))
        return 1
    prompt = _wrap_system(prompt, opts["system_prompt"])

    session_arg = ""
    fork = False
    session_key = opts["session_id"] or opts["resume"]
    if opts["resume"]:
        mapped = _load_session_map().get(opts["resume"])
        if mapped:
            session_arg = mapped
            fork = bool(opts["fork"])

    rc, stderr = _attempt(model, session_arg, fork, opts["auto"], prompt, cwd, translator)
    fb = fallback_model(model)
    if translator.saw_error and should_fallback(translator.error_text) and fb:
        print(f"opencode: provider error on {model or 'the default model'}; "
              f"retrying on {fb}", file=sys.stderr)
        if translator.session_id:
            session_arg = translator.session_id
        translator.begin_turn()
        translator.model_label = fb
        rc, stderr = _attempt(fb, session_arg, False, opts["auto"],
                              prompt, cwd, translator)
    note_ollama_unreachable(translator, fb if fb else model)
    _emit_result(translator, rc, stderr)
    if session_key and translator.session_id:
        mapping = _load_session_map()
        mapping[session_key] = translator.session_id
        _save_session_map(mapping)
    return 0 if rc == 0 and not translator.saw_error else 1


if __name__ == "__main__":
    sys.exit(main())
