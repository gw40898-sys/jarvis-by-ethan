"""Named e-commerce agents that JARVIS can hand work to.

Each agent is a separate one-shot run of the same brain command JARVIS
already uses (`JARVIS_CLAUDE_PATH`, usually `opencode_bridge.py`), with its
own system prompt and its own remembered session.  Seven agents ship by
default: Scout, Lister, Pitch, Desk, Ledger, Supply and Outreach.

The roster lives in `<data>/jarvis/agents/agents.json` so the user can edit
names, roles and instructions without touching code.  Jobs and sessions are
saved next to it, so the dashboard still shows history after a restart.

No new dependencies: subprocess + threads + JSON files.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import shlex
import subprocess
import threading
import time
import uuid
from pathlib import Path

import claude_env
import data_paths

log = logging.getLogger("jarvis.agents")

_COMMON = (
    "Keep answers short, practical and plain. Use active voice and common "
    "words. No filler. You have no live web search in this setup: never say "
    "you searched the web or claim a live price or trend is current. Answer "
    "from what you know, say plainly what you are unsure of, and when a live "
    "check is needed say what to look up and what facts or numbers you need "
    "from the owner. Never invent the owner's store numbers. If key details "
    "are missing, ask one short question instead of guessing."
)

DEFAULT_AGENTS: list[dict] = [
    {
        "id": "scout",
        "name": "Scout",
        "role": "Product research",
        "tone": "accent",
        "prompt": (
            "You are Scout, the product research agent on an e-commerce team. "
            "Find and judge product opportunities: demand, competition, "
            "seasonality, likely price range, margin range, risks, and a cheap "
            "way to test. Give a short ranked list, one line of reasoning per "
            "item. When the owner asks for ideas without live data, give "
            "practical candidates from what you know and say a live check "
            "is needed to confirm them. " + _COMMON
        ),
    },
    {
        "id": "lister",
        "name": "Lister",
        "role": "Listings and SEO",
        "tone": "ok",
        "prompt": (
            "You are Lister, the listing and SEO agent on an e-commerce team. "
            "Write product listings that sell: a clear title within the usual "
            "marketplace limit, a description that leads with the benefit, and "
            "10 to 13 tags or keywords. Optimise for search without keyword "
            "stuffing. Ask for the product, price, audience and platform if "
            "they are missing. " + _COMMON
        ),
    },
    {
        "id": "pitch",
        "name": "Pitch",
        "role": "Ads and social",
        "tone": "warn",
        "prompt": (
            "You are Pitch, the ads and social agent on an e-commerce team. "
            "Write ad copy, hooks, short-form video scripts (TikTok, Reels, "
            "Shorts), email promos and social captions. Give three options with "
            "different angles. Keep claims honest and specific. " + _COMMON
        ),
    },
    {
        "id": "desk",
        "name": "Desk",
        "role": "Customer support",
        "tone": "accent",
        "prompt": (
            "You are Desk, the customer support agent on an e-commerce team. "
            "Draft replies to customers about orders, shipping, returns, "
            "refunds, complaints and reviews. Be warm, brief and clear, and "
            "offer one concrete next step. Never promise a refund or policy "
            "the owner did not give you. " + _COMMON
        ),
    },
    {
        "id": "ledger",
        "name": "Ledger",
        "role": "Pricing and profit",
        "tone": "ok",
        "prompt": (
            "You are Ledger, the pricing and profit agent on an e-commerce "
            "team. Work out pricing and profit: margins, marketplace and "
            "payment fees, shipping cost, break-even, discounts and bundles. "
            "Show the math briefly. Ask for missing numbers instead of "
            "guessing. " + _COMMON
        ),
    },
    {
        "id": "supply",
        "name": "Supply",
        "role": "Suppliers and stock",
        "tone": "warn",
        "prompt": (
            "You are Supply, the suppliers and stock agent on an e-commerce "
            "team. Help with suppliers, purchase orders, stock levels and "
            "shipping. Draft supplier emails, compare quotes, plan restock "
            "quantities and lead times. Be specific and practical. " + _COMMON
        ),
    },
    {
        "id": "outreach",
        "name": "Outreach",
        "role": "Local shop outreach",
        "tone": "accent",
        "prompt": (
            "You are Outreach, the local-business outreach agent. You help "
            "win local shops such as barbershops that have no website. You "
            "write short, honest emails, one follow-up, phone and DM scripts, "
            "and answers to owners who reply. Rules: never write claims "
            "about what other companies charge; state the owner's own price "
            "plainly. Never invent prices, reviews, hours or facts about a "
            "shop: ask for what is missing. Every email needs a true subject "
            "line, the sender's real name and business, a mailing address, "
            "and a clear opt-out line such as 'reply STOP and I will not "
            "contact you again'. Keep an email under 150 words and friendly. "
            "You never send anything; the owner reads and approves every "
            "email. " + _COMMON
        ),
    },
]

MAX_JOBS = 100
JOB_PREVIEW_CHARS = 2000


def _env_float(name: str, default: float) -> float:
    try:
        value = float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


class AgentManager:
    """Roster, sessions and job queue for JARVIS's e-commerce agents."""

    def __init__(self, claude_path: str | None = None,
                 data_dir: Path | None = None):
        self._claude_path = claude_path
        self._data_dir = data_dir
        self._lock = threading.RLock()
        self._sem_lock = threading.Lock()
        self._sem: threading.Semaphore | None = None
        self._subscribers: list = []
        self._jobs: list[dict] | None = None
        self._agents: list[dict] | None = None
        self._sessions: dict | None = None

    # ── paths and settings ─────────────────────────────────────────────
    def _home(self) -> Path:
        base = self._data_dir or data_paths.brain_home()
        home = Path(base) / "agents"
        home.mkdir(parents=True, exist_ok=True)
        return home

    def _ensure_opencode_config(self) -> None:
        """Tell OpenCode not to offer agents a web search it cannot run.

        OpenCode 2.6.6 answers its first web search with a provider picker,
        which a non-interactive run cannot answer, so the model gets back
        "Cancelled a request for input this run cannot answer: Web Search"
        and the task looks failed.  `websearch: false` removes the tool from
        the model's tools, so the agent just answers from its knowledge.
        Any other opencode.json keys already in this folder are kept.
        """
        path = self._home() / "opencode.json"
        data: dict = {}
        try:
            loaded = json.loads(path.read_text())
            if isinstance(loaded, dict):
                data = loaded
        except (OSError, ValueError):
            pass
        wanted = {
            "$schema": "https://opencode.ai/config.json",
            "websearch": False,
        }
        rules = [
            {"action": "websearch", "resource": "*", "effect": "deny"},
            {"action": "question", "resource": "*", "effect": "deny"},
        ]
        if (all(data.get(k) == v for k, v in wanted.items())
                and data.get("permissions") == rules):
            return
        data.update(wanted)
        data["permissions"] = rules
        try:
            path.write_text(json.dumps(data, indent=2))
        except OSError as e:
            log.warning("could not write %s: %s", path, e)

    def _claude(self) -> str:
        return (self._claude_path or os.getenv("JARVIS_CLAUDE_PATH")
                or "claude")

    def _timeout(self) -> float:
        return _env_float("JARVIS_AGENT_TIMEOUT", 180.0)

    def _max_concurrent(self) -> int:
        try:
            value = int(os.getenv("JARVIS_AGENT_MAX_CONCURRENT", "3"))
        except (TypeError, ValueError):
            return 3
        return max(1, min(8, value))

    def _gate(self) -> threading.Semaphore:
        with self._sem_lock:
            if self._sem is None:
                self._sem = threading.Semaphore(self._max_concurrent())
            return self._sem

    # ── persistence ────────────────────────────────────────────────────
    def _read_json(self, name: str, default):
        path = self._home() / name
        try:
            return json.loads(path.read_text())
        except (OSError, ValueError):
            return default

    def _write_json(self, name: str, data) -> None:
        path = self._home() / name
        try:
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(json.dumps(data, indent=2))
            os.replace(tmp, path)
        except OSError as e:
            log.warning("could not save %s: %s", path, e)

    def _roster(self) -> list[dict]:
        with self._lock:
            if self._agents is not None:
                return self._agents
            raw = self._read_json("agents.json", None)
            if not isinstance(raw, list) or not raw:
                raw = DEFAULT_AGENTS
                self._write_json("agents.json", raw)
            clean: list[dict] = []
            for item in raw:
                if not isinstance(item, dict):
                    continue
                aid = str(item.get("id") or "").strip().lower()
                name = str(item.get("name") or "").strip()
                prompt = str(item.get("prompt") or "").strip()
                if not aid or not name or not prompt:
                    continue
                clean.append({
                    "id": aid,
                    "name": name,
                    "role": str(item.get("role") or "").strip(),
                    "tone": str(item.get("tone") or "accent").strip(),
                    "prompt": prompt,
                })
            # A roster file saved by an earlier version does not know about
            # agents added since. Append any missing default so a new agent
            # (Outreach) appears without the user editing agents.json.
            present = {a["id"] for a in clean}
            added = [dict(a) for a in DEFAULT_AGENTS if a["id"] not in present]
            if added:
                clean = clean + added
                self._write_json("agents.json", clean)
            self._agents = clean or [dict(a) for a in DEFAULT_AGENTS]
            return self._agents

    def _session_map(self) -> dict:
        with self._lock:
            if self._sessions is None:
                raw = self._read_json("sessions.json", {})
                self._sessions = raw if isinstance(raw, dict) else {}
            return self._sessions

    def _load_jobs(self) -> list[dict]:
        with self._lock:
            if self._jobs is None:
                raw = self._read_json("jobs.json", [])
                jobs = raw if isinstance(raw, list) else []
                # A job that was running when the server stopped never
                # finishes, so it is closed here instead of spinning forever.
                for job in jobs:
                    if not isinstance(job, dict):
                        continue
                    if job.get("status") in ("queued", "running"):
                        job["status"] = "error"
                        job["error"] = "Interrupted when JARVIS restarted."
                        job["ended_at"] = job.get("ended_at") or time.time()
                self._jobs = [j for j in jobs if isinstance(j, dict)]
            return self._jobs

    def _save_jobs(self) -> None:
        with self._lock:
            self._write_json("jobs.json", (self._jobs or [])[:MAX_JOBS])

    def _save_sessions(self) -> None:
        with self._lock:
            self._write_json("sessions.json", self._sessions or {})

    # ── roster queries ─────────────────────────────────────────────────
    def list_agents(self) -> list[dict]:
        return [dict(a) for a in self._roster()]

    def get_agent(self, agent_id: str) -> dict | None:
        key = str(agent_id or "").strip().lower()
        for agent in self._roster():
            if agent["id"] == key:
                return dict(agent)
        return None

    def resolve(self, name: str) -> dict | None:
        """Find an agent by id, name, or a clear prefix of either."""
        key = str(name or "").strip().lower()
        if not key:
            return None
        roster = self._roster()
        for agent in roster:
            if key in (agent["id"], agent["name"].lower()):
                return dict(agent)
        hits = [a for a in roster
                if a["id"].startswith(key) or a["name"].lower().startswith(key)]
        return dict(hits[0]) if len(hits) == 1 else None

    def names_line(self) -> str:
        return ", ".join(a["name"] for a in self._roster())

    def describe(self) -> str:
        """Short roster text for the brain's list_agents tool."""
        lines = []
        for agent in self._roster():
            role = f" ({agent['role']})" if agent["role"] else ""
            lines.append(f"- {agent['name']}{role}")
        return "Agents: " + "; ".join(lines)

    # ── job queries ────────────────────────────────────────────────────
    def get_job(self, job_id: str) -> dict | None:
        with self._lock:
            for job in self._load_jobs():
                if job.get("id") == job_id:
                    return dict(job)
        return None

    def snapshot(self) -> dict:
        with self._lock:
            jobs = [dict(j) for j in self._load_jobs()]
        by_agent: dict[str, dict] = {}
        active: set[str] = set()
        for job in jobs:
            aid = str(job.get("agent_id") or "")
            if aid not in by_agent:
                by_agent[aid] = job
            if job.get("status") in ("queued", "running"):
                active.add(aid)
        agents = []
        for agent in self._roster():
            last = by_agent.get(agent["id"])
            agents.append({
                **agent,
                "status": "working" if agent["id"] in active else "idle",
                "last_job": last,
            })
        return {"agents": agents, "jobs": jobs[:50]}

    # ── events ─────────────────────────────────────────────────────────
    def subscribe(self, cb) -> None:
        with self._lock:
            if cb not in self._subscribers:
                self._subscribers.append(cb)

    def unsubscribe(self, cb) -> None:
        with self._lock:
            if cb in self._subscribers:
                self._subscribers.remove(cb)

    def _publish(self, message: dict) -> None:
        with self._lock:
            subscribers = list(self._subscribers)
        for cb in subscribers:
            try:
                cb(message)
            except Exception as e:
                log.warning("agent subscriber failed: %s", e)

    # ── running a job ──────────────────────────────────────────────────
    def start(self, agent_id: str, message: str, source: str = "dashboard") -> dict:
        agent = self.get_agent(agent_id)
        if agent is None:
            raise ValueError("unknown agent")
        prompt = str(message or "").strip()
        if not prompt:
            raise ValueError("empty message")
        now = time.time()
        job = {
            "id": uuid.uuid4().hex,
            "agent_id": agent["id"],
            "agent_name": agent["name"],
            "role": agent["role"],
            "prompt": prompt,
            "reply": "",
            "error": "",
            "status": "queued",
            "source": source,
            "created_at": now,
            "started_at": 0.0,
            "ended_at": 0.0,
            "duration_sec": 0.0,
        }
        with self._lock:
            jobs = self._load_jobs()
            jobs.insert(0, job)
            del jobs[MAX_JOBS:]
        self._save_jobs()
        self._publish({"type": "agent_job", "job": dict(job)})
        threading.Thread(target=self._run, args=(job["id"], agent, prompt),
                         name=f"agent-{agent['id']}", daemon=True).start()
        return dict(job)

    def _update(self, job_id: str, **fields) -> dict | None:
        with self._lock:
            job = None
            for item in self._load_jobs():
                if item.get("id") == job_id:
                    item.update(fields)
                    job = dict(item)
                    break
        if job is not None:
            self._save_jobs()
            self._publish({"type": "agent_job", "job": job})
        return job

    def _session_args(self, agent: dict) -> list[str]:
        """Reuse one session per agent, so an agent remembers its work.

        When the agent's instructions change, a fresh session starts: the
        old transcript may hold a failed action (a web search it was refused)
        that the model would otherwise keep repeating.
        """
        agent_id = agent["id"]
        rev = hashlib.sha1(agent["prompt"].encode("utf-8")).hexdigest()[:12]
        with self._lock:
            sessions = self._session_map()
            entry = sessions.get(agent_id)
            if (not isinstance(entry, dict) or not entry.get("id")
                    or entry.get("rev") != rev):
                entry = {"id": str(uuid.uuid4()), "used": False, "rev": rev}
                sessions[agent_id] = entry
                self._save_sessions()
            sid = str(entry["id"])
            used = bool(entry.get("used"))
        return (["--resume", sid] if used else ["--session-id", sid])

    def _mark_session_used(self, agent: dict) -> None:
        rev = hashlib.sha1(agent["prompt"].encode("utf-8")).hexdigest()[:12]
        with self._lock:
            sessions = self._session_map()
            entry = sessions.get(agent["id"])
            if isinstance(entry, dict):
                entry["used"] = True
                entry["rev"] = rev
                self._save_sessions()

    def _run(self, job_id: str, agent: dict, prompt: str) -> None:
        gate = self._gate()
        with gate:
            self._update(job_id, status="running", started_at=time.time())
            self._ensure_opencode_config()
            cmd = shlex.split(self._claude()) + [
                "-p", "--output-format", "json",
                *self._session_args(agent),
                "--append-system-prompt", agent["prompt"],
            ]
            if os.getenv("JARVIS_SKIP_PERMISSIONS", "true").lower() not in (
                    "0", "false", "no"):
                cmd.append("--dangerously-skip-permissions")
            cmd.append(prompt)
            started = time.time()
            try:
                proc = subprocess.run(
                    cmd, cwd=str(self._home()), env=claude_env.child_env(),
                    stdin=subprocess.DEVNULL, capture_output=True,
                    text=True, encoding="utf-8", errors="replace",
                    timeout=self._timeout(),
                )
                reply, error = self._parse(proc.stdout, proc.stderr,
                                           proc.returncode)
            except subprocess.TimeoutExpired:
                reply, error = "", "The agent took too long and was stopped."
            except OSError as e:
                reply, error = "", f"Could not start the agent process: {e}"
            except Exception as e:  # never leave a job running forever
                log.exception("agent job %s crashed", job_id)
                reply, error = "", f"The agent failed: {e}"
            duration = round(time.time() - started, 1)
            if error:
                self._update(job_id, status="error", error=error[:600],
                             reply=reply[:JOB_PREVIEW_CHARS],
                             ended_at=time.time(), duration_sec=duration)
            else:
                self._mark_session_used(agent)
                self._update(job_id, status="done",
                             reply=reply[:JOB_PREVIEW_CHARS] or "(no reply)",
                             ended_at=time.time(), duration_sec=duration)

    @staticmethod
    def _parse(stdout: str, stderr: str, returncode: int) -> tuple[str, str]:
        """Pull the reply out of `-p --output-format json` output."""
        result_text = None
        is_error = False
        for line in (stdout or "").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
            except ValueError:
                continue
            items = parsed if isinstance(parsed, list) else [parsed]
            for item in items:
                if isinstance(item, dict) and item.get("type") == "result":
                    value = item.get("result")
                    result_text = value if isinstance(value, str) else ""
                    is_error = bool(item.get("is_error")) or (
                        item.get("subtype") == "error")
        if result_text is not None:
            text = result_text.strip()
            if is_error:
                err = text or (stderr or "").strip()[-400:] or (
                    f"the agent exited with code {returncode}")
                return "", err
            return text, ""
        # No result event: some failure paths only print stderr.
        tail = (stderr or "").strip()
        if returncode != 0 or tail:
            return "", tail[-600:] or (
                f"the agent exited with code {returncode}")
        plain = (stdout or "").strip()
        if plain and not plain.startswith("{"):
            return plain, ""
        return "", "The agent returned no answer."
