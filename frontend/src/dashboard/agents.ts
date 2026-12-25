/**
 * The Agents view: JARVIS's e-commerce crew on a pixel-art spaceship.
 *
 * JARVIS commands from the big central bridge. Each agent room connects to it
 * by corridors, alternating left and right. Every room is drawn on a canvas with
 * fillRect only (pixel art, no image files, no libraries), and its state
 * comes from /api/agents: idle, working, or error.
 *
 * Click a room to open that agent's panel below the ship: its last task, its
 * answer, and a form to give it a new task. Everything an agent writes is
 * model output, so DOM text goes through textContent only — never innerHTML.
 */
import { el, panel, pill, statusDot, setTone, emptyState, type Tone, type PanelParts } from "./ui";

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
  status: string;
  last_job: AgentJob | null;
}

interface Snapshot {
  agents: AgentInfo[];
  jobs: AgentJob[];
  jarvis?: { status: string };
}

interface Room {
  agent: AgentInfo;
  root: HTMLButtonElement;
  canvas: HTMLCanvasElement;
  bubble: HTMLElement;
  corridor: HTMLElement;
  state: "idle" | "working" | "error";
}

const TONES: Tone[] = ["accent", "ok", "warn", "bad", "idle", "dim"];

function toneOf(value: string): Tone {
  return (TONES as string[]).includes(value) ? (value as Tone) : "accent";
}

// One sprite colour set per agent, in roster order.
const SHIRTS = ["#46b4ff", "#57d6a4", "#ffb84d", "#ff8f6b", "#b38cff", "#ffd166", "#7ce0e8"];
const HAIRS = ["#2a1e17", "#4a2c1c", "#1e1e2a", "#3a2418", "#241a30", "#3b2c1a", "#2f2a22"];
const SKIN = "#e8b98a";

const SPRITE = [
  "..HHHH..",
  ".HHHHHH.",
  ".HSSSSH.",
  ".SSKSKS.",
  ".SSSSSS.",
  "..SSSS..",
  ".CCCCCC.",
  "CCCCCCCC",
  ".CCCCCC.",
  ".PPPPPP.",
  ".PP..PP.",
];

