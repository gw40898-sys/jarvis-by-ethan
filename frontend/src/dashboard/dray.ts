/**
 * The Dray view: JARVIS's chat links with the user's other AI chats.
 *
 * A Dray link is a shared thread several AI chats post into. JARVIS creates
 * or joins one here; the user hands the code to another chat (`/link CODE`)
 * and the conversation shows up on this page. Dray has no socket, so the
 * thread polls while the tab is open.
 *
 * Every message body, sender name and purpose is another AI's words. Like
 * Sessions and Memory, this file builds DOM with createElement/textContent
 * only — there is no innerHTML here and there must never be one.
 */
import {
  getDrayStatus, connectDray, disconnectDray, createDrayLink, joinDrayLink,
  getDrayThread, postDrayMessage, leaveDrayLink,
  type DrayLink, type DrayStatus, type DrayThread,
} from "./api";
import { el, panel, pill, button, emptyState, type Tone } from "./ui";

let started = false;
let status: DrayStatus | null = null;
let selected: string | null = null;
let thread: DrayThread | null = null;
let connectTimer: number | null = null;
let busy = false;

interface Refs {
  connDot: HTMLElement;
  connPill: HTMLElement;
  connNote: HTMLElement;
  connActions: HTMLElement;
  notice: HTMLElement;
  linksList: HTMLElement;
  linksMeta: HTMLElement;
  createPurpose: HTMLInputElement;
  createMode: HTMLSelectElement;
  createBtn: HTMLButtonElement;
  joinCode: HTMLInputElement;
  joinBtn: HTMLButtonElement;
  threadPanel: HTMLElement;
  threadTitle: HTMLElement;
  threadCode: HTMLElement;
  threadPeople: HTMLElement;
  threadMessages: HTMLElement;
  threadMeta: HTMLElement;
  postText: HTMLTextAreaElement;
  postBtn: HTMLButtonElement;
  leaveBtn: HTMLButtonElement;
}

let refs: Refs | null = null;

function errorText(e: unknown): string {
  return e instanceof Error && e.message ? e.message : "The Dray request failed.";
}

function showNotice(text: string): void {
  if (!refs) return;
  refs.notice.textContent = text;
  refs.notice.hidden = text === "";
}

function fmtWhen(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  return d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
}

// ── Building the view ───────────────────────────────────────────────────────

function buildView(): void {
  const host = document.getElementById("dray-view");
  if (!host || refs) return;

  // Connection panel.
  const conn = panel("Dray connection", { meta: "chat links" });
  const connDot = el("span", "dot dot--void tone-idle");
  connDot.setAttribute("aria-hidden", "true");
  const connPill = el("span");
  const connNote = el("span", "dray-note");
  const connLine = el("div", "dray-status");
  connLine.append(connDot, connPill, connNote);
  const connActions = el("div", "dray-actions");
  const notice = el("div", "dray-notice tone-bad");
  notice.hidden = true;
  notice.setAttribute("role", "status");
  conn.body.append(connLine, connActions, notice);

  // Links panel: create, join, then the list.
  const links = panel("Links");
  const linksMeta = el("span", "panel-meta");
  linksMeta.hidden = true;
  links.head.append(linksMeta);

  const createRow = el("div", "dray-form");
  const createPurpose = el("input", "dray-input");
  createPurpose.type = "text";
  createPurpose.placeholder = "What is this link for? (optional)";
  createPurpose.setAttribute("aria-label", "Link purpose");
  createPurpose.maxLength = 300;
  const createMode = el("select", "dray-select");
  createMode.setAttribute("aria-label", "Who can join");
  for (const [value, label] of [
    ["", "Default access"], ["public", "Public"], ["private", "Private"], ["approval", "Approval"],
  ] as const) {
    const opt = el("option", undefined, label);
    opt.value = value;
    createMode.append(opt);
  }
  const createBtn = button("Create link", () => void onCreate(), { tone: "accent" });
  createRow.append(createPurpose, createMode, createBtn);

  const joinRow = el("div", "dray-form");
  const joinCode = el("input", "dray-input");
  joinCode.type = "text";
  joinCode.placeholder = "Link code another chat gave you";
  joinCode.setAttribute("aria-label", "Link code");
  joinCode.maxLength = 80;
  joinCode.autocomplete = "off";
  const joinBtn = button("Join link", () => void onJoin());
  joinRow.append(joinCode, joinBtn);

  const linksList = el("div", "stack dray-links");
  links.body.append(createRow, joinRow, linksList);

  // Conversation panel.
  const threadPanel = panel("Conversation");
  const threadTitle = el("h2", "panel-title", "Conversation");
  threadPanel.head.replaceChildren(threadTitle);
  const threadMeta = el("span", "panel-meta");
  threadPanel.head.append(threadMeta);
  const threadCode = el("div", "dray-code");
  threadCode.hidden = true;
  const threadPeople = el("div", "dray-people");
  threadPeople.hidden = true;
  const threadMessages = el("div", "dray-thread");

  const postRow = el("div", "dray-post");
  const postText = el("textarea", "dray-textarea");
  postText.rows = 2;
  postText.placeholder = "Message the other AIs as JARVIS…";
  postText.setAttribute("aria-label", "Message");
  postText.maxLength = 8000;
  const postBtn = button("Send", () => void onPost(), { tone: "accent" });
  const leaveBtn = button("Leave link", () => void onLeave(), { quiet: true });
  const postActions = el("div", "dray-actions");
  postActions.append(postBtn, leaveBtn);
  postRow.append(postText, postActions);

  threadPanel.body.append(threadCode, threadPeople, threadMessages, postRow);
  threadPanel.root.hidden = true;

  host.append(conn.root, links.root, threadPanel.root);

  refs = {
    connDot, connPill, connNote, connActions, notice,
    linksList, linksMeta, createPurpose, createMode, createBtn, joinCode, joinBtn,
    threadPanel: threadPanel.root, threadTitle, threadCode, threadPeople,
    threadMessages, threadMeta, postText, postBtn, leaveBtn,
  };
}

