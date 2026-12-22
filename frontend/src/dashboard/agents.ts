/**
 * The Agents view: JARVIS's named e-commerce agents.
 *
 * One card per agent: state, its last answer, and a small form to give it a
 * task without using voice. Every agent answer is model output, so it is
 * rendered with textContent only — never innerHTML.
 *
 * The list refreshes on a short poll while the tab is open: an agent job can
 * run for a minute, and the poll keeps every card honest with no socket.
 */
import { el, panel, pill, statusDot, setTone, emptyState, type Tone } from "./ui";

interface AgentJob {
  id: string;
  agent_id: string;
  agent_name: string;
  role?: string;
  prompt: string;
  reply: string;
  error: string;
  status: string;
  source?: string;
  created_at: number;
  started_at: number;
  ended_at: number;
  duration_sec: number;
}

interface AgentInfo {
  id: string;
  name: string;
  role: string;
  tone: string;
  prompt?: string;
  status: string;
  last_job: AgentJob | null;
}

interface Snapshot {
  agents: AgentInfo[];
  jobs: AgentJob[];
}

interface Card {
  agent: AgentInfo;
  root: HTMLElement;
  dotHost: HTMLElement;
  pillEl: HTMLElement;
  whenEl: HTMLElement;
  askedEl: HTMLElement;
  replyEl: HTMLElement;
  input: HTMLInputElement;
  send: HTMLButtonElement;
}

const TONES: Tone[] = ["accent", "ok", "warn", "bad", "idle", "dim"];

function toneOf(value: string): Tone {
  return (TONES as string[]).includes(value) ? (value as Tone) : "accent";
}

function fmtWhen(epochSec: number): string {
  if (!epochSec) return "";
  const d = new Date(epochSec * 1000);
  const now = new Date();
  if (d.toDateString() === now.toDateString()) {
    return d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  }
  return d.toLocaleDateString([], { month: "short", day: "numeric" });
}

function fmtDuration(sec: number): string {
  if (!sec) return "";
  return sec < 60 ? `${Math.round(sec)}s` : `${Math.floor(sec / 60)}m ${Math.round(sec % 60)}s`;
}

const cards = new Map<string, Card>();
let started = false;
let inflight = false;
let errorEl: HTMLElement | null = null;

function layout(): HTMLElement | null {
  const host = document.getElementById("agents-view");
  if (!host) return null;
  let grid = host.querySelector<HTMLElement>(".agents-grid");
  if (!grid) {
    grid = el("div", "agents-grid");
    errorEl = el("div", "empty");
    errorEl.textContent =
      "Agents are not available — the server did not answer /api/agents.";
    errorEl.hidden = true;
    host.replaceChildren(errorEl, grid);
  }
  return grid;
}

async function sendAsk(agent: AgentInfo, input: HTMLInputElement,
                       send: HTMLButtonElement): Promise<void> {
  const message = input.value.trim();
  if (!message) return;
  send.disabled = true;
  try {
    const res = await fetch(`/api/agents/${encodeURIComponent(agent.id)}/ask`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ message }),
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    input.value = "";
    await refreshAgents();
  } catch (e) {
    console.error("[agents] ask failed", e);
  } finally {
    send.disabled = false;
  }
}

function buildCard(grid: HTMLElement, agent: AgentInfo): Card {
  const p = panel(agent.name, { meta: agent.role || "e-commerce agent", tone: toneOf(agent.tone) });
  p.body.classList.add("agent-card-body");

  const statusRow = el("div", "agent-head");
  const dotHost = el("span", "agent-dot");
  const pillEl = pill("idle", "idle");
  const whenEl = el("span", "agent-when");
  statusRow.append(dotHost, pillEl, whenEl);

  const askedEl = el("div", "agent-asked");
  askedEl.hidden = true;

  const replyEl = el("pre", "agent-reply");

  const form = el("form", "agent-form");
  const input = el("input", "agent-input");
  input.type = "text";
  input.placeholder = `Ask ${agent.name} something…`;
  input.setAttribute("aria-label", `Ask ${agent.name} a task`);
  const send = el("button", "agent-send", "Ask");
  send.type = "submit";
  form.append(input, send);

  p.body.append(statusRow, form, askedEl, replyEl);

  const card: Card = { agent, root: p.root, dotHost, pillEl, whenEl, askedEl,
                       replyEl, input, send };
  form.addEventListener("submit", (ev) => {
    ev.preventDefault();
    void sendAsk(card.agent, input, send);
  });
  grid.append(p.root);
  return card;
}

function updateCard(card: Card, agent: AgentInfo): void {
  card.agent = agent;
  const last = agent.last_job;
  const running = !!last && (last.status === "queued" || last.status === "running");
  const state = running ? (last!.status === "queued" ? "queued" : "working")
    : last ? (last.status === "done" ? "idle" : "failed") : "idle";

  card.dotHost.replaceChildren(statusDot(state));
  let label = "idle";
  let tone: Tone = "idle";
  if (running) {
    label = last!.status === "queued" ? "queued" : "working";
    tone = last!.status === "queued" ? "warn" : "accent";
  } else if (last && last.status === "done") {
    label = "ready";
    tone = "ok";
  } else if (last && last.status === "error") {
    label = "error";
    tone = "bad";
  }
  card.pillEl.textContent = label;
  setTone(card.pillEl, tone);

  card.whenEl.textContent = last
    ? `${fmtWhen(last.created_at)}${last.duration_sec ? ` · ${fmtDuration(last.duration_sec)}` : ""}`
    : "";

  card.askedEl.textContent = last ? `You asked: ${last.prompt}` : "";
  card.askedEl.hidden = !last;

  if (!last) {
    card.replyEl.textContent =
      `No tasks yet. Ask ${agent.name} here, or tell JARVIS: “Ask ${agent.name} …”.`;
  } else if (running) {
    card.replyEl.textContent = "Working on it…";
  } else if (last.status === "done") {
    card.replyEl.textContent = last.reply || "(no reply)";
  } else {
    card.replyEl.textContent = last.error || "The agent could not answer.";
  }
}

function render(snap: Snapshot): void {
  const grid = layout();
  if (!grid) return;
  if (errorEl) errorEl.hidden = true;
  const seen = new Set<string>();
  for (const agent of snap.agents) {
    seen.add(agent.id);
    let card = cards.get(agent.id);
    if (!card) {
      card = buildCard(grid, agent);
      cards.set(agent.id, card);
    }
    updateCard(card, agent);
  }
  for (const [id, card] of [...cards]) {
    if (!seen.has(id)) {
      card.root.remove();
      cards.delete(id);
    }
  }
  if (snap.agents.length === 0) {
    grid.replaceChildren(emptyState("No agents are set up yet."));
  }
}

export async function refreshAgents(): Promise<void> {
  const host = document.getElementById("agents-view");
  if (!host || inflight) return;
  inflight = true;
  try {
    const res = await fetch("/api/agents", { headers: { Accept: "application/json" } });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    render(await res.json() as Snapshot);
  } catch (e) {
    console.error("[agents] fetch failed", e);
    layout();
    if (errorEl && cards.size === 0) errorEl.hidden = false;
  } finally {
    inflight = false;
  }
}

export function initAgents(): void {
  if (started) return;
  started = true;
  layout();
  void refreshAgents();
  // Only poll while the Agents tab is the one on screen.
  setInterval(() => {
    const host = document.getElementById("agents-view");
    if (host && !host.hidden) void refreshAgents();
  }, 2000);
}
