"""Dray chat links (dray.py) against a fake Dray server.

No network and no real Dray account: `FakeDray.request` answers the OAuth
discovery, registration, token and MCP endpoints with the same shapes
Dray's documented endpoints return, so the PKCE flow, refresh rotation, MCP
transport and tool-argument adaptation are all exercised end to end.
"""

import base64
import hashlib
import json
import stat
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import dray  # noqa: E402

ISSUER = "https://dray.test"
MCP = "https://mcp.test/mcp"
TOOLS = [
    {"name": "link_create", "inputSchema": {
        "type": "object",
        "properties": {
            "purpose": {"type": "string"}, "mode": {"type": "string"},
            "new_link": {"type": "boolean"}, "conversation_id": {"type": "string"},
        }}},
    {"name": "link_join", "inputSchema": {
        "type": "object",
        "properties": {"code": {"type": "string"},
                       "conversation_id": {"type": "string"}},
        "required": ["code"]}},
    {"name": "link_read", "inputSchema": {
        "type": "object",
        "properties": {"participant_id": {"type": "string"}},
        "required": ["participant_id"]}},
    {"name": "link_post", "inputSchema": {
        "type": "object",
        "properties": {"participant_id": {"type": "string"},
                       "message": {"type": "string"}, "to": {"type": "string"}},
        "required": ["participant_id", "message"]}},
    {"name": "link_leave", "inputSchema": {
        "type": "object",
        "properties": {"participant_id": {"type": "string"}},
        "required": ["participant_id"]}},
]


class FakeDray:
    """A stand-in for Dray's OAuth + MCP endpoints, in memory."""

    def __init__(self):
        self.calls = []
        self.client_id = "client-1"
        self.tool_calls = []
        self.current_refresh = "refresh-1"
        self.refresh_count = 0
        self.expire_next = False
        self.sse = False
        self.tools = TOOLS
        self.fail_refresh = False
        self.authorize_code = "auth-code"

    def response(self, status=200, payload=None, headers=None, sse=False):
        if payload is None:
            return httpx.Response(status, headers=headers or {})
        if sse:
            body = f"event: message\ndata: {json.dumps(payload)}\n\n"
            return httpx.Response(status, text=body,
                                  headers={"content-type": "text/event-stream",
                                           **(headers or {})})
        return httpx.Response(status, json=payload, headers=headers or {})

    def request(self, method, url, *, headers=None, params=None,
                payload=None, form=None, timeout=20.0):
        self.calls.append((method, url))
        path = urlsplit(url).path
        if method == "GET" and path == "/.well-known/oauth-protected-resource/mcp":
            return self.response(200, {
                "resource": MCP,
                "authorization_servers": [ISSUER],
            })
        if method == "GET" and path == "/.well-known/oauth-authorization-server":
            return self.response(200, {
                "issuer": ISSUER,
                "authorization_endpoint": f"{ISSUER}/authorize",
                "token_endpoint": f"{ISSUER}/token",
                "registration_endpoint": f"{ISSUER}/register",
                "revocation_endpoint": f"{ISSUER}/revoke",
            })
        if method == "POST" and path == "/register":
            assert payload["redirect_uris"][0].startswith("http://127.0.0.1:")
            assert payload["token_endpoint_auth_method"] == "none"
            assert set(payload["grant_types"]) == {"authorization_code", "refresh_token"}
            return self.response(201, {"client_id": self.client_id})
        if method == "POST" and path == "/token":
            if form["grant_type"] == "authorization_code":
                assert form["code"] == self.authorize_code
                assert form["client_id"] == self.client_id
                assert form["code_verifier"]
                assert form["resource"] == MCP
                return self.response(200, {
                    "access_token": "access-1", "refresh_token": "refresh-1",
                    "expires_in": 3600, "token_type": "Bearer"})
            if form["grant_type"] == "refresh_token":
                self.refresh_count += 1
                if self.fail_refresh or form["refresh_token"] != self.current_refresh:
                    return self.response(400, {"error": "invalid_grant"})
                self.current_refresh = f"refresh-{self.refresh_count + 1}"
                return self.response(200, {
                    "access_token": f"access-{self.refresh_count + 1}",
                    "refresh_token": self.current_refresh,
                    "expires_in": 3600})
        if method == "POST" and path == "/revoke":
            return self.response(200, {})
        if method == "POST" and path == "/mcp":
            auth = (headers or {}).get("Authorization", "")
            if not auth.startswith("Bearer ") or not auth.split(" ", 1)[1].startswith("access"):
                return self.response(401, {"error": "unauthorized"})
            if self.expire_next:
                self.expire_next = False
                return self.response(401, {"error": "unauthorized"})
            method_name = payload.get("method")
            if method_name == "initialize":
                return self.response(200, {"jsonrpc": "2.0", "id": payload["id"],
                                           "result": {"protocolVersion": dray.PROTOCOL_VERSION,
                                                      "capabilities": {"tools": {}},
                                                      "serverInfo": {"name": "fake"}}},
                                     headers={"mcp-session-id": "sess-1"}, sse=self.sse)
            if method_name == "notifications/initialized":
                return self.response(202)
            if method_name == "tools/list":
                return self.response(200, {"jsonrpc": "2.0", "id": payload["id"],
                                           "result": {"tools": self.tools}}, sse=self.sse)
            if method_name == "tools/call":
                name = payload["params"]["name"]
                args = payload["params"]["arguments"]
                self.tool_calls.append((name, args))
                result = self._tool(name, args)
                return self.response(200, {"jsonrpc": "2.0", "id": payload["id"],
                                           "result": result}, sse=self.sse)
        return self.response(404, {"error": "not found"})

    def _tool(self, name, args):
        if name == "link_create":
            return {"structuredContent": {
                "participant_id": "p-1", "channel_id": "c-1",
                "code": "ABCD-2345-EFGH", "purpose": args.get("purpose", ""),
                "mode": args.get("mode", ""), "state": "open",
                "next_step": "Share the code"},
                "content": [{"type": "text", "text": "created"}]}
        if name == "link_join":
            return {"structuredContent": {
                "participant_id": "p-2", "channel_id": "c-2",
                "purpose": "Review draft", "state": "open"},
                "content": [{"type": "text", "text": "joined"}]}
        if name == "link_read":
            return {"structuredContent": {
                "messages": [
                    {"seq": 1, "at": "2026-12-23T01:00:00Z", "kind": "message",
                     "from": {"label": "Writer", "agent": "chatgpt"}, "body": "Hello from ChatGPT"},
                    {"seq": 2, "at": "2026-12-23T01:01:00Z", "kind": "status",
                     "from": "p-1", "body": "working"},
                    {"seq": 3, "kind": "notice", "body": "Writer joined"},
                ],
                "participants": [{"participant": "p-1", "label": "JARVIS", "mine": True},
                                 {"participant": "p-9", "label": "Writer", "agent": "chatgpt"}],
                "next_step": "Read and reply"}}
        if name == "link_post":
            return {"structuredContent": {"next_step": "Wait for a reply"}}
        if name == "link_leave":
            return {"structuredContent": {"left": True}}
        return {"isError": True, "content": [{"type": "text", "text": "unknown tool"}]}