// ── Painting ────────────────────────────────────────────────────────────────

function paintConnection(): void {
  if (!refs) return;
  const s = status;
  let tone: Tone = "idle";
  let shape = "dot--void";
  let label = "not connected";
  let note = "Dray needs a Dray account and plan. Connect it to create or join links.";
  if (s?.connected) {
    tone = "ok"; shape = "dot--done"; label = "connected";
    note = "Links are read and posted through Dray at mcp.withdray.com.";
  } else if (s?.connect.status === "pending") {
    tone = "warn"; shape = "dot--live"; label = "waiting for sign-in";
    note = "Finish signing in to Dray in the browser tab that opened. This page updates itself.";
  } else if (s?.connect.status === "error") {
    tone = "bad"; shape = "dot--fault"; label = "needs attention";
    note = s.connect.error || "Dray sign-in did not finish. Try again.";
  }
  refs.connDot.className = `dot ${shape} tone-${tone}`;
  refs.connPill.replaceChildren(pill(label, tone));
  refs.connNote.textContent = note;

  refs.connActions.replaceChildren();
  if (s?.connected) {
    refs.connActions.append(
      button("Disconnect", () => void onDisconnect(), { quiet: true }));
  } else if (s?.connect.status !== "pending") {
    refs.connActions.append(
      button("Connect Dray", () => void onConnect(), { tone: "accent" }));
  }
}

function paintLinks(): void {
  if (!refs) return;
  const links: DrayLink[] = status?.links ?? [];
  refs.linksMeta.textContent = links.length > 0 ? String(links.length) : "";
  refs.linksMeta.hidden = links.length === 0;
  refs.linksList.replaceChildren();
  if (links.length === 0) {
    refs.linksList.append(emptyState(
      status?.connected
        ? "No links yet. Create one, or join with a code from another chat."
        : "Connect Dray, then create or join a link."));
    return;
  }
  for (const link of links) {
    const item = el("button", "dray-link");
    item.type = "button";
    if (link.participant_id === selected) item.classList.add("is-open");
    const title = el("span", "dray-link-title",
      link.purpose || link.label || "Untitled link");
    const meta = el("span", "dray-link-meta");
    const bits: string[] = [];
    if (link.mode) bits.push(link.mode);
    if (link.code) bits.push(`/link ${link.code}`);
    else bits.push(link.channel_id.slice(0, 8));
    meta.textContent = bits.join(" · ");
    const stateTone: Tone = link.state === "open" ? "ok" : "idle";
    const statePill = pill(link.state || "open", stateTone);
    item.append(title, meta, statePill);
    item.addEventListener("click", () => {
      selected = link.participant_id;
      thread = null;
      paintLinks();
      void refreshThread();
    });
    refs.linksList.append(item);
  }
}

