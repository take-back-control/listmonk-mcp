"""The send gate: no tool makes Listmonk send email.

Each email-producing path, and each way round it that was found, has a test
that the call is refused with nothing sent to Listmonk. "Nothing sent" is
checked two ways: a client double that fails on any call, and, for the
subscriber writes whose safety depends on a read-before-write, the real
ListmonkClient under pytest-httpx, which fails on any request not mocked.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from mcp.server.fastmcp.exceptions import ToolError
from pytest_httpx import HTTPXMock

from listmonk_mcp import metrics, send_gate, server
from listmonk_mcp.client import ListmonkClient
from listmonk_mcp.config import Config

URL = "http://listmonk.test"


class NoCallClient:
    """Any attribute access is a Listmonk call, and a test failure."""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"refused tool reached Listmonk: {name}")


@pytest.fixture
def no_call(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "get_client", lambda: NoCallClient())


@pytest.fixture
async def real_client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ListmonkClient]:
    """The real client, its transport under pytest-httpx. connect() is skipped
    because it health-checks Listmonk; the request path is the real one."""
    client = ListmonkClient(Config(url=URL, username="stub", password="token", max_retries=0))
    client._client = httpx.AsyncClient()
    monkeypatch.setattr(server, "get_client", lambda: client)
    yield client
    await client.close()


async def _refused(tool: str, args: dict[str, Any]) -> str:
    with pytest.raises(ToolError) as caught:
        await server.mcp.call_tool(tool, args)
    text = str(caught.value)
    assert "Refused: this server does not send email" in text
    assert "Nothing was sent" in text
    return text


def _text(result: Any) -> str:
    content, _ = result
    return "\n".join(block.text for block in content if hasattr(block, "text"))


SENDING_TOOLS = [
    ("send_campaign", {"campaign_id": 316, "subject": "Issue 41"}),
    ("schedule_campaign", {"campaign_id": 316, "send_at": "2026-10-30T01:00:00Z", "subject": "Issue 41"}),
    ("test_campaign", {"campaign_id": 316, "subscribers": ["a@example.test"]}),
    # change_campaign_status is the same request send_campaign makes; every
    # spelling Listmonk would accept, and those it would after trimming.
    ("change_campaign_status", {"campaign_id": 316, "status": "running", "subject": "Issue 41"}),
    ("change_campaign_status", {"campaign_id": 316, "status": "scheduled"}),
    ("change_campaign_status", {"campaign_id": 316, "status": "Running"}),
    ("change_campaign_status", {"campaign_id": 316, "status": " RUNNING "}),
    ("change_campaign_status", {"campaign_id": 316, "status": "scheduled\n"}),
]


class TestEveryEmailPathIsRefused:
    @pytest.mark.parametrize(("tool", "args"), SENDING_TOOLS,
                             ids=[f"{t}-{a.get('status', '')!r}" for t, a in SENDING_TOOLS])
    async def test_refused_before_any_listmonk_call(
        self, no_call: None, tool: str, args: dict[str, Any]
    ) -> None:
        await _refused(tool, args)

    async def test_refusal_never_echoes_recipient_addresses(self, no_call: None) -> None:
        text = await _refused(
            "test_campaign", {"campaign_id": 1, "subscribers": ["secret.person@example.test"]}
        )
        assert "secret.person" not in text

    async def test_refusals_are_counted_by_action_only(self, no_call: None) -> None:
        metrics.reset()
        await _refused("send_campaign", {"campaign_id": 316, "subject": "Issue 41"})
        rendered = metrics.render()
        assert 'listmonk_mcp_send_gate_decisions_total{action="send",outcome="refused"} 1' in rendered
        assert "316" not in rendered

    def test_there_is_no_enabled_path(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # No environment variable, flag or argument turns sending on for a
        # caller without the send identity (tests/test_approved_send.py).
        for name in ("LISTMONK_MCP_SEND_ENABLED", "LISTMONK_MCP_SEND_GATE_KEY", "PRODUCTION_SEND_KEY"):
            monkeypatch.setenv(name, "true")
        with pytest.raises(send_gate.SendRefused):
            send_gate.check("send", "campaign 1")

    def test_sending_tools_take_no_confirmation_argument(self) -> None:
        # A caller-supplied argument is not an authorization; there is none.
        for tool in ("send_campaign", "schedule_campaign", "change_campaign_status", "test_campaign"):
            params = server.mcp._tool_manager.get_tool(tool).parameters["properties"]
            assert not {"confirmation", "force", "confirm"} & set(params)


class TestStoppingMailIsNotGated:
    @pytest.mark.parametrize("status", ["paused", "cancelled", "draft"])
    async def test_pause_cancel_draft_reach_listmonk(
        self, real_client: ListmonkClient, httpx_mock: HTTPXMock, status: str
    ) -> None:
        httpx_mock.add_response(method="PUT", url=f"{URL}/api/campaigns/316/status",
                                json={"data": {}}, match_json={"status": status})
        result = await server.mcp.call_tool("change_campaign_status",
                                            {"campaign_id": 316, "status": status})
        assert f"status to '{status}'" in _text(result)


class TestSubscriberWritesUseSafeRequests:
    """The requests that replaced the old ones, as Listmonk v6.1.0 needs them."""

    async def test_add_creates_without_lists_then_subscribes_via_manage(
        self, real_client: ListmonkClient, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(method="POST", url=f"{URL}/api/subscribers", json={"data": {"id": 40}},
                                match_json={"email": "a@example.test", "name": "a", "status": "enabled",
                                            "lists": [], "attribs": {}, "preconfirm_subscriptions": True})
        httpx_mock.add_response(method="PUT", url=f"{URL}/api/subscribers/lists", json={"data": True},
                                match_json={"ids": [40], "action": "add", "target_list_ids": [1, 2],
                                            "status": "unconfirmed"})
        httpx_mock.add_response(method="GET", url=f"{URL}/api/lists?per_page=all", json={"data": {"results": [
            {"id": 1, "optin": "single"}, {"id": 2, "optin": "double"}, {"id": 3, "optin": "double"}]}})
        text = _text(await server.mcp.call_tool(
            "add_subscriber", {"email": "a@example.test", "name": "a", "lists": [1, 2]}))
        assert "ID: 40" in text and "no opt-in email was sent" in text
        assert text.endswith("nothing is sent until confirmed: list 2")

    async def test_add_with_preconfirm_subscribes_confirmed(
        self, real_client: ListmonkClient, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(method="POST", url=f"{URL}/api/subscribers", json={"data": {"id": 41}})
        httpx_mock.add_response(method="PUT", url=f"{URL}/api/subscribers/lists", json={"data": True},
                                match_json={"ids": [41], "action": "add", "target_list_ids": [2],
                                            "status": "confirmed"})
        await server.mcp.call_tool("add_subscriber", {"email": "b@example.test", "name": "b",
                                                      "lists": [2], "preconfirm": True})

    async def test_update_lists_adds_and_removes_via_manage_only(
        self, real_client: ListmonkClient, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(method="GET", url=f"{URL}/api/subscribers/7", json={"data": {
            "id": 7, "lists": [{"id": 1, "subscription_status": "confirmed"},
                               {"id": 3, "subscription_status": "unconfirmed"}]}})
        httpx_mock.add_response(method="PUT", url=f"{URL}/api/subscribers/lists", json={"data": True},
                                match_json={"ids": [7], "action": "add", "target_list_ids": [2],
                                            "status": "unconfirmed"})
        httpx_mock.add_response(method="PUT", url=f"{URL}/api/subscribers/lists", json={"data": True},
                                match_json={"ids": [7], "action": "remove", "target_list_ids": [3]})
        result = await server.mcp.call_tool("update_subscriber", {"subscriber_id": 7, "lists": [1, 2]})
        assert "updated subscriber 7" in _text(result)

    async def test_update_to_empty_lists_removes_visible_lists_without_a_patch(
        self, real_client: ListmonkClient, httpx_mock: HTTPXMock
    ) -> None:
        # A PATCH with lists=[] and no preconfirm makes the opt-in hook select
        # every subscription, hidden lists too.
        httpx_mock.add_response(method="GET", url=f"{URL}/api/subscribers/7", json={"data": {
            "id": 7, "lists": [{"id": 1, "subscription_status": "unconfirmed"}]}})
        httpx_mock.add_response(method="PUT", url=f"{URL}/api/subscribers/lists", json={"data": True},
                                match_json={"ids": [7], "action": "remove", "target_list_ids": [1]})
        result = await server.mcp.call_tool("update_subscriber", {"subscriber_id": 7, "lists": []})
        assert "updated subscriber 7" in _text(result)

    async def test_update_without_lists_is_a_patch_that_keeps_lists_and_sends_no_optin(
        self, real_client: ListmonkClient, httpx_mock: HTTPXMock
    ) -> None:
        # The old PUT without lists deleted every subscription (measured).
        httpx_mock.add_response(method="PATCH", url=f"{URL}/api/subscribers/7", json={"data": {}},
                                match_json={"name": "New", "preconfirm_subscriptions": True})
        await server.mcp.call_tool("update_subscriber", {"subscriber_id": 7, "name": "New"})

    @pytest.mark.parametrize("status", ["enabled", "disabled", " Disabled "])
    async def test_status_change_is_a_patch_without_lists(
        self, real_client: ListmonkClient, httpx_mock: HTTPXMock, status: str
    ) -> None:
        httpx_mock.add_response(method="PATCH", url=f"{URL}/api/subscribers/7", json={"data": {}},
                                match_json={"status": status.strip().lower(),
                                            "preconfirm_subscriptions": True})
        await server.mcp.call_tool("change_subscriber_status",
                                   {"subscriber_id": 7, "status": status})

    async def test_blocklisting_uses_the_blocklist_endpoint(
        self, real_client: ListmonkClient, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(method="GET", url=f"{URL}/api/subscribers/7", json={"data": {"id": 7}})
        httpx_mock.add_response(method="PUT", url=f"{URL}/api/subscribers/7/blocklist",
                                json={"data": True})
        await server.mcp.call_tool("change_subscriber_status",
                                   {"subscriber_id": 7, "status": "blocklisted"})

    async def test_patch_add_uses_the_list_management_endpoint(
        self, real_client: ListmonkClient, httpx_mock: HTTPXMock
    ) -> None:
        # The old PATCH {"action": ...} changed nothing and re-sent opt-in mail.
        httpx_mock.add_response(method="PUT", url=f"{URL}/api/subscribers/lists", json={"data": True},
                                match_json={"ids": [7], "action": "add", "target_list_ids": [2],
                                            "status": "unconfirmed"})
        httpx_mock.add_response(method="GET", url=f"{URL}/api/subscribers/7", json={"data": {
            "id": 7, "lists": [{"id": 2, "name": "News", "subscription_status": "unconfirmed"}]}})
        result = await server.mcp.call_tool("patch_subscriber", {
            "subscriber_id": 7, "action": "add", "target_list_ids": [2], "status": "unconfirmed"})
        assert _text(result).endswith("(action=add, lists [2]) | Lists: 2 (News) unconfirmed")

    async def test_a_patch_is_done_even_if_its_result_cannot_be_read(
        self, real_client: ListmonkClient, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(method="PUT", url=f"{URL}/api/subscribers/lists", json={"data": True})
        httpx_mock.add_response(method="GET", url=f"{URL}/api/subscribers/7", status_code=400, json={"message": "no"})
        result = await server.mcp.call_tool("patch_subscriber", {
            "subscriber_id": 7, "action": "add", "target_list_ids": [2], "status": "confirmed"})
        assert _text(result).endswith("(action=add, lists [2])")

    async def test_patch_enable_is_a_patch_without_lists(
        self, real_client: ListmonkClient, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(method="PATCH", url=f"{URL}/api/subscribers/7", json={"data": {}},
                                match_json={"status": "enabled", "preconfirm_subscriptions": True})
        await server.mcp.call_tool("patch_subscriber", {"subscriber_id": 7, "action": "enable"})

    async def test_patch_unknown_action_is_refused_without_a_request(self, no_call: None) -> None:
        with pytest.raises(ToolError, match="unknown action"):
            await server.mcp.call_tool("patch_subscriber", {"subscriber_id": 7, "action": "send"})


class TestSettingsAndPathBypasses:
    @pytest.mark.parametrize(
        ("tool", "args"),
        [
            ("update_setting", {"key": "../campaigns/316/status", "value": {"status": "running"}}),
            ("update_setting", {"key": "app.root_url/../../campaigns/316/status", "value": {}}),
            ("update_setting", {"key": "%2e%2e/campaigns/316/status", "value": {}}),
            ("gc_subscribers", {"gc_type": "../../campaigns/316/status"}),
            ("gc_campaign_analytics", {"analytics_type": "../../subscribers/query/delete", "before": "x"}),
            ("get_campaign_analytics", {"analytics_type": "../316/status", "campaign_ids": [316],
                                        "from_date": "x", "to_date": "x"}),
        ],
        ids=["dotdot", "nested-dotdot", "percent-encoded", "gc-type", "gc-analytics", "analytics"],
    )
    async def test_interpolated_arguments_cannot_reach_another_endpoint(
        self, real_client: ListmonkClient, httpx_mock: HTTPXMock, tool: str, args: dict[str, Any]
    ) -> None:
        with pytest.raises(ToolError, match="invalid|refused request path"):
            await server.mcp.call_tool(tool, args)
        assert httpx_mock.get_requests() == []

    @pytest.mark.parametrize("key", [
        "smtp", "messengers", "security.oidc", "appearance.admin.custom_js",
        "appearance.public.custom_js",
        "bounce.enabled", "bounce.webhooks_enabled", "bounce.sendgrid_key", "bounce.sendgrid_enabled",
        "bounce.ses_enabled", "bounce.azure", "bounce.postmark", "bounce.forwardemail",
        "bounce.lettermint", "bounce.mailboxes", "bounce.actions", "upload.provider",
        "upload.filesystem.upload_path", "upload.s3.url", "upload.extensions", "app.concurrency",
        "app.message_rate",
    ])
    async def test_settings_for_the_admin_pages_are_refused(
        self, real_client: ListmonkClient, httpx_mock: HTTPXMock, key: str
    ) -> None:
        with pytest.raises(ToolError, match="is changed in the Listmonk admin pages"):
            await server.mcp.call_tool("update_setting", {"key": key, "value": "x"})
        assert httpx_mock.get_requests() == []

    async def test_a_legitimate_settings_key_still_works(
        self, real_client: ListmonkClient, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(method="GET", url=f"{URL}/api/settings",
                                json={"data": {"app.site_name": "Old"}})
        httpx_mock.add_response(method="PUT", url=f"{URL}/api/settings/app.site_name",
                                json={"data": True})
        result = await server.mcp.call_tool("update_setting",
                                            {"key": "app.site_name", "value": "Newsletter"})
        assert "Error" not in _text(result)



SUBSCRIBER_WRITES = [
    ("add_subscriber", {"email": "a@example.test", "name": "a", "lists": [1, 2]}),
    ("add_subscriber", {"email": "a@example.test", "name": "a", "lists": [2], "preconfirm": False}),
    ("add_subscribers", {"people": [{"email": "a@example.test", "name": "a"}], "lists": [1, 2]}),
    ("update_subscriber", {"subscriber_id": 7, "name": "n", "lists": [1, 2, 9]}),
    ("update_subscriber", {"subscriber_id": 7, "lists": []}),
    ("update_subscribers", {"subscriber_ids": [7, 8], "attributes": {"x": 1}}),
    ("update_subscriber", {"subscriber_id": 7, "status": "enabled", "attributes": {"x": 1}}),
    ("change_subscriber_status", {"subscriber_id": 7, "status": "disabled"}),
    ("patch_subscriber", {"subscriber_id": 7, "action": "add", "target_list_ids": [2], "status": "unconfirmed"}),
    ("patch_subscriber", {"subscriber_id": 7, "action": "enable"}),
    ("manage_subscriber_lists", {"subscriber_ids": [7], "target_list_ids": [2], "action": "add"}),
]


class TestOptinHookNeverRuns:
    """A check before the write would race a list switching to double opt-in, so
    there is none. Listmonk v6.1.0 runs its opt-in hook
    only for a subscriber POST/PUT/PATCH without preconfirm, so every such
    request carries preconfirm and no lists, and membership changes only
    through PUT /api/subscribers/lists, which never runs it."""

    @pytest.mark.parametrize(("tool", "args"), SUBSCRIBER_WRITES,
                             ids=[f"{t}-{i}" for i, (t, _) in enumerate(SUBSCRIBER_WRITES)])
    async def test_no_request_can_trigger_the_optin_hook(
        self, real_client: ListmonkClient, httpx_mock: HTTPXMock, tool: str, args: dict[str, Any]
    ) -> None:
        def reply(request: httpx.Request) -> httpx.Response:
            if request.method == "GET":
                return httpx.Response(200, json={"data": {"id": 7, "lists": [
                    {"id": 1, "subscription_status": "unconfirmed"},
                    {"id": 5, "subscription_status": "unconfirmed"}]}})
            return httpx.Response(200, json={"data": {"id": 7}})

        httpx_mock.add_callback(reply, is_reusable=True)
        result = await server.mcp.call_tool(tool, args)
        assert "Error" not in _text(result)

        hook_paths = re.compile(rf"^{re.escape(URL)}/api/subscribers(/\d+)?$")
        writes = [r for r in httpx_mock.get_requests() if r.method in ("POST", "PUT", "PATCH")]
        assert writes, "the tool made no write"
        for request in writes:
            if hook_paths.match(str(request.url)):
                body = json.loads(request.content)
                assert body.get("preconfirm_subscriptions") is True, (tool, body)
                assert not body.get("lists"), (tool, body)
            else:
                assert str(request.url) == f"{URL}/api/subscribers/lists", (tool, str(request.url))


OWN = "mailowner@example.org"


@pytest.fixture
def allow_list(monkeypatch: pytest.MonkeyPatch) -> None:
    """A deployment with the operator's own address allow-listed for test sends."""
    config = Config(url=URL, username="stub", password="token", test_recipients=" Mailowner@Example.Org ")
    monkeypatch.setattr(server, "_config", config)


