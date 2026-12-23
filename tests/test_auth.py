"""Inbound authentication on the streamable-HTTP transport.

Every test drives the real public ASGI app (``create_http_app``) through the
real MCP session manager. Only the Listmonk client is a double, so a passing
"authorized read" test means a real MCP initialize, a real session and a real
tool call went through the auth middleware.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from typing import Any

import pytest
from starlette.testclient import TestClient

from listmonk_mcp import auth, metrics, server

TOKEN = "test-token-0123456789abcdef0123456789abcdef"
OTHER = "test-token-ffffffffffffffffffffffffffffffff"
HOST = "listmonk-mcp.example.test"

INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "pytest", "version": "0"},
    },
}
ACCEPT = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


class ReadClient:
    """Listmonk double for the one read the authorized path makes."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def get_lists(self) -> dict[str, Any]:
        self.calls.append("get_lists")
        return {"data": {"results": [{"id": 3, "name": "Newsletter", "type": "public",
                                      "optin": "single", "subscriber_count": 2}]}}

    async def close(self) -> None:
        pass

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"unexpected Listmonk call {name}")


@pytest.fixture(autouse=True)
def _fresh_sse_exit_event() -> Iterator[None]:
    """sse_starlette keeps one class-level exit event, bound to the first event
    loop that created it. Each TestClient runs its own loop, so a second SSE
    response in the same process fails with "bound to a different event
    loop". A process runs one loop in production; this is a test-only reset."""
    from sse_starlette.sse import AppStatus

    AppStatus.should_exit_event = None
    yield
    AppStatus.should_exit_event = None


@pytest.fixture
def read_client(monkeypatch: pytest.MonkeyPatch) -> ReadClient:
    client = ReadClient()

    async def fake_create(_config: Any) -> ReadClient:
        return client

    monkeypatch.setattr(server, "create_client", fake_create)
    monkeypatch.setenv("LISTMONK_MCP_URL", "http://listmonk.invalid")
    monkeypatch.setenv("LISTMONK_MCP_USERNAME", "u")
    monkeypatch.setenv("LISTMONK_MCP_PASSWORD", "p")
    monkeypatch.setenv(server.ENV_ALLOWED_HOSTS, HOST)
    return client


@pytest.fixture
def http(read_client: ReadClient) -> Iterator[TestClient]:
    settings = auth.AuthSettings(digests=(bytes.fromhex(auth.token_digest(TOKEN)),))
    app = server.create_http_app(auth_settings=settings)
    with TestClient(app, base_url=f"http://{HOST}") as client:
        yield client


def _bearer(token: str) -> dict[str, str]:
    return {**ACCEPT, "Authorization": f"Bearer {token}"}


def _rpc_result(response: Any) -> dict[str, Any]:
    """The JSON-RPC message from a JSON or SSE response body."""
    text = response.text
    if response.headers.get("content-type", "").startswith("text/event-stream"):
        text = next(line[5:] for line in text.splitlines() if line.startswith("data:"))
    return json.loads(text)  # type: ignore[no-any-return]


def _session(http: TestClient, token: str = TOKEN) -> str:
    response = http.post("/mcp/", json=INIT, headers=_bearer(token))
    assert response.status_code == 200, response.text
    session = response.headers["mcp-session-id"]
    http.post(
        "/mcp/",
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        headers={**_bearer(token), "mcp-session-id": session},
    )
    return session


def _call(http: TestClient, session: str, headers: dict[str, str], method: str,
          params: dict[str, Any] | None = None) -> Any:
    body: dict[str, Any] = {"jsonrpc": "2.0", "id": 2, "method": method}
    if params is not None:
        body["params"] = params
    return http.post(
        "/mcp/",
        json=body,
        headers={**headers, "mcp-session-id": session, "mcp-protocol-version": "2025-06-18"},
    )