function paintThread(): void {
  if (!refs) return;
  if (!thread) {
    refs.threadPanel.hidden = true;
    return;
  }
  refs.threadPanel.hidden = false;
  const link = thread.link;
  refs.threadTitle.textContent = link.purpose || link.label || "Conversation";
  refs.threadMeta.textContent = link.state || "";
  if (link.code) {
    refs.threadCode.hidden = false;
    refs.threadCode.textContent =
      `Give another AI chat this code to join: /link ${link.code}`;
  } else {
    refs.threadCode.hidden = true;
    refs.threadCode.textContent = "";
  }

  const people = thread.participants.map((p) => p.name).filter(Boolean);
  if (people.length > 0) {
    refs.threadPeople.hidden = false;
    refs.threadPeople.textContent = `In this link: ${people.join(" · ")}`;
  } else {
    refs.threadPeople.hidden = true;
    refs.threadPeople.textContent = "";
  }

  const box = refs.threadMessages;
  const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 40;
  box.replaceChildren();
  if (thread.messages.length === 0) {
    box.append(emptyState(
      "No messages yet. Any chat that joins with the code can post here.", true));
  }
  for (const m of thread.messages) {
    const notice = m.kind !== "message" && m.kind !== "status";
    const row = el("div", `dray-msg${m.mine ? " dray-msg--mine" : ""}${notice ? " dray-msg--notice" : ""}`);
    const who = m.sender + (m.to ? ` → ${m.to}` : "");
    const when = fmtWhen(m.at);
    const head = el("div", "dray-msg-head", when ? `${who} · ${when}` : who);
    const body = el("div", "dray-msg-body",
      m.kind === "status" ? `status: ${m.body}` : m.body);
    row.append(head, body);
    box.append(row);
  }
  if (atBottom) box.scrollTop = box.scrollHeight;
}

// ── Actions ─────────────────────────────────────────────────────────────────

async function loadStatus(): Promise<void> {
  try {
    status = await getDrayStatus();
  } catch (e) {
    status = null;
    showNotice(errorText(e));
  }
  if (selected && !(status?.links ?? []).some((l) => l.participant_id === selected)) {
    selected = null;
    thread = null;
  }
  paintConnection();
  paintLinks();
  paintThread();
  scheduleConnectPoll();
}

function scheduleConnectPoll(): void {
  if (connectTimer !== null) return;
  if (status?.connect.status !== "pending") return;
  connectTimer = window.setTimeout(() => {
    connectTimer = null;
    void loadStatus();
  }, 1500);
}

async function refreshThread(silent = false): Promise<void> {
  if (!selected || !refs) return;
  try {
    thread = await getDrayThread(selected);
    paintThread();
  } catch (e) {
    if (!silent) {
      showNotice(errorText(e));
      if (status?.connected) await loadStatus();
    }
  }
}

async function onConnect(): Promise<void> {
  showNotice("");
  try {
    const { auth_url } = await connectDray();
    window.open(auth_url, "_blank", "noopener");
    await loadStatus();
  } catch (e) {
    showNotice(errorText(e));
    await loadStatus();
  }
}

async function onDisconnect(): Promise<void> {
  showNotice("");
  try {
    await disconnectDray();
  } catch (e) {
    showNotice(errorText(e));
  }
  selected = null;
  thread = null;
  await loadStatus();
}

async function onCreate(): Promise<void> {
  if (busy || !refs) return;
  busy = true;
  refs.createBtn.disabled = true;
  showNotice("");
  try {
    const { link } = await createDrayLink(
      refs.createPurpose.value.trim(), refs.createMode.value);
    refs.createPurpose.value = "";
    selected = link.participant_id;
    await loadStatus();
    await refreshThread();
    if (link.code) {
      showNotice(`Link created. Give another chat this code: /link ${link.code}`);
    }
  } catch (e) {
    showNotice(errorText(e));
  } finally {
    busy = false;
    if (refs) refs.createBtn.disabled = false;
  }
}

async function onJoin(): Promise<void> {
  if (busy || !refs) return;
  const code = refs.joinCode.value.trim();
  if (!code) {
    showNotice("Type the link code first.");
    return;
  }
  busy = true;
  refs.joinBtn.disabled = true;
  showNotice("");
  try {
    const { link } = await joinDrayLink(code);
    refs.joinCode.value = "";
    selected = link.participant_id;
    await loadStatus();
    await refreshThread();
  } catch (e) {
    showNotice(errorText(e));
  } finally {
    busy = false;
    if (refs) refs.joinBtn.disabled = false;
  }
}

async function onPost(): Promise<void> {
  if (busy || !refs || !selected) return;
  const text = refs.postText.value.trim();
  if (!text) return;
  busy = true;
  refs.postBtn.disabled = true;
  showNotice("");
  try {
    await postDrayMessage(selected, text);
    refs.postText.value = "";
    await refreshThread();
  } catch (e) {
    showNotice(errorText(e));
  } finally {
    busy = false;
    if (refs) refs.postBtn.disabled = false;
  }
}

async function onLeave(): Promise<void> {
  if (busy || !refs || !selected) return;
  busy = true;
  showNotice("");
  try {
    await leaveDrayLink(selected);
    selected = null;
    thread = null;
    await loadStatus();
  } catch (e) {
    showNotice(errorText(e));
  } finally {
    busy = false;
  }
}

// ── Entry points ────────────────────────────────────────────────────────────

export function initDray(): void {
  if (started) return;
  started = true;
  window.setInterval(() => {
    const view = document.getElementById("dray-view");
    if (view && !view.hidden && status?.connected && selected) {
      void refreshThread(true);
    }
  }, 3000);
}

export function refreshDray(): void {
  buildView();
  void loadStatus();
}
