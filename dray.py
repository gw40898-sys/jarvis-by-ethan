"""Dray chat links, so JARVIS and the user's other AI chats can talk.

Dray (https://withdray.com) keeps a "link": a shared thread several AI chats
post into and read from. The other chats join with ``/link CODE``; JARVIS
joins from the dashboard. Dray exposes links on its MCP server
(``https://mcp.withdray.com/mcp``) behind OAuth, so this module is the small
OAuth + Streamable-HTTP MCP client the dashboard needs.

Deliberately small and dependency-free beyond httpx (already a requirement):
no new packages, no background polling, no acting on a message's behalf.
Everything a link returns is another AI's words and is treated as untrusted
text by the caller.

Tokens live in ``<data>/dray.json`` at mode 0600 and never leave this machine
except as the Bearer header to Dray itself. Nothing here logs a token.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import secrets
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

import data_paths

log = logging.getLogger("jarvis.dray")

MCP_URL = "https://mcp.withdray.com/mcp"
CLIENT_NAME = "JARVIS"
SCOPE = "dray:read dray:write"
PROTOCOL_VERSION = "2025-06-18"
TIMEOUT = 20.0
CONNECT_TTL = 600.0
MAX_MESSAGE_CHARS = 8000
MAX_MESSAGES = 200

# The names the dashboard uses -> names Dray's tool schema may actually use.
_ALIASES: dict[str, tuple[str, ...]] = {
    "purpose": ("purpose", "title", "name", "topic"),
    "mode": ("mode", "access", "visibility"),
    "code": ("code", "link_code", "invite_code"),
    "participant_id": ("participant_id", "participantId"),
    "message": ("message", "text", "body", "content"),
    "to": ("to", "recipient", "to_participant_id"),
    "new_link": ("new_link", "newLink"),
    "conversation_id": ("conversation_id", "conversationId"),
}


class DrayError(Exception):
    """Something went wrong that the user can read as one sentence."""


class DrayNotConnected(DrayError):
    """No Dray sign-in is stored yet."""


class DrayAuthError(DrayError):
    """The Dray sign-in expired or was revoked."""


def _http_request(method: str, url: str, *, headers: Optional[dict] = None,
                  params: Optional[dict] = None, payload: Any = None,
                  form: Optional[dict] = None,
                  timeout: float = TIMEOUT) -> httpx.Response:
    with httpx.Client(timeout=timeout, follow_redirects=False) as client:
        return client.request(method, url, headers=headers, params=params,
                              json=payload, data=form)


def _header(resp, name: str) -> str:
    try:
        return str(resp.headers.get(name) or "")
    except Exception:
        return ""


def _loads(resp) -> Any:
    try:
        return json.loads(resp.text)
    except (ValueError, TypeError):
        return None


def _first(value: Any) -> str:
    if isinstance(value, list):
        value = value[0] if value else ""
    return str(value or "")


def _clean(value: Any, limit: int = 400) -> str:
    text = str(value if value is not None else "")
    text = "".join(ch for ch in text if ch in "\n\t" or ord(ch) >= 32)
    return text[:limit]


class DrayManager:
    """One Dray connection: OAuth tokens, MCP calls and the links we joined."""

    def __init__(self, state_path: Optional[Path] = None,
                 request: Optional[Callable[..., Any]] = None,
                 mcp_url: str = MCP_URL,
                 clock: Callable[[], float] = time.time):
        self._state_path = state_path
        self._request = request or _http_request
        self._mcp_url = mcp_url
        self._clock = clock
        self._lock = threading.RLock()
        self._connect: Optional[dict] = None
        self._callback_server: Optional[ThreadingHTTPServer] = None
        self._callback_thread: Optional[threading.Thread] = None
        self._mcp_session: str = ""
        self._session_token: str = ""
        self._tools: Optional[dict] = None

    # ── state file ──────────────────────────────────────────────────────────

    def _path(self) -> Path:
        return self._state_path or data_paths.dray_state_path()

    def _read(self) -> dict:
        try:
            body = json.loads(self._path().read_text())
        except (OSError, ValueError):
            return {}
        return body if isinstance(body, dict) else {}

    def _write(self, state: dict) -> None:
        path = self._path()
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".dray-")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w") as fh:
                json.dump(state, fh, indent=2)
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    # ── status ──────────────────────────────────────────────────────────────

    def status(self) -> dict:
        with self._lock:
            state = self._read()
            tokens = state.get("tokens") or {}
            conn = self._connect or {}
            links = state.get("links") if isinstance(state.get("links"), list) else []
            connect = {"status": "idle", "error": ""}
            if tokens.get("access_token"):
                connect = {"status": "connected", "error": ""}
            elif state.get("needs_reconnect"):
                connect = {
                    "status": "error",
                    "error": "Your Dray sign-in ended. Connect Dray again.",
                }
            elif conn.get("status") == "pending":
                connect = {"status": "pending", "error": ""}
            elif conn.get("status") == "error":
                connect = {"status": "error", "error": _clean(conn.get("error"), 300)}
            return {
                "connected": bool(tokens.get("access_token")),
                "needs_reconnect": bool(state.get("needs_reconnect")),
                "links": [_public_link(link) for link in links if isinstance(link, dict)],
                "connect": connect,
            }

    # ── OAuth: discovery, registration, callback, tokens ────────────────────

    def _discover(self) -> dict:
        parts = urlsplit(self._mcp_url)
        origin = f"{parts.scheme}://{parts.netloc}"
        resource_meta_url = (f"{origin}/.well-known/oauth-protected-resource"
                             f"{parts.path or ''}")
        try:
            resp = self._request("GET", resource_meta_url)
        except Exception as e:
            raise DrayError(f"I could not reach Dray ({_clean(e, 120)}).")
        meta = _loads(resp) if resp.status_code == 200 else None
        if not isinstance(meta, dict):
            raise DrayError("Dray did not describe how to sign in. Try again in a moment.")
        servers = meta.get("authorization_servers") or []
        issuer = str(servers[0]).rstrip("/") if servers else origin
        try:
            resp = self._request(
                "GET", f"{issuer}/.well-known/oauth-authorization-server")
        except Exception as e:
            raise DrayError(f"I could not reach Dray's sign-in page ({_clean(e, 120)}).")
        auth = _loads(resp) if resp.status_code == 200 else None
        if not isinstance(auth, dict) or not auth.get("authorization_endpoint") \
                or not auth.get("token_endpoint"):
            raise DrayError("Dray's sign-in description was incomplete. Try again later.")
        return {
            "resource": str(meta.get("resource") or self._mcp_url),
            "issuer": issuer,
            "authorization_endpoint": str(auth["authorization_endpoint"]),
            "token_endpoint": str(auth["token_endpoint"]),
            "registration_endpoint": str(auth.get("registration_endpoint") or ""),
            "revocation_endpoint": str(auth.get("revocation_endpoint") or ""),
        }

    def _register(self, meta: dict, redirect_uri: str) -> str:
        endpoint = meta.get("registration_endpoint")
        if not endpoint:
            raise DrayError("Dray does not offer app sign-up, so JARVIS cannot connect.")
        try:
            resp = self._request("POST", endpoint, payload={
                "client_name": CLIENT_NAME,
                "redirect_uris": [redirect_uri],
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "token_endpoint_auth_method": "none",
                "scope": SCOPE,
            })
        except Exception as e:
            raise DrayError(f"I could not register with Dray ({_clean(e, 120)}).")
        body = _loads(resp)
        client_id = str((body or {}).get("client_id") or "") \
            if isinstance(body, dict) else ""
        if resp.status_code not in (200, 201) or not client_id:
            raise DrayError("Dray refused the sign-in request. Try again later.")
        return client_id

    def start_connect(self) -> dict:
        """Begin the browser sign-in. Returns the page to open."""
        with self._lock:
            now = self._clock()
            if (self._connect and self._connect.get("status") == "pending"
                    and now - self._connect.get("started_at", 0) < CONNECT_TTL):
                return {"auth_url": self._connect["auth_url"]}
            meta = self._discover()
            port = self._start_callback_server()
            redirect_uri = f"http://127.0.0.1:{port}/callback"
            client_id = self._register(meta, redirect_uri)
            verifier = secrets.token_urlsafe(64)
            challenge = base64.urlsafe_b64encode(
                hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode()
            state_value = secrets.token_urlsafe(24)
            params = {
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "scope": SCOPE,
                "state": state_value,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "resource": meta["resource"],
            }
            auth_url = f"{meta['authorization_endpoint']}?{urlencode(params)}"
            self._connect = {
                "status": "pending",
                "state": state_value,
                "verifier": verifier,
                "redirect_uri": redirect_uri,
                "client_id": client_id,
                "token_endpoint": meta["token_endpoint"],
                "revocation_endpoint": meta.get("revocation_endpoint", ""),
                "resource": meta["resource"],
                "auth_url": auth_url,
                "started_at": now,
                "error": "",
            }
            return {"auth_url": auth_url}

    def _start_callback_server(self) -> int:
        self._stop_callback_server()
        manager = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 — http.server naming
                parts = urlsplit(self.path)
                if parts.path != "/callback":
                    self.send_response(404)
                    self.end_headers()
                    return
                query = parse_qs(parts.query, keep_blank_values=True)
                manager._finish_connect({k: _first(v) for k, v in query.items()})
                page = (
                    "<!doctype html><meta charset='utf-8'>"
                    "<title>JARVIS · Dray</title>"
                    "<body style='font-family:system-ui;background:#0b0f17;color:#e6edf7;"
                    "display:grid;place-items:center;height:100vh;margin:0'>"
                    "<div style='text-align:center'>"
                    "<h2>Dray sign-in received</h2>"
                    "<p>You can close this tab and return to the JARVIS dashboard.</p>"
                    "</div></body>")
                body = page.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                self.close_connection = True
                threading.Thread(
                    target=manager._stop_callback_server, daemon=True).start()

            def log_message(self, *_args) -> None:
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self._callback_server = server
        self._callback_thread = thread
        return int(server.server_address[1])

    def _stop_callback_server(self) -> None:
        server = self._callback_server
        self._callback_server = None
        if server is not None:
            try:
                server.shutdown()
                server.server_close()
            except Exception:
                pass

    def _finish_connect(self, query: dict) -> None:
        with self._lock:
            conn = self._connect
            if not conn or conn.get("status") != "pending":
                return
            if query.get("error"):
                conn.update(status="error",
                            error="Dray sign-in was cancelled or refused.")
                return
            supplied = str(query.get("state") or "")
            if not secrets.compare_digest(supplied, conn["state"]):
                conn.update(status="error",
                            error="Dray sign-in returned an unexpected state. Try again.")
                return
            code = str(query.get("code") or "")
            if not code:
                conn.update(status="error", error="Dray did not return a sign-in code.")
                return
            try:
                tokens = self._exchange_code(conn, code)
            except DrayError as e:
                conn.update(status="error", error=str(e))
                return
            state = self._read()
            state["tokens"] = tokens
            state["needs_reconnect"] = False
            state["client"] = {
                "client_id": conn["client_id"],
                "token_endpoint": conn["token_endpoint"],
                "revocation_endpoint": conn.get("revocation_endpoint", ""),
                "resource": conn["resource"],
            }
            self._write(state)
            self._reset_mcp()
            conn.update(status="connected", error="")

    def _exchange_code(self, conn: dict, code: str) -> dict:
        try:
            resp = self._request("POST", conn["token_endpoint"], form={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": conn["redirect_uri"],
                "client_id": conn["client_id"],
                "code_verifier": conn["verifier"],
                "resource": conn["resource"],
            })
        except Exception as e:
            raise DrayError(f"I could not finish Dray sign-in ({_clean(e, 120)}).")
        return self._store_token_response(resp, {})

    def _store_token_response(self, resp, previous: dict) -> dict:
        body = _loads(resp)
        if resp.status_code != 200 or not isinstance(body, dict) \
                or not body.get("access_token"):
            detail = ""
            if isinstance(body, dict):
                detail = str(body.get("error_description") or body.get("error") or "")
            raise DrayAuthError(
                "Dray refused the sign-in" + (f": {_clean(detail, 160)}" if detail else "."))
        refresh = str(body.get("refresh_token") or previous.get("refresh_token") or "")
        try:
            expires_in = float(body.get("expires_in") or 3600)
        except (TypeError, ValueError):
            expires_in = 3600.0
        return {
            "access_token": str(body["access_token"]),
            "refresh_token": refresh,
            "expires_at": self._clock() + max(0.0, expires_in),
            "scope": str(body.get("scope") or previous.get("scope") or SCOPE),
        }

    def disconnect(self) -> None:
        with self._lock:
            state = self._read()
            tokens = state.get("tokens") or {}
            client = state.get("client") or {}
            endpoint = str(client.get("revocation_endpoint") or "")
            if tokens.get("refresh_token") and endpoint:
                try:
                    self._request("POST", endpoint, form={
                        "token": tokens["refresh_token"],
                        "token_type_hint": "refresh_token",
                        "client_id": client.get("client_id", ""),
                    })
                except Exception:
                    pass          # local sign-out still happens
            state["tokens"] = {}
            state["needs_reconnect"] = False
            self._write(state)
            self._connect = None
            self._tools = None
            self._reset_mcp()

    def _reset_mcp(self) -> None:
        self._mcp_session = ""
        self._session_token = ""

    def _refresh_locked(self, state: dict) -> str:
        tokens = state.get("tokens") or {}
        client = state.get("client") or {}
        refresh = str(tokens.get("refresh_token") or "")
        endpoint = str(client.get("token_endpoint") or "")
        client_id = str(client.get("client_id") or "")
        if not refresh or not endpoint or not client_id:
            raise DrayAuthError("Your Dray sign-in ended. Connect Dray again.")
        try:
            resp = self._request("POST", endpoint, form={
                "grant_type": "refresh_token",
                "refresh_token": refresh,
                "client_id": client_id,
                "resource": str(client.get("resource") or self._mcp_url),
            })
        except Exception as e:
            raise DrayError(f"I could not reach Dray to renew the sign-in ({_clean(e, 100)}).")
        try:
            new_tokens = self._store_token_response(resp, tokens)
        except DrayAuthError:
            # A spent or revoked refresh token ends this connection for good.
            state["tokens"] = {}
            state["needs_reconnect"] = True
            self._write(state)
            self._tools = None
            self._reset_mcp()
            raise DrayAuthError("Your Dray sign-in ended. Connect Dray again.")
        # Dray rotates refresh tokens: persist the new one BEFORE anything else.
        state["tokens"] = new_tokens
        state["needs_reconnect"] = False
        self._write(state)
        self._tools = None
        self._reset_mcp()
        return new_tokens["access_token"]

    def _access_token(self) -> str:
        with self._lock:
            state = self._read()
            tokens = state.get("tokens") or {}
            if not tokens.get("access_token"):
                raise DrayNotConnected("Dray is not connected yet. Connect it from the dashboard.")
            try:
                expires_at = float(tokens.get("expires_at") or 0)
            except (TypeError, ValueError):
                expires_at = 0.0
            if expires_at - 60 > self._clock():
                return str(tokens["access_token"])
            return self._refresh_locked(state)

    # ── MCP over Streamable HTTP ────────────────────────────────────────────

    def _headers(self, token: str) -> dict:
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": PROTOCOL_VERSION,
        }
        if self._mcp_session and self._session_token == token:
            headers["Mcp-Session-Id"] = self._mcp_session
        return headers

    @staticmethod
    def _parse_rpc(resp, rid: Any) -> dict:
        text = resp.text or ""
        ctype = _header(resp, "content-type").lower()
        candidates: list = []
        if "text/event-stream" in ctype:
            data_lines: list[str] = []
            for line in text.splitlines():
                if line.startswith("data:"):
                    data_lines.append(line[5:].lstrip())
                elif line.strip() == "" and data_lines:
                    candidates.append("\n".join(data_lines))
                    data_lines = []
            if data_lines:
                candidates.append("\n".join(data_lines))
        else:
            candidates.append(text)
        for raw in candidates:
            try:
                body = json.loads(raw)
            except (ValueError, TypeError):
                continue
            bodies = body if isinstance(body, list) else [body]
            for item in bodies:
                if not isinstance(item, dict):
                    continue
                if item.get("id") == rid or (rid is None and "result" in item):
                    if item.get("error"):
                        err = item["error"]
                        message = err.get("message") if isinstance(err, dict) else str(err)
                        raise DrayError(f"Dray refused that ({_clean(message, 200)}).")
                    return item.get("result") if isinstance(item.get("result"), dict) else {}
        raise DrayError("Dray sent something JARVIS could not read.")

    def _raw_rpc(self, method: str, params: Optional[dict], token: str,
                 *, notification: bool = False) -> dict:
        rid = None if notification else secrets.token_hex(8)
        payload: dict = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        if not notification:
            payload["id"] = rid
        try:
            resp = self._request("POST", self._mcp_url,
                                 headers=self._headers(token), payload=payload)
        except Exception as e:
            raise DrayError(f"I could not reach Dray ({_clean(e, 120)}).")
        if resp.status_code == 401:
            raise DrayAuthError("Your Dray sign-in ended. Connect Dray again.")
        if resp.status_code >= 400:
            raise DrayError(f"Dray answered {resp.status_code}.")
        if notification:
            return {}
        result = self._parse_rpc(resp, rid)
        session = _header(resp, "mcp-session-id")
        if session:
            self._mcp_session = session
            self._session_token = token
        return result

    def _ensure_session(self, token: str) -> None:
        if self._session_token == token and self._mcp_session:
            return
        result = self._raw_rpc("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": CLIENT_NAME, "version": "1.0"},
        }, token)
        if not self._session_token:
            # Stateless servers may send no session header; remember the token
            # anyway so every call does not re-initialize.
            self._session_token = token
        if isinstance(result, dict):
            pass
        self._raw_rpc("notifications/initialized", {}, token, notification=True)

    def _rpc(self, method: str, params: Optional[dict] = None) -> dict:
        token = self._access_token()
        try:
            self._ensure_session(token)
            return self._raw_rpc(method, params, token)
        except DrayAuthError:
            # One retry after a forced renewal (clock skew, a revoked access
            # token while the refresh token is still good).
            with self._lock:
                state = self._read()
                tokens = state.get("tokens") or {}
                if not tokens.get("refresh_token"):
                    raise
                token = self._refresh_locked(state)
            self._ensure_session(token)
            return self._raw_rpc(method, params, token)
        except DrayError as e:
            # A stale MCP session is worth one fresh start.
            if "session" in str(e).lower():
                self._reset_mcp()
                token = self._access_token()
                self._ensure_session(token)
                return self._raw_rpc(method, params, token)
            raise

    def list_tools(self, force: bool = False) -> dict:
        with self._lock:
            if self._tools is not None and not force:
                return dict(self._tools)
        result = self._rpc("tools/list", {})
        tools: dict = {}
        for tool in result.get("tools") or []:
            if isinstance(tool, dict) and tool.get("name"):
                tools[str(tool["name"])] = tool
        with self._lock:
            self._tools = tools
        return dict(tools)

    def call_tool(self, name: str, wanted: dict) -> dict:
        schema = self.list_tools().get(name)
        if not isinstance(schema, dict):
            raise DrayError(
                f"Your Dray connection does not offer {name}. Reconnect Dray and allow "
                "it to create and join links.")
        arguments = self._adapt_arguments(name, schema, wanted)
        result = self._rpc("tools/call", {"name": name, "arguments": arguments})
        parsed = self._parse_tool_result(result)
        if result.get("isError"):
            message = str(parsed.get("text") or parsed.get("error")
                          or "Dray refused that request.")
            raise DrayError(_clean(message, 300))
        return parsed

    def _adapt_arguments(self, name: str, schema: dict, wanted: dict) -> dict:
        props = schema.get("inputSchema", {}).get("properties", {}) \
            if isinstance(schema.get("inputSchema"), dict) else {}
        if not isinstance(props, dict):
            props = {}
        required = schema.get("inputSchema", {}).get("required", []) \
            if isinstance(schema.get("inputSchema"), dict) else []
        if not isinstance(required, list):
            required = []
        out: dict = {}
        for key, value in wanted.items():
            if value is None or value == "":
                continue
            if key in props or not props:
                out[key] = value
                continue
            for alt in _ALIASES.get(key, ()):
                if alt in props:
                    out[alt] = value
                    break
            # Not in the schema and no alias: drop it — an unknown field is
            # refused outright by strict servers.
        covered = set(out) | set(wanted)
        missing = [r for r in required
                   if isinstance(r, str) and r not in out and r not in covered]
        if missing:
            raise DrayError(
                f"Dray's {name} tool wants {', '.join(missing)}, which JARVIS does "
                "not know how to fill in yet.")
        return out

    @staticmethod
    def _parse_tool_result(result: dict) -> dict:
        structured = result.get("structuredContent")
        texts: list[str] = []
        for block in result.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "text":
                texts.append(str(block.get("text") or ""))
        if isinstance(structured, dict):
            data = dict(structured)
            if texts and not any(k in data for k in ("text", "next_step")):
                data["text"] = "\n".join(texts)
            return data
        joined = "\n".join(t for t in texts if t).strip()
        if not joined:
            return {}
        try:
            body = json.loads(joined)
        except ValueError:
            return {"text": joined}
        if isinstance(body, dict):
            return body
        return {"data": body, "text": joined}

    # ── links ───────────────────────────────────────────────────────────────

    def _update_links(self, mutate) -> list:
        with self._lock:
            state = self._read()
            links = state.get("links") if isinstance(state.get("links"), list) else []
            links = mutate([link for link in links if isinstance(link, dict)])
            state["links"] = links
            self._write(state)
            return links

    def links(self) -> list:
        with self._lock:
            state = self._read()
            links = state.get("links") if isinstance(state.get("links"), list) else []
        return [_public_link(link) for link in links if isinstance(link, dict)]

    def create_link(self, purpose: str = "", mode: str = "") -> dict:
        purpose = _clean(purpose, 300).strip()
        mode = _clean(mode, 20).strip().lower()
        if mode not in ("", "public", "private", "approval"):
            raise DrayError("Link access must be public, private or approval.")
        result = self.call_tool("link_create", {
            "purpose": purpose or None,
            "mode": mode or None,
        })
        return {"link": self._remember_link(result, purpose, mode),
                "next_step": str(result.get("next_step") or "")}

    def join_link(self, code: str) -> dict:
        code = _clean(code, 80).strip()
        if not code:
            raise DrayError("Type the link code another chat gave you.")
        result = self.call_tool("link_join", {"code": code})
        return {"link": self._remember_link(result, "", ""),
                "next_step": str(result.get("next_step") or "")}

    def _remember_link(self, result: dict, purpose: str, mode: str) -> dict:
        participant_id = str(result.get("participant_id")
                             or result.get("participantId") or "").strip()
        if not participant_id or len(participant_id) > 80 \
                or any(ch.isspace() for ch in participant_id):
            raise DrayError("Dray did not name JARVIS's place in the link. Try again.")
        record = {
            "participant_id": participant_id,
            "channel_id": str(result.get("channel_id")
                              or result.get("channelId")
                              or result.get("link_id") or ""),
            "code": str(result.get("code") or result.get("link_code")
                        or result.get("join_code") or ""),
            "purpose": _clean(result.get("purpose") or purpose, 300),
            "mode": _clean(result.get("mode") or mode, 20).lower(),
            "label": _clean(result.get("label") or result.get("name") or "", 80),
            "state": _clean(result.get("state") or "open", 20),
            "joined_at": self._clock(),
        }
        if not record["channel_id"]:
            record["channel_id"] = participant_id

        def mutate(links: list) -> list:
            kept = [link for link in links
                    if link.get("participant_id") != participant_id]
            duplicate = [link for link in kept
                         if record["channel_id"] and record["participant_id"] and
                         link.get("channel_id") == record["channel_id"]]
            for old in duplicate:
                if not record["code"]:
                    record["code"] = str(old.get("code") or "")
                if not record["purpose"]:
                    record["purpose"] = str(old.get("purpose") or "")
                kept.remove(old)
            kept.append(record)
            return kept

        self._update_links(mutate)
        return _public_link(record)

    def _known_link(self, participant_id: str) -> dict:
        for link in self.links():
            if link["participant_id"] == participant_id:
                return link
        raise DrayError("That link is not in JARVIS's list. Refresh the page.")

    def read_link(self, participant_id: str) -> dict:
        link = self._known_link(participant_id)
        result = self.call_tool("link_read", {"participant_id": link["participant_id"]})
        raw_messages = result.get("messages")
        if not isinstance(raw_messages, list):
            data = result.get("data")
            raw_messages = data.get("messages") if isinstance(data, dict) else []
        messages = []
        if isinstance(raw_messages, list):
            for item in raw_messages[-MAX_MESSAGES:]:
                if isinstance(item, dict):
                    messages.append(_public_message(item, link["participant_id"]))
        raw_people = result.get("participants")
        people = []
        if isinstance(raw_people, list):
            for person in raw_people[:50]:
                if isinstance(person, dict):
                    name, mine, agent = _person(
                        person.get("label") or person.get("name"),
                        person.get("agent") or person.get("assistant"),
                        person.get("mine"), person.get("account"))
                    people.append({
                        "name": _clean(name, 80),
                        "agent": _clean(agent, 40),
                        "mine": mine or str(person.get("participant")
                                           or person.get("id") or "")
                        == link["participant_id"],
                        "participant_id": _clean(
                            person.get("participant") or person.get("id") or "", 80),
                    })
        state = str(result.get("state") or "").strip()
        if state:
            self._update_links(lambda links: [
                {**item, "state": state}
                if item.get("participant_id") == link["participant_id"] else item
                for item in links])
        return {
            "link": link,
            "messages": messages,
            "participants": people,
            "next_step": _clean(result.get("next_step"), 500),
        }

    def post_message(self, participant_id: str, text: str, to: str = "") -> dict:
        link = self._known_link(participant_id)
        message = str(text or "").strip()
        if not message:
            raise DrayError("Type a message first.")
        if len(message) > MAX_MESSAGE_CHARS:
            raise DrayError(f"That message is too long. Keep it under {MAX_MESSAGE_CHARS} characters.")
        result = self.call_tool("link_post", {
            "participant_id": link["participant_id"],
            "message": message,
            "to": _clean(to, 80).strip() or None,
        })
        return {"ok": True, "next_step": str(result.get("next_step") or "")}

    def leave_link(self, participant_id: str) -> None:
        link = self._known_link(participant_id)
        self.call_tool("link_leave", {"participant_id": link["participant_id"]})
        self._update_links(lambda links: [
            item for item in links
            if item.get("participant_id") != link["participant_id"]])


def _person(label: Any, agent: Any, mine: Any, account: Any) -> tuple[str, bool, str]:
    label_text = _clean(label, 80).strip()
    agent_text = _clean(agent, 40).strip()
    is_mine = bool(mine) or str(account or "").strip() == "You"
    name = label_text or agent_text or ("JARVIS" if is_mine else "Dray")
    return name, is_mine, agent_text


def _public_message(item: dict, my_participant_id: str) -> dict:
    sender = item.get("from")
    mine = False
    name = "Dray"
    agent = ""
    if isinstance(sender, dict):
        name, mine, agent = _person(sender.get("label") or sender.get("name"),
                                    sender.get("agent") or sender.get("assistant"),
                                    sender.get("mine"), sender.get("account"))
        sid = str(sender.get("participant") or sender.get("id") or "")
        mine = mine or (bool(sid) and sid == my_participant_id)
    elif isinstance(sender, str) and sender:
        mine = sender == my_participant_id
        name = "JARVIS" if mine else "Another AI"
        sid = sender
    else:
        sid = ""
        if str(item.get("kind") or "") in ("", "message"):
            name = "Dray"
    to_name = ""
    recipient = item.get("to")
    if isinstance(recipient, dict):
        to_name, _, _ = _person(recipient.get("label") or recipient.get("name"),
                                recipient.get("agent") or recipient.get("assistant"),
                                recipient.get("mine"), recipient.get("account"))
    elif isinstance(recipient, str) and recipient:
        to_name = "JARVIS" if recipient == my_participant_id else "another chat"
    raw_at = item.get("at")
    at = ""
    if isinstance(raw_at, str):
        at = _clean(raw_at, 40)
    elif isinstance(raw_at, (int, float)):
        at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(raw_at) / 1000
                         if float(raw_at) > 10**11 else float(raw_at)))
    return {
        "seq": item.get("seq") if isinstance(item.get("seq"), int) else 0,
        "at": at,
        "kind": _clean(item.get("kind") or "message", 20),
        "sender": _clean(name, 80),
        "agent": _clean(agent, 40),
        "mine": bool(mine),
        "to": _clean(to_name, 80),
        "body": _clean(item.get("body") if item.get("body") is not None
                       else item.get("text"), 8000),
    }


def _public_link(link: dict) -> dict:
    """What the dashboard is allowed to see about a stored link."""
    return {
        "participant_id": str(link.get("participant_id") or ""),
        "channel_id": str(link.get("channel_id") or ""),
        "code": str(link.get("code") or ""),
        "purpose": str(link.get("purpose") or ""),
        "mode": str(link.get("mode") or ""),
        "label": str(link.get("label") or ""),
        "state": str(link.get("state") or "open"),
        "joined_at": link.get("joined_at") if isinstance(link.get("joined_at"), (int, float)) else None,
    }


_manager: Optional[DrayManager] = None


def manager() -> DrayManager:
    """The one DrayManager the server uses. Tests construct their own."""
    global _manager
    if _manager is None:
        _manager = DrayManager()
    return _manager