class RecordingClient:
    """Records test_campaign calls; any other Listmonk call fails the test."""

    def __init__(self) -> None:
        self.tests: list[tuple[int, list[str]]] = []

    async def get_subscriber_by_email(self, email: str) -> dict[str, Any]:
        return {"data": {"email": email}}

    async def test_campaign(self, campaign_id: int, subscribers: list[str]) -> dict[str, Any]:
        self.tests.append((campaign_id, subscribers))
        return {"data": True}

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"unexpected Listmonk call: {name}")


class TestTestSendToOwnAddresses:
    """A test send to the operator's own addresses is always allowed;
    everything else stays refused."""

    async def test_allow_listed_recipient_reaches_listmonk_normalised(
        self, allow_list: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = RecordingClient()
        monkeypatch.setattr(server, "get_client", lambda: client)
        metrics.reset()
        result = await server.mcp.call_tool(
            "test_campaign", {"campaign_id": 316, "subscribers": [" MAILOWNER@example.org", OWN]})
        assert "Successfully queued" in _text(result)
        assert client.tests == [(316, [OWN])]
        assert 'send_gate_decisions_total{action="test",outcome="allowed"} 1' in metrics.render()

    @pytest.mark.parametrize("subscribers", [
        ["someone@example.test"],
        [OWN, "someone@example.test"],
        ["mailowner@example.org.example.test"],
        ["mailowner@example.or"],
        [],
    ])
    async def test_any_other_recipient_refuses_the_whole_test(
        self, allow_list: None, no_call: None, subscribers: list[str]
    ) -> None:
        with pytest.raises(ToolError) as caught:
            await server.mcp.call_tool("test_campaign", {"campaign_id": 316, "subscribers": subscribers})
        text = str(caught.value)
        assert "Nothing was sent" in text
        assert "someone" not in text and "mailowner" not in text.lower()

    async def test_without_allow_list_tests_stay_refused(
        self, no_call: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(server, "_config", Config(url=URL, username="stub", password="token"))
        await _refused("test_campaign", {"campaign_id": 316, "subscribers": [OWN]})

    @pytest.mark.parametrize(("tool", "args"),
                             [(t, a) for t, a in SENDING_TOOLS if t != "test_campaign"],
                             ids=[f"{t}-{a.get('status', '')!r}" for t, a in SENDING_TOOLS
                                  if t != "test_campaign"])
    async def test_allow_list_opens_nothing_else(
        self, allow_list: None, no_call: None, tool: str, args: dict[str, Any]
    ) -> None:
        await _refused(tool, args)

    @pytest.mark.parametrize("value", ["mail owner@example.org", "mailowner", "a@b@c"])
    def test_config_rejects_anything_but_plain_addresses(self, value: str) -> None:
        with pytest.raises(ValueError):
            Config(url=URL, username="stub", password="token", test_recipients=value)
