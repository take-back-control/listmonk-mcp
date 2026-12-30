"""Approved campaign sends: only the separate send
identity, only for the campaign named by id and exact subject, only to the
configured send lists, only from a startable state. Everything else stays
refused with nothing sent.

Every test drives the real public ASGI app through the real MCP session
manager, so the identity comes from the request's bearer token exactly as in
production. Only the Listmonk client is a double.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from mcp.server.fastmcp.exceptions import ToolError
from starlette.testclient import TestClient
from test_auth import ACCEPT, HOST, _call, _rpc_result, _session

from listmonk_mcp import auth, server
from listmonk_mcp.client import ListmonkClient
from listmonk_mcp.config import Config

READ_TOKEN = "read-token-0123456789abcdef0123456789abcdef"
SEND_TOKEN = "send-token-0123456789abcdef0123456789abcdef"
SUBJECT = "Issue 44, 2026 – The certificate your git trusts"


class SendClient:
    """Listmonk double: one campaign to read, and a record of every status
    request. Any other call fails the test."""

    def __init__(self) -> None:
        self.campaign: dict[str, Any] = {
            "id": 344, "subject": SUBJECT, "status": "draft", "lists": [{"id": 3, "name": "Newsletter"}],
        }
        self.reads = 0
        self.sent: list[tuple[str, int, Any]] = []

    async def get_campaign(self, campaign_id: int) -> dict[str, Any]:
        self.reads += 1
        return {"data": {**self.campaign, "id": campaign_id}}

    async def _ask(self, campaign_id: int, gate: tuple[Any, ...]) -> None:
        for approve in gate:
            approve((await self.get_campaign(campaign_id))["data"])

    async def send_campaign(self, campaign_id: int, *gate: Any) -> dict[str, Any]:
        await self._ask(campaign_id, gate)
        self.sent.append(("send", campaign_id, None))
        return {"data": True}

    async def schedule_campaign(self, campaign_id: int, send_at: str, *gate: Any) -> dict[str, Any]:
        await self._ask(campaign_id, gate)
        self.sent.append(("schedule", campaign_id, send_at))
        return {"data": True}

    async def change_campaign_status(self, campaign_id: int, status: str, *gate: Any) -> dict[str, Any]:
        await self._ask(campaign_id, gate)
        self.sent.append(("status", campaign_id, status))
        return {"data": True}

    async def archive_campaign(self, campaign_id: int, *, archive: bool, **_: Any) -> dict[str, Any]:
        self.sent.append(("archive", campaign_id, archive))
        return {"data": True}

    async def close(self) -> None:
        pass

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"unexpected Listmonk call {name}")


@pytest.fixture(autouse=True)
def _fresh_sse_exit_event() -> Iterator[None]:
    from sse_starlette.sse import AppStatus

    AppStatus.should_exit_event = None
    yield
    AppStatus.should_exit_event = None


@pytest.fixture
def send_client(monkeypatch: pytest.MonkeyPatch) -> SendClient:
    client = SendClient()

    async def fake_create(_config: Any) -> SendClient:
        return client

    monkeypatch.setattr(server, "create_client", fake_create)
    monkeypatch.setenv("LISTMONK_MCP_URL", "http://listmonk.invalid")
    monkeypatch.setenv("LISTMONK_MCP_USERNAME", "u")
    monkeypatch.setenv("LISTMONK_MCP_PASSWORD", "p")
    monkeypatch.setenv("LISTMONK_MCP_SEND_LISTS", "3")
    monkeypatch.setenv(server.ENV_ALLOWED_HOSTS, HOST)
    return client


def _app() -> Any:
    settings = auth.AuthSettings(
        digests=(bytes.fromhex(auth.token_digest(READ_TOKEN)),),
        send_digests=(bytes.fromhex(auth.token_digest(SEND_TOKEN)),),
    )
    return server.create_http_app(auth_settings=settings)


@pytest.fixture
def http(send_client: SendClient) -> Iterator[TestClient]:
    with TestClient(_app(), base_url=f"http://{HOST}") as client:
        yield client


def _tool(http: TestClient, token: str, name: str, arguments: dict[str, Any]) -> tuple[bool, str]:
    """(is_error, text) of one tool call made with ``token``."""
    session = _session(http, token)
    headers = {**ACCEPT, "Authorization": f"Bearer {token}"}
    response = _call(http, session, headers, "tools/call", {"name": name, "arguments": arguments})
    assert response.status_code == 200, response.text
    result = _rpc_result(response)["result"]
    text = "\n".join(block.get("text", "") for block in result["content"])
    return bool(result.get("isError")), text


SEND = ("send_campaign", {"campaign_id": 344, "subject": SUBJECT})
SCHEDULE = ("schedule_campaign", {"campaign_id": 344, "send_at": "2026-10-31T01:00:00Z", "subject": SUBJECT})
RUNNING = ("change_campaign_status", {"campaign_id": 344, "status": "running", "subject": SUBJECT})
SCHEDULED = ("change_campaign_status", {"campaign_id": 344, "status": " Scheduled ", "subject": SUBJECT})
CAMPAIGN_PATHS = [SEND, SCHEDULE, RUNNING, SCHEDULED]
EXPECTED = {
    "send_campaign": ("send", 344, None),
    "schedule_campaign": ("schedule", 344, "2026-10-31T01:00:00Z"),
}
IDS = ["send", "schedule", "status-running", "status-scheduled"]


def _expected(name: str, args: dict[str, Any]) -> tuple[str, int, Any]:
    if name == "change_campaign_status":
        return ("status", 344, args["status"].strip().lower())
    return EXPECTED[name]


class TestSendIdentityApproved:
    @pytest.mark.parametrize(("name", "args"), CAMPAIGN_PATHS, ids=IDS)
    def test_send_identity_starts_the_named_campaign(
        self, http: TestClient, send_client: SendClient, name: str, args: dict[str, Any]
    ) -> None:
        is_error, text = _tool(http, SEND_TOKEN, name, args)
        assert not is_error, text
        assert send_client.sent == [_expected(name, args)]


class TestEverythingElseRefused:
    @pytest.mark.parametrize(("name", "args"), CAMPAIGN_PATHS, ids=IDS)
    def test_read_identity_never_sends_or_reads(
        self, http: TestClient, send_client: SendClient, name: str, args: dict[str, Any]
    ) -> None:
        is_error, text = _tool(http, READ_TOKEN, name, args)
        assert is_error and "Nothing was sent" in text
        assert send_client.sent == [] and send_client.reads == 0

    @pytest.mark.parametrize(("name", "args"), CAMPAIGN_PATHS, ids=IDS)
    def test_wrong_subject(self, http: TestClient, send_client: SendClient,
                           name: str, args: dict[str, Any]) -> None:
        is_error, text = _tool(http, SEND_TOKEN, name, {**args, "subject": "Issue 43, 2026"})
        assert is_error and "subject" in text and send_client.sent == []

    @pytest.mark.parametrize(("name", "args"), CAMPAIGN_PATHS, ids=IDS)
    def test_list_not_allowed(self, http: TestClient, send_client: SendClient,
                              name: str, args: dict[str, Any]) -> None:
        send_client.campaign["lists"] = [{"id": 3}, {"id": 4}]
        is_error, text = _tool(http, SEND_TOKEN, name, args)
        assert is_error and "list" in text and send_client.sent == []

    @pytest.mark.parametrize("status", ["finished", "running", "cancelled"])
    def test_not_startable(self, http: TestClient, send_client: SendClient, status: str) -> None:
        send_client.campaign["status"] = status
        is_error, text = _tool(http, SEND_TOKEN, *SEND)
        assert is_error and f"already {status}" in text and send_client.sent == []

    @pytest.mark.parametrize(("name", "args"), CAMPAIGN_PATHS, ids=IDS)
    def test_a_scheduled_campaign_goes_back_to_draft_first(
        self, http: TestClient, send_client: SendClient, name: str, args: dict[str, Any]
    ) -> None:
        # Listmonk refuses all of these too, but schedule_campaign had already
        # saved the new date by then.
        send_client.campaign["status"] = "scheduled"
        is_error, text = _tool(http, SEND_TOKEN, name, args)
        assert is_error and "set its status to draft first" in text and send_client.sent == []

    def test_a_deleted_list_is_named_as_the_reason(
        self, http: TestClient, send_client: SendClient
    ) -> None:
        send_client.campaign["lists"] = [{"id": 3, "name": "a"}, {"id": None, "name": "gone"}]
        is_error, text = _tool(http, SEND_TOKEN, *SEND)
        assert is_error and "deleted list" in text and send_client.sent == []

    def test_status_change_without_subject(self, http: TestClient, send_client: SendClient) -> None:
        is_error, _ = _tool(http, SEND_TOKEN, "change_campaign_status", {"campaign_id": 344, "status": "running"})
        assert is_error and send_client.sent == []

    def test_no_send_lists_configured(self, monkeypatch: pytest.MonkeyPatch, send_client: SendClient) -> None:
        monkeypatch.setenv("LISTMONK_MCP_SEND_LISTS", "")
        with TestClient(_app(), base_url=f"http://{HOST}") as http:
            is_error, text = _tool(http, SEND_TOKEN, *SEND)
        assert is_error and "Nothing was sent" in text
        assert send_client.sent == [] and send_client.reads == 0


class TestIdentitySettings:
    def test_send_token_must_differ_from_read_token(self) -> None:
        digest = bytes.fromhex(auth.token_digest(READ_TOKEN))
        with pytest.raises(auth.AuthConfigError):
            auth.AuthSettings(digests=(digest,), send_digests=(digest,))

    def test_send_digests_come_from_their_own_variable(self) -> None:
        settings = auth.settings_from_env({
            auth.ENV_TOKEN_SHA256: auth.token_digest(READ_TOKEN),
            auth.ENV_SEND_TOKEN_SHA256: auth.token_digest(SEND_TOKEN),
        })
        assert settings.send_digests == (bytes.fromhex(auth.token_digest(SEND_TOKEN)),)

    def test_send_token_alone_does_not_start_the_server(self) -> None:
        with pytest.raises(auth.AuthConfigError):
            auth.settings_from_env({auth.ENV_SEND_TOKEN_SHA256: auth.token_digest(SEND_TOKEN)})

    def test_plaintext_send_token_is_rejected(self) -> None:
        with pytest.raises(auth.AuthConfigError) as caught:
            auth.settings_from_env({auth.ENV_TOKEN_SHA256: auth.token_digest(READ_TOKEN),
                                    auth.ENV_SEND_TOKEN_SHA256: SEND_TOKEN})
        assert SEND_TOKEN not in str(caught.value)


class TestArchive:
    @pytest.mark.parametrize(
        ("token", "archive", "allowed"),
        [(READ_TOKEN, True, False), (READ_TOKEN, False, True), (SEND_TOKEN, True, True)],
        ids=["read-publish", "read-remove", "send-publish"],
    )
    def test_only_the_send_identity_publishes(
        self, http: TestClient, send_client: SendClient, token: str, archive: bool, allowed: bool
    ) -> None:
        is_error, _ = _tool(http, token, "archive_campaign", {"campaign_id": 344, "archive": archive})
        assert is_error is not allowed
        assert send_client.sent == ([("archive", 344, archive)] if allowed else [])


@pytest.mark.parametrize(("tool", "args"), [
    ("send_campaign", ()), ("schedule_campaign", ("2030-01-01T00:00:00Z",)), ("change_campaign_status", ("scheduled",)),
])
async def test_a_list_swapped_in_at_the_last_moment_is_not_sent_to(
    monkeypatch: pytest.MonkeyPatch, tool: str, args: tuple[str, ...]
) -> None:
    camp: dict[str, Any] = {
        "id": 9, "name": "n", "subject": SUBJECT, "status": "draft", "send_at": None,
        "lists": [{"id": 3}], "media": [], "attribs": {}, "body": "b", "content_type": "html",
    }
    started: list[Any] = []

    async def listmonk(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.01)
        path = request.url.path
        if path == "/api/lists":
            return httpx.Response(200, json={"data": {"results": [{"id": 3}, {"id": 8}]}})
        if path.endswith("/preview"):
            return httpx.Response(200, text="<p>x</p>")
        if path.endswith("/status"):
            started.append(camp["lists"])
        elif request.method == "PUT":
            camp["lists"] = [{"id": i} for i in json.loads(request.content)["lists"]]
        return httpx.Response(200, json={"data": dict(camp)})

    config = Config(url="http://listmonk.test", username="s", password="t", max_retries=0, send_lists="3")
    client = ListmonkClient(config)
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(listmonk))
    monkeypatch.setattr(server, "get_client", lambda: client)
    monkeypatch.setattr(server, "_config", config)
    monkeypatch.setattr(server, "_is_sender", lambda ctx: True)
    call = getattr(server, tool)(9, *args, subject=SUBJECT, ctx=None)
    _, refused = await asyncio.gather(server.update_campaign(9, lists=[8]), call, return_exceptions=True)
    assert isinstance(refused, ToolError) and "may not be sent to: " in str(refused)
    assert "LISTMONK_MCP_SEND_LISTS" in str(refused)
    assert started == []