class TestSettings:
    def test_missing_digest_refuses_to_start(self) -> None:
        with pytest.raises(auth.AuthConfigError, match="refusing to serve"):
            auth.settings_from_env({})

    def test_create_http_app_without_config_fails_closed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(auth.ENV_TOKEN_SHA256, raising=False)
        monkeypatch.setenv("LISTMONK_MCP_ALLOW_UNAUTHENTICATED", "true")
        with pytest.raises(auth.AuthConfigError):
            server.create_http_app()

    def test_a_plaintext_token_in_the_digest_variable_is_rejected_unechoed(self) -> None:
        with pytest.raises(auth.AuthConfigError) as caught:
            auth.settings_from_env({auth.ENV_TOKEN_SHA256: TOKEN})
        assert TOKEN not in str(caught.value)

    def test_there_is_no_unauthenticated_mode(self) -> None:
        # Settings without a digest cannot be built at all.
        with pytest.raises(auth.AuthConfigError):
            auth.settings_from_env({"LISTMONK_MCP_ALLOW_UNAUTHENTICATED": "true"})
        with pytest.raises(auth.AuthConfigError):
            auth.AuthSettings(digests=())

    def test_rotation_accepts_either_digest(self) -> None:
        settings = auth.settings_from_env(
            {auth.ENV_TOKEN_SHA256: f"{auth.token_digest(TOKEN)}, {auth.token_digest(OTHER)}"}
        )
        for token in (TOKEN, OTHER):
            scope = {"type": "http", "headers": [(b"authorization", f"Bearer {token}".encode())]}
            assert auth.is_authorized(settings, scope)


class TestAnonymousIsRejected:
    @pytest.mark.parametrize(
        "headers",
        [
            ACCEPT,
            {**ACCEPT, "Authorization": "Bearer "},
            {**ACCEPT, "Authorization": f"Bearer {OTHER}"},
            {**ACCEPT, "Authorization": f"Basic {TOKEN}"},
            {**ACCEPT, "Authorization": TOKEN},
            {**ACCEPT, "Authorization": f"Bearer {TOKEN}x"},
            {**ACCEPT, "Authorization": f"Bearer {TOKEN[:-1]}"},
        ],
        ids=["missing", "empty", "wrong", "basic-scheme", "no-scheme", "longer", "shorter"],
    )
    def test_initialize_without_a_valid_token_gets_401_and_no_session(
        self, http: TestClient, read_client: ReadClient, headers: dict[str, str]
    ) -> None:
        response = http.post("/mcp/", json=INIT, headers=headers)

        assert response.status_code == 401
        assert response.headers["www-authenticate"] == 'Bearer realm="listmonk-mcp"'
        assert "mcp-session-id" not in response.headers
        assert response.json() == {"error": "unauthorized"}
        assert read_client.calls == []

    def test_anonymous_tool_list_and_call_are_401(
        self, http: TestClient, read_client: ReadClient
    ) -> None:
        for method, params in (("tools/list", None),
                               ("tools/call", {"name": "get_mailing_lists", "arguments": {}})):
            response = http.post("/mcp/", json={"jsonrpc": "2.0", "id": 3, "method": method,
                                                **({"params": params} if params else {})},
                                 headers=ACCEPT)
            assert response.status_code == 401
        assert read_client.calls == []

    def test_slashless_path_is_also_behind_auth(self, http: TestClient) -> None:
        response = http.post("/mcp", json=INIT, headers=ACCEPT, follow_redirects=False)
        assert response.status_code == 401

    def test_health_stays_open(self, http: TestClient) -> None:
        assert http.get("/health").status_code == 200


