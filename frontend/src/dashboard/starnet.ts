/**
 * The StarNet view: the local pixel-art AI agent station (androoAGI/starnet).
 *
 * StarNet is a separate Node app on 127.0.0.1:8787. This view checks whether
 * it is installed and running, installs it from the public GitHub repo,
 * starts it, stops the process JARVIS started, and opens it in a new tab.
 *
 * Every piece of text here comes from JARVIS's own backend, and DOM is built
 * with createElement/textContent only — no innerHTML.
 */
import {
  getStarNetStatus, installStarNet, startStarNet, stopStarNet,
  type StarNetStatus,
} from "./api";
import { el, panel, pill, button, emptyState, type Tone } from "./ui";

let started = false;
let status: StarNetStatus | null = null;
let busy = false;
let pollTimer: number | null = null;

interface Refs {
  host: HTMLElement;
  dot: HTMLElement;
  statePill: HTMLElement;
  note: HTMLElement;
  actions: HTMLElement;
  notice: HTMLElement;
  facts: HTMLElement;
}

let refs: Refs | null = null;

function errorText(e: unknown): string {
  return e instanceof Error && e.message ? e.message : "The StarNet request failed.";
}

function isVisible(): boolean {
  return !!refs && !refs.host.hidden;
}

function showNotice(text: string): void {
  if (!refs) return;
  refs.notice.textContent = text;
  refs.notice.hidden = text === "";
}

// ── Building the view ───────────────────────────────────────────────────────

function buildView(): void {
  const host = document.getElementById("starnet-view");
  if (!host || refs) return;

  const station = panel("StarNet", { meta: "local agent station" });

  const dot = el("span", "dot dot--void tone-idle");
  dot.setAttribute("aria-hidden", "true");
  const statePill = el("span");
  const note = el("span", "starnet-note");
  const statusLine = el("div", "starnet-status");
  statusLine.append(dot, statePill, note);

  const actions = el("div", "starnet-actions");
  const notice = el("div", "starnet-notice tone-bad");
  notice.hidden = true;
  notice.setAttribute("role", "status");

  const facts = el("div", "starnet-facts");
  station.body.append(statusLine, actions, notice, facts);

  host.replaceChildren(station.root);
  refs = { host, dot, statePill, note, actions, notice, facts };
}

// ── Painting ────────────────────────────────────────────────────────────────

function setDot(tone: Tone, shape: string): void {
  if (!refs) return;
  refs.dot.className = `dot ${shape} tone-${tone}`;
}

function paint(): void {
  if (!refs) return;
  const s = status;
  refs.actions.replaceChildren();
  refs.facts.replaceChildren();

  if (!s) {
    setDot("idle", "dot--void");
    refs.statePill.replaceChildren(pill("unknown", "idle"));
    refs.note.textContent = "Could not read StarNet status.";
    return;
  }

  // State word + note.
  if (s.installing) {
    setDot("warn", "dot--live");
    refs.statePill.replaceChildren(pill("downloading", "warn"));
    refs.note.textContent =
      "JARVIS is cloning the StarNet repo from GitHub and installing its Node packages. This can take a few minutes and about 5 GB of disk.";
  } else if (s.running) {
    setDot("ok", "dot--done");
    refs.statePill.replaceChildren(pill("running", "ok"));
    refs.note.textContent = s.managed
      ? "StarNet is running on this Mac and was started by JARVIS."
      : "StarNet is running on this Mac. JARVIS can open it, but did not start it.";
  } else if (s.installed) {
    setDot("idle", "dot--void");
    refs.statePill.replaceChildren(pill("stopped", "idle"));
    refs.note.textContent = "StarNet is installed but not running.";
  } else {
    setDot("dim", "dot--void");
    refs.statePill.replaceChildren(pill("not installed", "dim"));
    refs.note.textContent =
      "StarNet is a separate app from GitHub. Install it here, then start it and open it in your browser.";
  }

  // Actions.
  const open = el("a", "btn", "Open StarNet");
  open.href = s.url;
  open.target = "_blank";
  open.rel = "noopener noreferrer";
  open.hidden = !s.running;

  const github = el("a", "btn btn--quiet", "Open on GitHub");
  github.href = s.repo;
  github.target = "_blank";
  github.rel = "noopener noreferrer";

  if (s.installing) {
    refs.actions.append(github);
  } else if (s.running) {
    refs.actions.append(open, github);
    if (s.managed) {
      refs.actions.append(button("Stop StarNet", () => void onStop(), { quiet: true }));
    }
  } else if (s.installed) {
    refs.actions.append(
      button("Start StarNet", () => void onStart(), { tone: "accent" }),
      github,
    );
  } else {
    refs.actions.append(
      button("Install StarNet", () => void onInstall(), { tone: "accent" }),
      github,
    );
  }
  if (busy) {
    for (const node of refs.actions.querySelectorAll("button")) node.disabled = true;
  }

  // Facts: address, folder, and what is missing.
  const pairs: [string, string][] = [
    ["Address", s.url],
    ["Folder", s.dir],
  ];
  if (!s.installed && !s.installing && !s.node) {
    pairs.push(["Node.js", "not found — install Node.js 18+ to start StarNet"]);
  }
  if (s.error) pairs.push(["Last problem", s.error]);
  for (const [k, v] of pairs) {
    const line = el("div", "starnet-fact");
    line.append(el("span", "starnet-fact-key", k), el("span", "starnet-fact-val", v));
    refs.facts.append(line);
  }

  if (!s.running && !s.installed && !s.installing) {
    refs.facts.append(emptyState(
      "StarNet can use the same Claude Code login as JARVIS (pick CLAUDE CODE as the provider inside StarNet).", true));
  }
}

// ── Actions ─────────────────────────────────────────────────────────────────

async function loadStatus(): Promise<void> {
  try {
    status = await getStarNetStatus();
    if (!busy) showNotice("");
  } catch (e) {
    showNotice(errorText(e));
  }
  paint();
  schedulePoll();
}

function schedulePoll(): void {
  if (pollTimer !== null) return;
  if (!isVisible()) return;
  pollTimer = window.setTimeout(() => {
    pollTimer = null;
    if (isVisible()) void loadStatus();
  }, status?.installing ? 3000 : 5000);
}

async function runAction(fn: () => Promise<StarNetStatus>): Promise<void> {
  if (busy) return;
  busy = true;
  showNotice("");
  paint();
  try {
    status = await fn();
  } catch (e) {
    showNotice(errorText(e));
    try { status = await getStarNetStatus(); } catch { /* keep the old view */ }
  } finally {
    busy = false;
  }
  paint();
  schedulePoll();
}

async function onInstall(): Promise<void> {
  const dir = status?.dir ?? "";
  const ok = window.confirm(
    "Download StarNet from GitHub into " + dir + "?\n\nThis clones about 4 GB, installs its Node packages, and can take a few minutes.");
  if (!ok) return;
  await runAction(installStarNet);
}

async function onStart(): Promise<void> {
  await runAction(startStarNet);
}

async function onStop(): Promise<void> {
  await runAction(stopStarNet);
}

// ── Entry points ────────────────────────────────────────────────────────────

export function initStarNet(): void {
  if (started) return;
  started = true;
  buildView();
}

export async function refreshStarNet(): Promise<void> {
  if (!started) return;
  if (pollTimer !== null) {
    window.clearTimeout(pollTimer);
    pollTimer = null;
  }
  await loadStatus();
}