class Clock:
    def __init__(self, now=1_800_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


@pytest.fixture
def fresh(monkeypatch, tmp_path):
    monkeypatch.setenv("JARVIS_DATA_DIR", str(tmp_path))
    fake = FakeDray()
    clock = Clock()
    manager = dray.DrayManager(
        state_path=tmp_path / "dray.json", request=fake.request,
        mcp_url=MCP, clock=clock)
    return manager, fake, clock, tmp_path


def _connect(manager, fake):
    started = manager.start_connect()
    query = parse_qs(urlsplit(started["auth_url"]).query)
    manager._stop_callback_server()
    manager._finish_connect({"code": fake.authorize_code,
                             "state": query["state"][0]})
    return query


# ── OAuth ────────────────────────────────────────────────────────────────────

def test_connect_uses_pkce_and_stores_tokens_privately(fresh):
    manager, fake, _, tmp_path = fresh
    assert manager.status()["connected"] is False

    query = _connect(manager, fake)

    assert query["response_type"] == ["code"]
    assert query["code_challenge_method"] == ["S256"]
    assert query["resource"] == [MCP]
    assert query["redirect_uri"][0].startswith("http://127.0.0.1:")
    assert query["scope"] == [dray.SCOPE]

    status = manager.status()
    assert status["connected"] is True
    assert status["connect"]["status"] == "connected"
    assert status["links"] == []
    # No token ever appears in what the dashboard sees.
    assert "access" not in json.dumps(status).lower().replace("access\"", "")
    assert "refresh" not in json.dumps(status).lower()

    path = tmp_path / "dray.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    stored = json.loads(path.read_text())
    assert stored["tokens"]["access_token"] == "access-1"
    assert stored["tokens"]["refresh_token"] == "refresh-1"


def test_pkce_challenge_matches_the_stored_verifier(fresh):
    manager, fake, _, _ = fresh
    started = manager.start_connect()
    conn = manager._connect
    manager._stop_callback_server()
    expected = base64.urlsafe_b64encode(
        hashlib.sha256(conn["verifier"].encode("ascii")).digest()).rstrip(b"=").decode()
    query = parse_qs(urlsplit(started["auth_url"]).query)
    assert query["code_challenge"] == [expected]


def test_callback_with_wrong_state_is_refused(fresh):
    manager, fake, _, _ = fresh
    manager.start_connect()
    manager._stop_callback_server()
    manager._finish_connect({"code": fake.authorize_code, "state": "wrong"})
    status = manager.status()
    assert status["connected"] is False
    assert status["connect"]["status"] == "error"
    assert "state" in status["connect"]["error"].lower()


def test_refresh_rotates_and_persists_every_new_refresh_token(fresh):
    manager, fake, clock, tmp_path = fresh
    _connect(manager, fake)

    clock.now += 4000                       # access token is now expired
    manager.call_tool("link_create", {})
    assert fake.refresh_count == 1
    stored = json.loads((tmp_path / "dray.json").read_text())
    assert stored["tokens"]["refresh_token"] == "refresh-2"
    assert stored["tokens"]["access_token"] == "access-2"

    clock.now += 4000
    manager.call_tool("link_create", {})
    assert fake.refresh_count == 2
    stored = json.loads((tmp_path / "dray.json").read_text())
    assert stored["tokens"]["refresh_token"] == "refresh-3"


def test_a_spent_refresh_token_asks_the_user_to_connect_again(fresh):
    manager, fake, clock, tmp_path = fresh
    _connect(manager, fake)
    clock.now += 4000
    fake.fail_refresh = True
    with pytest.raises(dray.DrayAuthError):
        manager._access_token()
    status = manager.status()
    assert status["connected"] is False
    assert status["needs_reconnect"] is True
    assert json.loads((tmp_path / "dray.json").read_text())["tokens"] == {}


def test_401_on_mcp_forces_one_renewal_and_retries(fresh):
    manager, fake, _, _ = fresh
    _connect(manager, fake)
    fake.expire_next = True
    manager.list_tools()
    assert fake.refresh_count == 1
    assert "link_create" in manager.list_tools()


def test_disconnect_revokes_and_clears(fresh):
    manager, fake, _, tmp_path = fresh
    _connect(manager, fake)
    manager.disconnect()
    assert manager.status()["connected"] is False
    assert json.loads((tmp_path / "dray.json").read_text())["tokens"] == {}
    assert ("POST", f"{ISSUER}/revoke") in fake.calls


def test_not_connected_is_a_clear_error(fresh):
    manager, fake, _, _ = fresh
    with pytest.raises(dray.DrayNotConnected):
        manager.list_tools()


# ── MCP transport ────────────────────────────────────────────────────────────

def test_mcp_accepts_plain_json_and_sse_responses(fresh):
    manager, fake, _, _ = fresh
    _connect(manager, fake)
    assert "link_post" in manager.list_tools()
    manager._tools = None
    fake.sse = True
    assert "link_post" in manager.list_tools()


def test_tool_result_accepts_structured_or_text_json():
    assert dray.DrayManager._parse_tool_result(
        {"structuredContent": {"a": 1}, "content": []}) == {"a": 1}
    assert dray.DrayManager._parse_tool_result(
        {"content": [{"type": "text", "text": "{\"a\": 2}"}]}) == {"a": 2}
    assert dray.DrayManager._parse_tool_result(
        {"content": [{"type": "text", "text": "plain words"}]}) == {"text": "plain words"}


def test_schema_aliases_are_used_when_dray_renames_a_field(fresh):
    manager, fake, _, _ = fresh
    _connect(manager, fake)
    fake.tools = [{"name": "link_post", "inputSchema": {
        "properties": {"participant_id": {"type": "string"}, "text": {"type": "string"}},
        "required": ["participant_id", "text"]}}]
    manager._tools = None
    manager._remember_link({"participant_id": "p-1", "channel_id": "c-1"}, "", "")
    manager.post_message("p-1", "hello")
    assert fake.tool_calls[-1] == ("link_post", {"participant_id": "p-1", "text": "hello"})


def test_missing_tool_is_named(fresh):
    manager, fake, _, _ = fresh
    _connect(manager, fake)
    fake.tools = [t for t in TOOLS if t["name"] != "link_post"]
    manager._tools = None
    manager._remember_link({"participant_id": "p-1", "channel_id": "c-1"}, "", "")
    with pytest.raises(dray.DrayError) as err:
        manager.post_message("p-1", "hello")
    assert "link_post" in str(err.value)


def test_tool_error_result_is_raised_as_a_sentence(fresh):
    manager, fake, _, _ = fresh
    _connect(manager, fake)
    fake.tools.append({"name": "link_leave", "inputSchema": {"properties": {
        "participant_id": {"type": "string"}}}})
    manager._tools = None
    manager._remember_link({"participant_id": "p-1", "channel_id": "c-1"}, "", "")
    original = fake._tool

    def boom(name, args):
        if name == "link_leave":
            return {"isError": True, "content": [{"type": "text", "text": "That link has ended."}]}
        return original(name, args)

    fake._tool = boom
    with pytest.raises(dray.DrayError, match="That link has ended"):
        manager.leave_link("p-1")


# ── links ────────────────────────────────────────────────────────────────────

def test_create_link_remembers_code_and_uses_default_mode(fresh):
    manager, fake, _, _ = fresh
    _connect(manager, fake)
    out = manager.create_link("Draft the launch post", "")
    link = out["link"]
    assert link["participant_id"] == "p-1"
    assert link["channel_id"] == "c-1"
    assert link["code"] == "ABCD-2345-EFGH"
    assert link["purpose"] == "Draft the launch post"
    assert fake.tool_calls[-1] == ("link_create", {"purpose": "Draft the launch post"})
    assert manager.status()["links"][0]["code"] == "ABCD-2345-EFGH"


def test_create_link_rejects_an_unknown_mode(fresh):
    manager, fake, _, _ = fresh
    _connect(manager, fake)
    with pytest.raises(dray.DrayError):
        manager.create_link("x", "secret")
    assert not any(name == "link_create" for name, _ in fake.tool_calls)


def test_join_link_stores_the_link_and_read_normalizes_messages(fresh):
    manager, fake, _, _ = fresh
    _connect(manager, fake)
    joined = manager.join_link("WXYZ-2345-ABCD")["link"]
    assert joined["participant_id"] == "p-2"
    assert fake.tool_calls[-1] == ("link_join", {"code": "WXYZ-2345-ABCD"})

    thread = manager.read_link("p-2")
    assert thread["link"]["purpose"] == "Review draft"
    msgs = thread["messages"]
    assert [m["body"] for m in msgs] == ["Hello from ChatGPT", "working", "Writer joined"]
    assert msgs[0]["sender"] == "Writer"
    assert msgs[0]["agent"] == "chatgpt"
    assert msgs[0]["mine"] is False
    assert msgs[1]["kind"] == "status"
    assert msgs[2]["sender"] == "Dray"
    people = thread["participants"]
    assert people[0]["mine"] is True
    assert people[1]["name"] == "Writer"


def test_read_uses_my_participant_id_or_name_for_own_messages(fresh):
    manager, fake, _, _ = fresh
    _connect(manager, fake)
    manager.create_link("Mine", "")
    thread = manager.read_link("p-1")
    own = thread["messages"][1]
    assert own["mine"] is True
    assert own["sender"] == "JARVIS"


def test_post_requires_a_known_link_and_a_body(fresh):
    manager, fake, _, _ = fresh
    _connect(manager, fake)
    manager.create_link("Mine", "")
    with pytest.raises(dray.DrayError):
        manager.post_message("p-unknown", "hi")
    with pytest.raises(dray.DrayError):
        manager.post_message("p-1", "   ")
    manager.post_message("p-1", "Ready when you are.")
    assert fake.tool_calls[-1] == ("link_post", {
        "participant_id": "p-1", "message": "Ready when you are."})


def test_post_rejects_an_overlong_message(fresh):
    manager, fake, _, _ = fresh
    _connect(manager, fake)
    manager.create_link("Mine", "")
    with pytest.raises(dray.DrayError):
        manager.post_message("p-1", "x" * (dray.MAX_MESSAGE_CHARS + 1))


def test_leave_link_calls_dray_and_forgets_it_locally(fresh):
    manager, fake, _, _ = fresh
    _connect(manager, fake)
    manager.create_link("Mine", "")
    manager.leave_link("p-1")
    assert fake.tool_calls[-1] == ("link_leave", {"participant_id": "p-1"})
    assert manager.status()["links"] == []


def test_links_survive_a_new_manager_on_the_same_state_file(fresh):
    manager, fake, _, tmp_path = fresh
    _connect(manager, fake)
    manager.create_link("Keep me", "")
    again = dray.DrayManager(state_path=tmp_path / "dray.json",
                             request=fake.request, mcp_url=MCP)
    status = again.status()
    assert status["connected"] is True
    assert status["links"][0]["purpose"] == "Keep me"