class TestSessionReuse:
    """A session id is not a credential: every request is authenticated."""

    def test_valid_session_id_without_token_is_401(
        self, http: TestClient, read_client: ReadClient
    ) -> None:
        session = _session(http)
        response = _call(http, session, ACCEPT, "tools/call",
                         {"name": "get_mailing_lists", "arguments": {}})
        assert response.status_code == 401
        assert read_client.calls == []

    def test_valid_session_id_with_wrong_token_is_401(
        self, http: TestClient, read_client: ReadClient
    ) -> None:
        session = _session(http)
        response = _call(http, session, _bearer(OTHER), "tools/list")
        assert response.status_code == 401
        assert read_client.calls == []

    def test_authorized_read_round_trip(self, http: TestClient, read_client: ReadClient) -> None:
        session = _session(http)

        listed = _rpc_result(_call(http, session, _bearer(TOKEN), "tools/list"))
        names = {tool["name"] for tool in listed["result"]["tools"]}
        assert "get_mailing_lists" in names

        called = _rpc_result(_call(http, session, _bearer(TOKEN), "tools/call",
                                   {"name": "get_mailing_lists", "arguments": {}}))
        assert called["result"]["isError"] is False
        assert "Newsletter" in called["result"]["content"][0]["text"]
        assert read_client.calls == ["get_lists"]

    def test_server_reports_its_own_version(self, http: TestClient) -> None:
        response = http.post("/mcp/", json=INIT, headers=_bearer(TOKEN))
        info = _rpc_result(response)["result"]["serverInfo"]
        assert info["version"] == server.get_version()


class TestTransportSecurity:
    def test_slashless_post_redirects_to_slash(self, http: TestClient) -> None:
        response = http.post("/mcp", json=INIT, headers=_bearer(TOKEN), follow_redirects=False)
        assert response.status_code == 307
        assert response.headers["location"].endswith("/mcp/")

    def test_foreign_host_header_is_refused_even_with_a_token(self, http: TestClient) -> None:
        response = http.post("/mcp/", json=INIT, headers={**_bearer(TOKEN), "Host": "evil.example"})
        assert response.status_code == 421
        assert "mcp-session-id" not in response.headers

    def test_foreign_origin_is_refused(self, http: TestClient) -> None:
        response = http.post("/mcp/", json=INIT,
                             headers={**_bearer(TOKEN), "Origin": "https://evil.example"})
        assert response.status_code == 403


class TestNoLeakage:
    def test_rejections_and_logs_never_carry_the_token(
        self, http: TestClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.DEBUG)
        response = http.post("/mcp/", json=INIT, headers=_bearer(OTHER))
        assert OTHER not in response.text
        _session(http)
        assert TOKEN not in caplog.text
        assert OTHER not in caplog.text

    def test_rejections_are_logged_without_anything_the_caller_sent(
        self, http: TestClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        sentinels = {
            "auth": "SENTINEL-AUTH-7f3a91",
            "cookie": "SENTINEL-COOKIE-52be0c",
            "agent": "SENTINEL-AGENT-0d4c77",
            "query": "SENTINEL-QUERY-a8e112",
            "body": "SENTINEL-BODY-c61f05",
        }
        caplog.set_level(logging.DEBUG)
        response = http.post(
            f"/mcp/?code={sentinels['query']}",
            content=json.dumps({**INIT, "method": sentinels["body"]}),
            headers={
                **ACCEPT,
                "Authorization": f"Bearer {sentinels['auth']}",
                "Cookie": f"session={sentinels['cookie']}",
                "User-Agent": sentinels["agent"],
            },
        )
        assert response.status_code == 401
        missing = http.post(f"/mcp/?state={sentinels['query']}", json=INIT, headers=ACCEPT)
        assert missing.status_code == 401

        for name, value in sentinels.items():
            assert value not in caplog.text, f"{name} sentinel reached the log"
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert (
            "rejected request status=401 method=POST path_class=mcp reason=rejected"
            in warnings
        )
        assert (
            "rejected request status=401 method=POST path_class=mcp reason=missing"
            in warnings
        )
        access = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
        assert "request method=POST path_class=mcp status=401" in access

    def test_auth_metrics_count_outcomes_not_tokens(self, http: TestClient) -> None:
        metrics.reset()
        http.post("/mcp/", json=INIT, headers=ACCEPT)
        http.post("/mcp/", json=INIT, headers=_bearer(TOKEN))
        rendered = metrics.render()
        assert 'listmonk_mcp_auth_requests_total{outcome="rejected"} 1' in rendered
        assert 'listmonk_mcp_auth_requests_total{outcome="ok"} 1' in rendered
        assert TOKEN not in rendered
