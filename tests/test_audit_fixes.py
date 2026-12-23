"""Regression tests for tools that failed, leaked internals or changed too much.

* Unexpected errors returned the Python traceback to the caller.
* get_subscriber_activity iterated a dict and crashed for every subscriber.
* serverInfo.version reported the MCP library's version.
* The destructive and body-replace tools had no tests; these pin each one to
  exactly the request it makes, and the body-replace tools to a body-only
  update.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from mcp.server.fastmcp.exceptions import ToolError
from pytest_httpx import HTTPXMock

from listmonk_mcp import metrics, server
from listmonk_mcp.client import ListmonkClient
from listmonk_mcp.config import Config
from listmonk_mcp.exceptions import safe_execute_async

URL = "http://listmonk.test"


def _text(result: Any) -> str:
    content, _ = result
    return "\n".join(block.text for block in content if hasattr(block, "text"))


@pytest.fixture
async def real_client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ListmonkClient]:
    client = ListmonkClient(Config(url=URL, username="stub", password="token", max_retries=0))
    client._client = httpx.AsyncClient()
    monkeypatch.setattr(server, "get_client", lambda: client)
    yield client
    await client.close()


class TestNoTracebackLeak:
    async def test_unexpected_error_returns_a_reference_not_internals(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        async def boom() -> str:
            raise KeyError("/app/.venv/secret-internal-path")

        caplog.set_level(logging.ERROR)
        with pytest.raises(ToolError) as caught:
            await safe_execute_async(boom)
        text = str(caught.value)

        assert text.startswith("unexpected server error (ref ")
        assert "Traceback" not in text
        assert "secret-internal-path" not in text
        assert "KeyError" not in text
        # The detail is kept, server-side, under the same reference.
        ref = text.rsplit("ref ", 1)[1].rstrip(")")
        assert ref in caplog.text
        assert "secret-internal-path" in caplog.text

    async def test_a_deliberate_refusal_is_not_swallowed(self) -> None:
        async def refuse() -> str:
            raise ToolError("refused")

        with pytest.raises(ToolError):
            await safe_execute_async(refuse)

    async def test_a_listmonk_failure_is_an_error_with_listmonks_reason(
        self, real_client: ListmonkClient, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(method="DELETE", url=f"{URL}/api/campaigns/9", status_code=404,
                                json={"message": "Campaign not found"})
        metrics.reset()
        with pytest.raises(ToolError, match="Campaign not found"):
            await server.create_http_server().call_tool("delete_campaign", {"campaign_id": 9})
        assert 'tool="delete_campaign",outcome="error"} 1' in metrics.render()

    async def test_a_subscriber_left_without_lists_is_an_error(
        self, real_client: ListmonkClient, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(method="POST", url=f"{URL}/api/subscribers",
                                json={"data": {"id": 7}})
        httpx_mock.add_response(method="PUT", url=f"{URL}/api/subscribers/lists", status_code=400,
                                json={"message": "Invalid list"})
        with pytest.raises(ToolError, match=r"Created subscriber .*ID: 7.*Invalid list"):
            await server.mcp.call_tool(
                "add_subscriber", {"email": "a@example.test", "name": "a", "lists": [99]})

    async def test_the_live_crash_now_answers_cleanly(
        self, real_client: ListmonkClient, httpx_mock: HTTPXMock
    ) -> None:
        # What production returned for a subscriber with no activity: a dict
        # the old code iterated, crashing with a traceback.
        httpx_mock.add_response(method="GET", url=f"{URL}/api/subscribers/5/activity",
                                json={"data": {"campaign_views": None, "link_clicks": None}})
        text = _text(await server.mcp.call_tool("get_subscriber_activity", {"subscriber_id": 5}))
        assert text == "No activity recorded for subscriber 5"


class TestSubscriberActivity:
    async def test_views_and_clicks_are_listed(
        self, real_client: ListmonkClient, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(method="GET", url=f"{URL}/api/subscribers/5/activity", json={"data": {
            "campaign_views": [{"id": 316, "subject": "Issue 41", "view_count": 2,
                                "last_viewed_at": "2026-10-10T01:00:00Z"}],
            "link_clicks": [{"url": "https://example.test/a", "campaign_id": 316,
                             "click_count": 1, "last_clicked_at": "2026-10-10T01:05:00Z"}],
        }})
        text = _text(await server.mcp.call_tool("get_subscriber_activity", {"subscriber_id": 5}))
        assert "Campaign views (1):" in text and "Issue 41" in text and "2 views" in text
        assert "Link clicks (1):" in text and "https://example.test/a" in text

    async def test_an_unexpected_shape_is_reported_not_iterated(
        self, real_client: ListmonkClient, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(method="GET", url=f"{URL}/api/subscribers/5/activity",
                                json={"data": {"campaign_views": "nope", "link_clicks": []}})
        text = _text(await server.mcp.call_tool("get_subscriber_activity", {"subscriber_id": 5}))
        assert text == "Unexpected activity format for subscriber 5"


async def test_a_subscriber_id_can_be_found(
    real_client: ListmonkClient, httpx_mock: HTTPXMock
) -> None:
    row = {"id": 5, "email": "a@example.test", "name": "Ada", "status": "enabled"}
    httpx_mock.add_response(json={"data": {"results": [row], "total": 1}}, is_reusable=True)
    listed = _text(await server.mcp.call_tool("get_list_subscribers_tool", {"list_id": 1}))
    assert "- ID: 5 | a@example.test | Ada | Status: enabled" in listed
    found = _text(await server.mcp.call_tool("get_subscriber_by_email", {"email": "a@example.test"}))
    assert "**ID:** 5" in found


class TestVersion:
    def test_production_and_http_servers_report_the_package_version(self) -> None:
        for built in (server.create_production_server(), server.create_http_server()):
            assert built._mcp_server.version == server.get_version()


DESTRUCTIVE = [
    ("remove_subscriber", {"subscriber_id": 7}, "DELETE", f"{URL}/api/subscribers/7"),
    ("delete_campaign", {"campaign_id": 9}, "DELETE", f"{URL}/api/campaigns/9"),
    ("delete_template", {"template_id": 4}, "DELETE", f"{URL}/api/templates/4"),
    ("delete_media_file", {"media_id": 2}, "DELETE", f"{URL}/api/media/2"),
    ("delete_mailing_list", {"list_id": 8}, "DELETE", f"{URL}/api/lists/8"),
    ("blocklist_subscriber", {"subscriber_id": 7}, "PUT", f"{URL}/api/subscribers/7/blocklist"),
    ("delete_bounces", {"bounce_ids": [5, 6]}, "DELETE", f"{URL}/api/bounces?id=5&id=6"),
    ("blocklist_bounced_subscribers", {}, "PUT", f"{URL}/api/bounces/blocklist"),
]


class TestDestructiveToolsMakeExactlyTheirRequest:
    @pytest.mark.parametrize(("tool", "args", "method", "url"), DESTRUCTIVE,
                             ids=[d[0] for d in DESTRUCTIVE])
    async def test_one_request_to_the_named_target(
        self, real_client: ListmonkClient, httpx_mock: HTTPXMock,
        tool: str, args: dict[str, Any], method: str, url: str,
    ) -> None:
        httpx_mock.add_response(method=method, url=url, json={"data": True})
        result = await server.mcp.call_tool(tool, args)
        assert "Error" not in _text(result)
        assert [(r.method, str(r.url)) for r in httpx_mock.get_requests()] == [(method, url)]


@pytest.mark.parametrize("args", [{}, {"bounce_ids": []}])
async def test_delete_bounces_without_ids_is_refused(
    real_client: ListmonkClient, httpx_mock: HTTPXMock, args: dict[str, Any]
) -> None:
    with pytest.raises(ToolError, match="bounce_ids"):
        await server.mcp.call_tool("delete_bounces", args)
    assert httpx_mock.get_requests() == []


CAMPAIGN = {"id": 9, "name": "Draft", "subject": "S", "lists": [{"id": 3}], "media": [{"id": 11}], "attribs": {"issue": 48},
            "body": "<p>old old</p>", "status": "draft"}


async def test_update_list_sends_the_saved_name_and_tags(
    real_client: ListmonkClient, httpx_mock: HTTPXMock
) -> None:
    httpx_mock.add_response(method="GET", url=f"{URL}/api/lists/3",
                            json={"data": {"id": 3, "name": "News", "tags": ["monthly"]}})
    httpx_mock.add_response(method="PUT", url=f"{URL}/api/lists/3", json={"data": {}},
                            match_json={"name": "News", "tags": ["monthly"], "description": "d"})
    await server.mcp.call_tool("update_mailing_list", {"list_id": 3, "description": "d"})
    assert [r.method for r in httpx_mock.get_requests()] == ["GET", "PUT"]


@pytest.mark.parametrize(("tool", "args"), [
    ("update_campaign", {"campaign_id": 9, "lists": [99], "subject": "X"}),
    ("replace_in_campaign_body", {"campaign_id": 9, "search": "old", "replace": "new"}),
])
async def test_a_scheduled_campaign_is_not_edited(
    real_client: ListmonkClient, httpx_mock: HTTPXMock, tool: str, args: dict[str, Any]
) -> None:
    httpx_mock.add_response(method="GET", url=f"{URL}/api/campaigns/9", is_reusable=True,
                            json={"data": {**CAMPAIGN, "status": "scheduled"}})
    with pytest.raises(ToolError, match="is scheduled"):
        await server.mcp.call_tool(tool, args)
    assert {r.method for r in httpx_mock.get_requests()} == {"GET"}


async def test_an_empty_search_is_refused(
    real_client: ListmonkClient, httpx_mock: HTTPXMock
) -> None:
    with pytest.raises(ToolError, match="search"):
        await server.mcp.call_tool("replace_in_campaign_body",
                                   {"campaign_id": 9, "search": "", "replace": "X"})
    assert httpx_mock.get_requests() == []


@pytest.mark.parametrize(("second", "error"), [
    ({"search": "gone", "replace": "x"}, "Replacement 2: 'gone' not found"),
    ({"find": "old", "replace": "x"}, "replacements.1.search"),
    ({"search": "old", "with": "x"}, "replacements.1.replace"),
])
async def test_a_batch_replace_is_applied_completely_or_not_at_all(
    real_client: ListmonkClient, httpx_mock: HTTPXMock, second: dict[str, str], error: str
) -> None:
    if "gone" in error:
        httpx_mock.add_response(method="GET", url=f"{URL}/api/campaigns/9", json={"data": CAMPAIGN})
    with pytest.raises(ToolError, match=error):
        await server.mcp.call_tool("batch_replace_in_campaign_body", {
            "campaign_id": 9, "replacements": [{"search": "<p>", "replace": "<b>"}, second]})
    assert "PUT" not in {r.method for r in httpx_mock.get_requests()}


class TestBodyReplaceToolsKeepTheRest:
    @pytest.mark.parametrize(
        ("tool", "args", "expected"),
        [
            ("replace_in_campaign_body", {"campaign_id": 9, "search": "old", "replace": "new"},
             "<p>new new</p>"),
            ("batch_replace_in_campaign_body",
             {"campaign_id": 9, "replacements": [{"search": "old", "replace": "new"}]},
             "<p>new new</p>"),
        ],
    )
    async def test_update_carries_the_body_and_the_saved_values(
        self, real_client: ListmonkClient, httpx_mock: HTTPXMock,
        tool: str, args: dict[str, Any], expected: str,
    ) -> None:
        httpx_mock.add_response(method="GET", url=f"{URL}/api/campaigns/9", json={"data": CAMPAIGN},
                                is_reusable=True)
        httpx_mock.add_response(method="PUT", url=f"{URL}/api/campaigns/9", json={"data": {}},
                                match_json={"lists": [3], "media": [11], "attribs": {"issue": 48}, "name": "Draft", "subject": "S",
                                            "body": expected})
        result = await server.mcp.call_tool(tool, args)
        assert "Error" not in _text(result)
        put = [r for r in httpx_mock.get_requests() if r.method == "PUT"]
        assert len(put) == 1