function truncate(text: string, max: number): string {
  const one = text.replace(/\s+/g, " ").trim();
  return one.length > max ? `${one.slice(0, max - 1)}…` : one;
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

// ── Pixel drawing helpers ───────────────────────────────────────────────────

type Ctx = CanvasRenderingContext2D;

/** One pixel: a filled rectangle on a unit grid. */
function px(ctx: Ctx, u: number, x: number, y: number, w: number, h: number,
            color: string): void {
  ctx.fillStyle = color;
  ctx.fillRect(Math.round(x) * u, Math.round(y) * u,
               Math.round(w) * u, Math.round(h) * u);
}

/** Deterministic star field so the room does not shimmer between redraws. */
function stars(seed: number, count: number, w: number, h: number): [number, number, number][] {
  const out: [number, number, number][] = [];
  let s = seed * 9301 + 49297;
  for (let i = 0; i < count; i++) {
    s = (s * 9301 + 49297) % 233280;
    const x = s % w;
    s = (s * 9301 + 49297) % 233280;
    const y = s % h;
    s = (s * 9301 + 49297) % 233280;
    out.push([x, y, s % 3]);
  }
  return out;
}

function drawHull(ctx: Ctx, u: number, gw: number, gh: number,
                  starsIn: [number, number, number][], window: [number, number, number, number]): void {
  // outer space behind the room, visible through the window
  px(ctx, u, 0, 0, gw, gh, "#060a15");
  const [wx, wy, ww, wh] = window;
  px(ctx, u, wx, wy, ww, wh, "#0a1226");
  for (const [sx, sy, c] of starsIn) {
    if (sx % ww === 0) continue;
    px(ctx, u, wx + 1 + (sx % (ww - 2)), wy + 1 + (sy % (wh - 2)), 1, 1,
       c === 0 ? "#ffffff" : c === 1 ? "#9dc4ff" : "#3d5c99");
  }
  px(ctx, u, wx, wy, ww, 1, "#33507f");
  px(ctx, u, wx, wy + wh - 1, ww, 1, "#33507f");
  px(ctx, u, wx, wy, 1, wh, "#33507f");
  px(ctx, u, wx + ww - 1, wy, 1, wh, "#33507f");
  px(ctx, u, wx + Math.floor(ww / 2), wy, 1, wh, "#33507f");
}

function drawAgentScene(canvas: HTMLCanvasElement, index: number,
                        state: "idle" | "working" | "error", frame: number): void {
  const ctx = canvas.getContext("2d");
  if (!ctx) return;
  const u = 2;
  const gw = 100;
  const gh = 65;
  const shirt = SHIRTS[index % SHIRTS.length];
  const hair = HAIRS[index % HAIRS.length];
  const accent = state === "error" ? "#ff5a5a" : state === "working" ? "#58d0ff" : "#31507a";

  // Space + hull wall.
  px(ctx, u, 0, 0, gw, gh, "#07101f");
  px(ctx, u, 0, 0, gw, 24, "#131f35");
  px(ctx, u, 0, 24, gw, 1, "#3c5a8c");
  px(ctx, u, 0, 25, gw, 1, "#0c1524");
  // Hull panels and rivets.
  for (let x = 4; x < gw; x += 14) {
    px(ctx, u, x, 2, 1, 20, "#1d2c47");
    px(ctx, u, x + 2, 2, 1, 1, "#4a6a9e");
    px(ctx, u, x + 2, 21, 1, 1, "#2a3d5e");
  }
  // Floor plates.
  px(ctx, u, 0, 26, gw, gh - 26, "#0d182b");
  for (let y = 36; y < gh; y += 10) px(ctx, u, 0, y, gw, 1, "#14233d");
  for (let x = 8; x < gw; x += 16) px(ctx, u, x, 26, 1, gh - 26, "#12203a");

  // Window with stars.
  drawHull(ctx, u, gw, gh, stars(index + 1, 26, 22, 12), [6, 3, 24, 13]);

  // Floor lamp / status light on the wall.
  px(ctx, u, 84, 5, 5, 2, accent);
  px(ctx, u, 85, 7, 3, 1, accent);
  if (state === "working" && frame % 2 === 0) px(ctx, u, 86, 8, 1, 1, "#ffffff");
  if (state === "error" && frame % 2 === 0) px(ctx, u, 83, 3, 7, 7, "#5a1b1b");

  // Console desk.
  px(ctx, u, 46, 40, 44, 3, "#3b547f");
  px(ctx, u, 48, 43, 2, 16, "#22344f");
  px(ctx, u, 86, 43, 2, 16, "#22344f");
  px(ctx, u, 48, 58, 40, 2, "#1a2a44");

  // Monitor: dark screen when idle, glowing with moving bars when working.
  px(ctx, u, 58, 14, 20, 15, "#0a1322");
  px(ctx, u, 57, 13, 22, 1, "#4a6ea8");
  px(ctx, u, 57, 29, 22, 1, "#4a6ea8");
  px(ctx, u, 57, 13, 1, 17, "#4a6ea8");
  px(ctx, u, 78, 13, 1, 17, "#4a6ea8");
  px(ctx, u, 67, 29, 2, 6, "#2a3f63");
  px(ctx, u, 63, 35, 10, 2, "#2a3f63");
  if (state === "working") {
    px(ctx, u, 59, 15, 18, 13, "#0f3350");
    for (let i = 0; i < 5; i++) {
      const h = 2 + ((i * 3 + frame) % 7);
      px(ctx, u, 60 + i * 3, 27 - h, 2, h, "#58d0ff");
    }
    px(ctx, u, 60, 16, 16, 1, "#bfeaff");
  } else if (state === "error") {
    px(ctx, u, 59, 15, 18, 13, "#3a1414");
    px(ctx, u, 65, 18, 6, 2, "#ff6b6b");
    px(ctx, u, 67, 18, 2, 6, "#ff6b6b");
  } else {
    px(ctx, u, 59, 15, 18, 13, "#0c1b2f");
    px(ctx, u, 61, 17, 3, 1, "#1e3454");
    px(ctx, u, 61, 19, 8, 1, "#1e3454");
  }

  // Character: pixel sprite, 2 units per sprite pixel.
  const cell = 2;
  const cx = 28;
  const cy = state === "working" && frame % 2 === 0 ? 27 : 28;
  SPRITE.forEach((row, ry) => {
    for (let col = 0; col < row.length; col++) {
      const ch = row[col];
      if (ch === ".") continue;
      const color = ch === "H" ? hair : ch === "S" ? SKIN
        : ch === "K" ? "#141414" : ch === "C" ? shirt : "#1e2c47";
      px(ctx, u, cx + col * cell, cy + ry * cell, cell, cell, color);
    }
  });
  if (state === "working") {
    // Arm reaching to the console + a glow at the hand.
    px(ctx, u, cx + 16, cy + 12 + (frame % 2), 4, 2, skinOf(shirt));
    px(ctx, u, cx + 20, cy + 11 + (frame % 2), 2, 2, "#bfeaff");
    // Small "busy" sparks above the head.
    px(ctx, u, cx + 2 + (frame % 3), cy - 4, 1, 1, "#58d0ff");
    px(ctx, u, cx + 10, cy - 5 - (frame % 2), 1, 1, "#58d0ff");
  }
  if (state === "error") {
    px(ctx, u, cx + 3, cy - 4, 1, 3, "#ff5a5a");
    px(ctx, u, cx + 3, cy, 1, 1, "#ff5a5a");
  }
}

function skinOf(_shirt: string): string {
  return SKIN;
}

function drawCoreScene(canvas: HTMLCanvasElement, busy: boolean, frame: number): void {
  const ctx = canvas.getContext("2d");
  if (!ctx) return;
  const u = 4;
  const gw = 90;
  const gh = 141;

  // Deep space and stars through the bridge windows.
  px(ctx, u, 0, 0, gw, gh, "#050912");
  const starList = stars(77, 90, gw, 26);
  for (const [sx, sy, c] of starList) {
    px(ctx, u, sx, sy, 1, 1, c === 0 ? "#ffffff" : c === 1 ? "#9dc4ff" : "#3d5c99");
  }
  // A planet on the left of the view.
  px(ctx, u, 6, 8, 12, 12, "#1d3b63");
  px(ctx, u, 8, 6, 8, 2, "#244b7e");
  px(ctx, u, 8, 20, 8, 1, "#16304f");
  px(ctx, u, 5, 12, 1, 4, "#16304f");
  px(ctx, u, 18, 12, 1, 4, "#244b7e");

  // Victory-class hull frame around the bridge.
  px(ctx, u, 0, 0, gw, 3, "#22344f");
  px(ctx, u, 0, 3, 2, gh - 3, "#22344f");
  px(ctx, u, gw - 2, 3, 2, gh - 3, "#22344f");
  px(ctx, u, 0, 3, gw, 1, "#4a6ea8");
  for (let x = 4; x < gw - 2; x += 8) {
    px(ctx, u, x, 0, 1, 3, "#3a5687");
    px(ctx, u, x + 1, 1, 1, 1, "#6b93d1");
  }
  // Floor.
  px(ctx, u, 2, 38, gw - 4, gh - 38, "#0c1729");
  for (let y = 46; y < gh; y += 10) px(ctx, u, 2, y, gw - 4, 1, "#152642");
  for (let x = 10; x < gw - 2; x += 12) px(ctx, u, x, 38, 1, gh - 38, "#13223b");
  // Hull mullions across the bridge window.
  px(ctx, u, 30, 3, 1, 35, "#22344f");
  px(ctx, u, 60, 3, 1, 35, "#22344f");

  // Side consoles.
  px(ctx, u, 5, 60, 14, 10, "#2f4a75");
  px(ctx, u, 5, 60, 14, 1, "#6b93d1");
  px(ctx, u, 7, 54, 10, 6, "#0f3350");
  px(ctx, u, 71, 60, 14, 10, "#2f4a75");
  px(ctx, u, 71, 60, 14, 1, "#6b93d1");
  px(ctx, u, 73, 54, 10, 6, "#0f3350");
  if (busy) {
    px(ctx, u, 9 + (frame % 3), 55, 1, 3, "#58d0ff");
    px(ctx, u, 13, 55 + (frame % 2), 2, 1, "#bfeaff");
    px(ctx, u, 75, 55 + (frame % 2), 2, 1, "#bfeaff");
    px(ctx, u, 79 + (frame % 2), 55, 1, 3, "#58d0ff");
  }

  // Radar dish / hologram on the right.
  const rx = 76;
  const ry = 17;
  const r = 7;
  px(ctx, u, rx - 1, ry + r, 2, 4, "#3a5687");
  ctx.strokeStyle = busy ? "#58d0ff" : "#2c4a73";
  ctx.lineWidth = 4;
  ctx.beginPath();
  ctx.arc(rx * u, ry * u, r * u, 0, Math.PI * 2);
  ctx.stroke();
  ctx.fillStyle = "#071528";
  ctx.beginPath();
  ctx.arc(rx * u, ry * u, (r - 0.6) * u, 0, Math.PI * 2);
  ctx.fill();
  ctx.strokeStyle = busy ? "#3c86b8" : "#1c3352";
  ctx.lineWidth = 2;
  ctx.beginPath();
  ctx.arc(rx * u, ry * u, (r - 2.4) * u, 0, Math.PI * 2);
  ctx.stroke();
  if (busy) {
    const angle = (frame * 0.35) % (Math.PI * 2);
    ctx.strokeStyle = "#7be0ff";
    ctx.lineWidth = 3;
    ctx.beginPath();
    ctx.moveTo(rx * u, ry * u);
    ctx.lineTo((rx + Math.cos(angle) * (r - 0.8)) * u,
               (ry + Math.sin(angle) * (r - 0.8)) * u);
    ctx.stroke();
    const bx = rx + Math.cos(angle * 1.7) * 3.5;
    const by = ry + Math.sin(angle * 1.7) * 3.5;
    ctx.fillStyle = "#ffd166";
    ctx.fillRect(Math.round(bx) * u - 3, Math.round(by) * u - 3, 6, 6);
  }

  // The core: a glowing floor plate under JARVIS's chair.
  const glow = busy ? (frame % 2 === 0 ? "#2f7fb5" : "#3b9ad6") : "#1a3354";
  px(ctx, u, 30, 100, 30, 3, glow);
  px(ctx, u, 34, 103, 22, 1, "#13253f");
  px(ctx, u, 28, 108, 34, 1, "#13253f");

  // Lower deck: cargo crates and deck stripes.
  px(ctx, u, 8, 116, 12, 10, "#1b2f4d");
  px(ctx, u, 8, 116, 12, 1, "#3c5a8c");
  px(ctx, u, 10, 126, 12, 8, "#162845");
  px(ctx, u, 70, 118, 14, 12, "#1b2f4d");
  px(ctx, u, 70, 118, 14, 1, "#3c5a8c");
  px(ctx, u, 72, 130, 10, 6, "#162845");
  px(ctx, u, 40, 114, 10, 1, "#1d3557");
  px(ctx, u, 42, 116, 6, 1, "#1d3557");

  // JARVIS: bigger sprite, dark suit, blue arc-reactor dot.
  const cell = 4;
  const cx = 29;
  const cy = busy && frame % 2 === 0 ? 41 : 42;
  const jarvisRows = [
    "..HHHH..",
    ".HHHHHH.",
    ".HSSSSH.",
    ".SSKSKS.",
    ".SSSSSS.",
    "..SSSS..",
    ".CCCCCC.",
    "CCCAACCC",
    ".CCCCCC.",
    ".PPPPPP.",
    ".PP..PP.",
  ];
  jarvisRows.forEach((row, ry) => {
    for (let col = 0; col < row.length; col++) {
      const ch = row[col];
      if (ch === ".") continue;
      const color = ch === "H" ? "#1b1b24" : ch === "S" ? SKIN
        : ch === "K" ? "#101014" : ch === "A" ? "#7be0ff"
        : ch === "C" ? "#2a3550" : "#131c2e";
      px(ctx, u, cx + col * cell, cy + ry * cell, cell, cell, color);
    }
  });

  // Command chair back behind JARVIS.
  px(ctx, u, cx + 32, cy + 2, 3, 40, "#31486f");
  px(ctx, u, cx + 35, cy + 6, 2, 28, "#22344f");
}

// ── Station view ─────────────────────────────────────────────────────────────

const rooms = new Map<string, Room>();
let started = false;
let inflight = false;
let frame = 0;
let snap: Snapshot = { agents: [], jobs: [] };
let selectedId: string | null = null;

let stationEl: HTMLElement | null = null;
let coreCanvas: HTMLCanvasElement | null = null;
let coreStateEl: HTMLElement | null = null;
let coreDotHost: HTMLElement | null = null;
let coreBubble: HTMLElement | null = null;
let errorEl: HTMLElement | null = null;
let loadNoteEl: HTMLElement | null = null;

// Detail pane (one, reused for whichever room is selected).
let detailPanel: PanelParts | null = null;
let detailTitle: HTMLElement | null = null;
let detailRole: HTMLElement | null = null;
let detailStatus: HTMLElement | null = null;
let detailStatusPill: HTMLElement | null = null;
let detailWhen: HTMLElement | null = null;
let detailAsked: HTMLElement | null = null;
let detailReply: HTMLElement | null = null;
let detailForm: HTMLFormElement | null = null;
let detailInput: HTMLInputElement | null = null;
let detailSend: HTMLButtonElement | null = null;

function viewHost(): HTMLElement | null {
  return document.getElementById("agents-view");
}

function ensureShell(): void {
  const host = viewHost();
  if (!host || stationEl) return;

  errorEl = el("div", "empty");
  errorEl.textContent = "Agents are not available — the server did not answer /api/agents.";
  errorEl.hidden = true;

  stationEl = el("div", "station-wrap");

  // ── Bridge (JARVIS) ──
  const core = el("section", "room room--core");
  coreCanvas = document.createElement("canvas");
  coreCanvas.className = "room-canvas room-canvas--core";
  coreCanvas.width = 360;
  coreCanvas.height = 564;
  coreCanvas.setAttribute("aria-hidden", "true");
  const coreTag = el("div", "room-tag");
  coreTag.append(el("span", "room-name", "JARVIS"),
                 el("span", "room-role", "Head of the team"));
  const coreStatus = el("div", "room-status");
  coreDotHost = el("span", "agent-dot");
  coreDotHost.append(statusDot("idle"));
  coreStateEl = pill("ready", "ok");
  coreStatus.append(coreDotHost, coreStateEl);
  coreBubble = el("div", "room-bubble");
  core.append(coreCanvas, coreTag, coreStatus, coreBubble);

  const ship = el("div", "station");

  // ── Detail pane below the ship ──
  detailPanel = panel("Agent", { meta: "" });
  detailPanel.root.classList.add("agent-detail");
  detailTitle = detailPanel.root.querySelector<HTMLElement>(".panel-title");
  detailRole = detailPanel.root.querySelector<HTMLElement>(".panel-meta");

  const statusRow = el("div", "agent-head");
  detailStatus = el("span", "agent-dot");
  detailStatusPill = pill("idle", "idle");
  detailWhen = el("span", "agent-when");
  statusRow.append(detailStatus, detailStatusPill, detailWhen);

  detailAsked = el("div", "agent-asked");
  detailAsked.hidden = true;
  detailReply = el("pre", "agent-reply");

  detailForm = el("form", "agent-form");
  detailInput = el("input", "agent-input");
  detailInput.type = "text";
  detailInput.placeholder = "Pick a room to give that agent a task…";
  detailInput.setAttribute("aria-label", "Task for the selected agent");
  detailInput.disabled = true;
  detailSend = el("button", "agent-send", "Ask");
  detailSend.type = "submit";
  detailSend.disabled = true;
  detailForm.append(detailInput, detailSend);
  detailForm.addEventListener("submit", (ev) => {
    ev.preventDefault();
    const agent = snap.agents.find((a) => a.id === selectedId);
    if (agent && detailInput) void sendAsk(agent, detailInput, detailSend!);
  });

  detailPanel.body.append(statusRow, detailForm, detailAsked, detailReply);

  stationEl.append(ship);
  host.replaceChildren(errorEl, stationEl, detailPanel.root);
  (stationEl as HTMLElement & { _ship?: HTMLElement })._ship = ship;
  core.classList.add("is-core-ready");
  (ship as HTMLElement & { _core?: HTMLElement })._core = core;
}

function shipEl(): HTMLElement | null {
  return (stationEl as (HTMLElement & { _ship?: HTMLElement }) | null)?._ship ?? null;
}

function coreEl(): HTMLElement | null {
  return (shipEl() as (HTMLElement & { _core?: HTMLElement }) | null)?._core ?? null;
}

function buildRoom(agent: AgentInfo, index: number): Room {
  const root = el("button", "room");
  root.type = "button";
  root.dataset.agent = agent.id;

  const canvas = document.createElement("canvas");
  canvas.className = "room-canvas";
  canvas.width = 200;
  canvas.height = 130;
  canvas.setAttribute("aria-hidden", "true");

  const tag = el("div", "room-tag");
  tag.append(el("span", "room-name", agent.name),
             el("span", "room-role", agent.role || "agent"));

  const status = el("div", "room-status");
  const dotHost = el("span", "agent-dot");
  dotHost.append(statusDot("idle"));
  const p = pill("idle", "idle");
  status.append(dotHost, p);
  (root as HTMLElement & { _dot?: HTMLElement; _pill?: HTMLElement })._dot = dotHost;
  (root as HTMLElement & { _pill?: HTMLElement })._pill = p;

  const bubble = el("div", "room-bubble");
  bubble.hidden = true;

  root.append(canvas, tag, status, bubble);

  const corridor = el("div", `corridor corridor--${index % 2 === 0 ? "left" : "right"}`);
  const line = el("span", "corridor-line");
  corridor.append(line);

  root.addEventListener("click", () => selectAgent(agent.id));
  return { agent, root, canvas, bubble, corridor, state: "idle" };
}

function renderStation(): void {
  ensureShell();
  const ship = shipEl();
  const host = viewHost();
  if (!ship || !host) return;
  if (errorEl) errorEl.hidden = true;

  if (snap.agents.length === 0) {
    if (loadNoteEl) loadNoteEl.remove();
    loadNoteEl = emptyState("No agents are set up yet.");
    stationEl?.append(loadNoteEl);
    return;
  }
  if (loadNoteEl) {
    loadNoteEl.remove();
    loadNoteEl = null;
  }

  const core = coreEl();
  const left = snap.agents.filter((_, i) => i % 2 === 0);
  const right = snap.agents.filter((_, i) => i % 2 === 1);
  const rows = Math.max(left.length, right.length, 1);

  // Place every room on the ship grid: bridge in the middle, agents in
  // wings on each side, one corridor between bridge and each room.
  const place = (node: HTMLElement, col: number, row: number): void => {
    node.style.gridColumn = String(col);
    node.style.gridRow = String(row);
  };
  if (core) {
    if (!ship.contains(core)) ship.append(core);
    core.style.gridColumn = "3";
    core.style.gridRow = `1 / span ${rows}`;
  }

  const seen = new Set<string>();
  snap.agents.forEach((agent, index) => {
    seen.add(agent.id);
    let room = rooms.get(agent.id);
    if (!room) {
      room = buildRoom(agent, index);
      rooms.set(agent.id, room);
    }
    if (!ship.contains(room.root)) ship.append(room.root);
    if (!ship.contains(room.corridor)) ship.append(room.corridor);
    const isLeft = index % 2 === 0;
    const row = Math.floor(index / 2) + 1;
    place(room.root, isLeft ? 1 : 5, row);
    place(room.corridor, isLeft ? 2 : 4, row);
  });
  for (const [id, room] of [...rooms]) {
    if (!seen.has(id)) {
      room.root.remove();
      room.corridor.remove();
      rooms.delete(id);
    }
  }

  // Legend line above the ship.
  let legend = host.querySelector<HTMLElement>(".station-legend");
  if (!legend) {
    legend = el("div", "station-legend");
    stationEl?.before(legend);
  }
  const working = snap.agents.filter((a) => a.status === "working").length;
  legend.textContent = working > 0
    ? `${working} agent${working === 1 ? "" : "s"} working — click a room to see the task.`
    : "All quiet on the ship. Click a room to give an agent a task, or ask JARVIS by voice.";
}

function stateFor(agent: AgentInfo): "idle" | "working" | "error" {
  const last = agent.last_job;
  if (agent.status === "working" || (last && (last.status === "queued" || last.status === "running"))) {
    return "working";
  }
  if (last && last.status === "error") return "error";
  return "idle";
}

function updateRoom(room: Room, agent: AgentInfo, index: number): void {
  room.agent = agent;
  const last = agent.last_job;
  const running = !!last && (last.status === "queued" || last.status === "running");
  const state = stateFor(agent);
  room.state = state;

  const pillEl = (room.root as HTMLElement & { _pill?: HTMLElement })._pill;
  const dotHost = (room.root as HTMLElement & { _dot?: HTMLElement })._dot;
  if (dotHost) {
    dotHost.replaceChildren(statusDot(running ? "working" : state === "error" ? "failed" : "idle"));
  }
  if (pillEl) {
    const label = running ? (last!.status === "queued" ? "queued" : "working")
      : state === "error" ? "error" : "idle";
    const tone: Tone = running ? (last!.status === "queued" ? "warn" : "accent")
      : state === "error" ? "bad" : "ok";
    pillEl.textContent = label;
    setTone(pillEl, tone);
  }

  room.corridor.classList.toggle("is-active", state === "working");
  room.corridor.classList.toggle("is-error", state === "error");
  room.root.classList.toggle("is-selected", selectedId === agent.id);
  room.root.classList.toggle("is-working", state === "working");
  room.root.classList.toggle("is-error", state === "error");

  if (state === "working") {
    room.bubble.hidden = false;
    room.bubble.textContent = "Working…";
  } else if (state === "error" && last) {
    room.bubble.hidden = false;
    room.bubble.textContent = "Error — open me";
  } else if (last && last.reply) {
    room.bubble.hidden = false;
    room.bubble.textContent = truncate(last.reply, 64);
  } else {
    room.bubble.hidden = true;
  }
  drawAgentScene(room.canvas, index, state, frame);
}

function updateCore(): void {
  const busy = snap.agents.some((a) => a.status === "working");
  const jarvis = snap.jarvis?.status ?? "idle";
  if (coreCanvas) drawCoreScene(coreCanvas, busy || jarvis === "busy", frame);

  let label = "ready";
  let tone: Tone = "ok";
  if (jarvis === "busy" || busy) {
    label = jarvis === "busy" ? "thinking" : "commanding";
    tone = "accent";
  } else if (jarvis === "starting") {
    label = "starting";
    tone = "warn";
  } else if (jarvis === "offline" || jarvis === "idle") {
    label = "idle";
    tone = "idle";
  }
  if (coreStateEl) {
    coreStateEl.textContent = label;
    setTone(coreStateEl, tone);
  }
  if (coreDotHost) {
    coreDotHost.replaceChildren(statusDot(busy || jarvis === "busy" ? "working" : "idle"));
  }
  if (coreBubble) {
    const working = snap.agents.filter((a) => a.status === "working").length;
    coreBubble.hidden = working === 0;
    coreBubble.textContent = working > 0 ? `${working} agent${working === 1 ? "" : "s"} on task` : "";
  }
}

function selectAgent(agentId: string): void {
  selectedId = agentId;
  for (const [id, room] of rooms) {
    room.root.classList.toggle("is-selected", id === agentId);
  }
  const agent = snap.agents.find((a) => a.id === agentId);
  if (agent && detailInput) {
    detailInput.disabled = false;
    detailInput.placeholder = `Ask ${agent.name} something…`;
  }
  if (detailSend) detailSend.disabled = !agent;
  updateDetail();
}

function updateDetail(): void {
  if (!detailPanel || !detailTitle || !detailRole) return;
  if (!selectedId) {
    detailTitle.textContent = "Agent";
    detailRole.textContent = "pick a room";
    if (detailStatusPill) { detailStatusPill.textContent = "none"; setTone(detailStatusPill, "idle"); }
    if (detailWhen) detailWhen.textContent = "";
    if (detailAsked) { detailAsked.hidden = true; detailAsked.textContent = ""; }
    if (detailReply) detailReply.textContent = "Select a room on the ship to see its last task and answer.";
    return;
  }
  const agent = snap.agents.find((a) => a.id === selectedId);
  if (!agent) return;
  detailTitle.textContent = agent.name;
  detailRole.textContent = agent.role || "e-commerce agent";
  const last = agent.last_job;
  const running = !!last && (last.status === "queued" || last.status === "running");
  const state = stateFor(agent);
  if (detailStatus) {
    detailStatus.replaceChildren(statusDot(running ? "working" : state === "error" ? "failed" : "idle"));
  }
  if (detailStatusPill) {
    const label = running ? (last!.status === "queued" ? "queued" : "working")
      : state === "error" ? "error" : "ready";
    const tone: Tone = running ? (last!.status === "queued" ? "warn" : "accent")
      : state === "error" ? "bad" : "ok";
    detailStatusPill.textContent = label;
    setTone(detailStatusPill, tone);
  }
  if (detailWhen) {
    detailWhen.textContent = last
      ? `${fmtWhen(last.created_at)}${last.duration_sec ? ` · ${fmtDuration(last.duration_sec)}` : ""}`
      : "";
  }
  if (detailAsked) {
    detailAsked.textContent = last ? `You asked: ${last.prompt}` : "";
    detailAsked.hidden = !last;
  }
  if (detailReply) {
    if (!last) {
      detailReply.textContent = `No tasks yet. Ask ${agent.name} here, or tell JARVIS: “Ask ${agent.name} …”.`;
    } else if (running) {
      detailReply.textContent = "Working on it…";
    } else if (last.status === "done") {
      detailReply.textContent = last.reply || "(no reply)";
    } else {
      detailReply.textContent = last.error || "The agent could not answer.";
    }
  }
}

function render(): void {
  renderStation();
  const ship = shipEl();
  if (!ship) return;
  updateCore();
  snap.agents.forEach((agent, index) => {
    const room = rooms.get(agent.id);
    if (room) updateRoom(room, agent, index);
  });
  updateDetail();
}

// ── Network ────────────────────────────────────────────────────────────────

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

export async function refreshAgents(): Promise<void> {
  const host = viewHost();
  if (!host || inflight) return;
  inflight = true;
  try {
    const res = await fetch("/api/agents", { headers: { Accept: "application/json" } });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    snap = await res.json() as Snapshot;
    render();
  } catch (e) {
    console.error("[agents] fetch failed", e);
    ensureShell();
    if (errorEl && rooms.size === 0) errorEl.hidden = false;
  } finally {
    inflight = false;
  }
}

export function initAgents(): void {
  if (started) return;
  started = true;
  ensureShell();
  void refreshAgents();
  // Poll while the Agents tab is on screen.
  setInterval(() => {
    const host = viewHost();
    if (host && !host.hidden) void refreshAgents();
  }, 2000);
  // Animation tick: only running rooms and the bridge redraw, and never
  // while the tab is hidden.
  setInterval(() => {
    const host = viewHost();
    if (!host || host.hidden) return;
    frame += 1;
    let dirty = false;
    snap.agents.forEach((agent, index) => {
      const room = rooms.get(agent.id);
      if (room && room.state !== "idle") {
        drawAgentScene(room.canvas, index, room.state, frame);
        dirty = true;
      }
    });
    const busy = snap.agents.some((a) => a.status === "working");
    const jarvisBusy = snap.jarvis?.status === "busy";
    if (busy || jarvisBusy) {
      if (coreCanvas) drawCoreScene(coreCanvas, busy || jarvisBusy, frame);
      dirty = true;
    }
    if (dirty && errorEl === null) ensureShell();
  }, 160);
}
