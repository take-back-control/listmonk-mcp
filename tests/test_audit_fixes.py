"""Regression tests for tools that failed, leaked internals or changed too much.

* Unexpected errors returned the Python traceback to the caller.
* get_subscriber_activity iterated a dict and crashed for every subscriber.
* serverInfo.version reported the MCP library's version.
* The destructive and body-replace tools had no tests; these pin each one to
  exactly the request it makes, and the body-replace tools to a body-only
  update.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from mcp.server.fastmcp.exceptions import ToolError
from pytest_httpx import HTTPXMock

from listmonk_mcp import metrics, server
from listmonk_mcp.client import ListmonkAPIError, ListmonkClient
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

    @pytest.mark.parametrize("email", ["x" * 200_000, "\ud83d"])
    async def test_an_unusable_argument_is_named_as_the_cause(
        self, real_client: ListmonkClient, email: str
    ) -> None:
        with pytest.raises(ToolError, match="too long or contains broken characters"):
            await server.mcp.call_tool("get_subscriber_by_email", {"email": email})

    async def test_a_listmonk_failure_is_an_error_with_listmonks_reason(
        self, real_client: ListmonkClient, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(method="DELETE", url=f"{URL}/api/campaigns/9", status_code=404,
                                json={"message": "Campaign not found"})
        metrics.reset()
        with pytest.raises(ToolError, match="Campaign not found"):
            await server.create_http_server().call_tool("delete_campaign", {"campaign_id": 9})
        assert 'tool="delete_campaign",outcome="error"} 1' in metrics.render()

    async def test_a_half_done_update_says_so(
        self, real_client: ListmonkClient, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(method="PATCH", url=f"{URL}/api/subscribers/7", json={"data": {}})
        httpx_mock.add_response(method="GET", url=f"{URL}/api/subscribers/7",
                                json={"data": {"id": 7, "lists": []}})
        httpx_mock.add_response(method="PUT", url=f"{URL}/api/subscribers/lists", status_code=504)
        with pytest.raises(ToolError) as caught:
            await server.mcp.call_tool(
                "update_subscriber", {"subscriber_id": 7, "name": "Ada", "lists": [1]}
            )
        text = str(caught.value)
        assert "Only a part of subscriber 7 was changed" in text
        assert "check before repeating" in text
        assert "Try again" not in text
        assert "IDs exist" not in text

    @pytest.mark.parametrize(("lists", "status", "partial"), [
        ([2], None, True),  # list 2 is added, list 1 cannot be removed
        ([], None, False),  # the only change fails
        ([1], "blocklisted", False),  # the lists are right already
    ])
    async def test_a_part_is_reported_only_when_something_was_changed(
        self, real_client: ListmonkClient, lists: list[int], status: str | None, partial: bool
    ) -> None:
        def answer(request: httpx.Request) -> httpx.Response:
            if request.method == "GET":
                return httpx.Response(200, json={"data": {"id": 7, "lists": [{"id": 1}]}})
            return httpx.Response(200 if b'"add"' in request.content else 503, json={"data": True})

        real_client._client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
        with pytest.raises(ToolError) as caught:
            await server.mcp.call_tool(
                "update_subscriber", {"subscriber_id": 7, "lists": lists, "status": status})
        assert ("Only a part of subscriber 7 was changed" in str(caught.value)) is partial
        assert "HTTP 503" in str(caught.value)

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
        # Some read the record first, to name it.
        httpx_mock.add_response(method="GET", json={"data": {"email": "a@example.test", "name": "News"}},
                                is_optional=True, is_reusable=True)
        result = await server.mcp.call_tool(tool, args)
        assert "Error" not in _text(result)
        writes = [(r.method, str(r.url)) for r in httpx_mock.get_requests() if r.method != "GET"]
        assert writes == [(method, url)]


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
                                match_json={"lists": [3], "media": [11], "attribs": {"issue": 48}, "body": expected})
        result = await server.mcp.call_tool(tool, args)
        assert "Error" not in _text(result)
        assert [r.method for r in httpx_mock.get_requests()] == ["GET", "PUT"]


class FakeListmonk:
    """The parts of Listmonk v6.1.0's campaign behaviour measured for these
    tests: a start with a future date is stored as scheduled although the reply
    says running, and a past date makes every edit fail."""

    def __init__(self, **campaign: Any) -> None:
        self.campaign: dict[str, Any] = {**CAMPAIGN, "send_at": None, **campaign}
        self.puts: list[dict[str, Any]] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0)  # let a parallel call in between, as the network does
        reply = self.campaign
        if request.method == "PUT":
            body = json.loads(request.content)
            self.puts.append(body)
            if request.url.path.endswith("/status"):
                future = (self.campaign["send_at"] or "") > "2100"
                self.campaign = {**self.campaign, "status": "scheduled" if future else body["status"]}
                reply = {**self.campaign, "status": body["status"]}
            else:
                send_at = body.get("send_at", self.campaign["send_at"])
                if send_at is not None and send_at < "2100":
                    return httpx.Response(
                        400, json={"message": "Scheduled date should be in the future."})
                kept = {k: v for k, v in body.items() if k not in ("lists", "media")}
                self.campaign = reply = {**self.campaign, **kept}
        return httpx.Response(200, json={"data": reply})


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeListmonk:
    listmonk = FakeListmonk()
    client = ListmonkClient(Config(url=URL, username="stub", password="token", max_retries=0))

    async def answer(request: httpx.Request) -> httpx.Response:
        return await listmonk(request)

    client._client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    monkeypatch.setattr(server, "get_client", lambda: client)
    return listmonk


FUTURE = "2131-01-01T00:00:00Z"
PAST = "2021-01-01T00:00:00Z"


class TestCampaignSendDate:
    @pytest.mark.parametrize("start", [
        lambda client: client.send_campaign(9),
        lambda client: client.change_campaign_status(9, "running"),
    ], ids=["send", "status"])
    async def test_a_start_clears_the_saved_date_so_it_really_starts(
        self, fake: FakeListmonk, start: Any
    ) -> None:
        fake.campaign["send_at"] = FUTURE
        await start(server.get_client())
        assert fake.campaign["status"] == "running"
        assert fake.puts == [
            {"lists": [3], "media": [11], "attribs": {"issue": 48}, "send_at": None},
            {"status": "running"},
        ]

    async def test_a_campaign_that_was_only_scheduled_is_not_reported_as_sent(
        self, real_client: ListmonkClient, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(method="GET", url=f"{URL}/api/campaigns/9/preview", text="<p>Hi</p>")
        httpx_mock.add_response(method="GET", url=f"{URL}/api/campaigns/9", json={"data": CAMPAIGN})
        httpx_mock.add_response(method="PUT", url=f"{URL}/api/campaigns/9/status",
                                json={"data": {**CAMPAIGN, "status": "running"}})
        httpx_mock.add_response(method="GET", url=f"{URL}/api/campaigns/9", json={
            "data": {**CAMPAIGN, "status": "scheduled", "send_at": FUTURE}})
        with pytest.raises(ListmonkAPIError, match="was not sent"):
            await real_client.send_campaign(9)

    async def test_an_unreadable_status_after_the_start_says_so(
        self, real_client: ListmonkClient, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(method="GET", url=f"{URL}/api/campaigns/9/preview", text="<p>Hi</p>")
        httpx_mock.add_response(method="GET", url=f"{URL}/api/campaigns/9", json={"data": CAMPAIGN})
        httpx_mock.add_response(method="PUT", url=f"{URL}/api/campaigns/9/status", json={"data": {}})
        httpx_mock.add_response(method="GET", url=f"{URL}/api/campaigns/9", status_code=502)
        with pytest.raises(ListmonkAPIError, match="accepted the start"):
            await real_client.send_campaign(9)

    @pytest.mark.parametrize(("send_at", "kept"), [(PAST, None), (FUTURE, FUTURE)])
    async def test_an_edit_drops_only_a_date_that_has_passed(
        self, fake: FakeListmonk, send_at: str, kept: str | None
    ) -> None:
        fake.campaign.update(status="paused", send_at=send_at)
        await server.mcp.call_tool("update_campaign", {"campaign_id": 9, "name": "New"})
        assert (fake.campaign["name"], fake.campaign["send_at"]) == ("New", kept)


async def test_parallel_body_edits_are_all_kept(fake: FakeListmonk) -> None:
    fake.campaign["body"] = "AAA BBB CCC"
    await asyncio.gather(
        server.mcp.call_tool("replace_in_campaign_body",
                             {"campaign_id": 9, "search": "AAA", "replace": "111"}),
        server.mcp.call_tool("batch_replace_in_campaign_body",
                             {"campaign_id": 9, "replacements": [{"search": "BBB", "replace": "222"}]}),
        server.mcp.call_tool("replace_in_campaign_body",
                             {"campaign_id": 9, "search": "CCC", "replace": "333"}),
    )
    assert fake.campaign["body"] == "111 222 333"


@pytest.mark.parametrize("kind", ["list", "template"])
async def test_parallel_changes_of_one_item_are_all_kept(
    real_client: ListmonkClient, httpx_mock: HTTPXMock, kind: str
) -> None:
    saved: dict[str, Any] = {"id": 3, "name": "old", "tags": ["a"], "type": "campaign", "body": "b"}

    async def answer(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            await asyncio.sleep(0.01)
            saved.update(json.loads(request.content))
        return httpx.Response(200, json={"data": dict(saved)})

    httpx_mock.add_callback(answer, is_reusable=True)
    if kind == "list":
        changes = (real_client.update_list(3, name="new"), real_client.update_list(3, tags=["b"]))
        wanted = {"name": "new", "tags": ["b"]}
    else:
        changes = (
            real_client.update_template(3, name="new"),
            real_client.update_template(3, body="c"),
        )
        wanted = {"name": "new", "body": "c"}
    await asyncio.gather(*changes)
    assert {key: saved[key] for key in wanted} == wanted


async def test_a_search_text_that_is_not_found_is_an_error(fake: FakeListmonk) -> None:
    with pytest.raises(ToolError, match="not found"):
        await server.mcp.call_tool("replace_in_campaign_body",
                                   {"campaign_id": 9, "search": "gone", "replace": "x"})
    assert fake.puts == []


@pytest.mark.parametrize(("tool", "args", "path"), [
    ("gc_campaign_analytics", {"analytics_type": "all"}, "analytics/all"),
    ("gc_unconfirmed_subscriptions", {}, "subscriptions/unconfirmed"),
])
async def test_gc_sends_the_date_under_listmonks_name(
    real_client: ListmonkClient, httpx_mock: HTTPXMock, tool: str, args: dict[str, Any], path: str
) -> None:
    before = "2020-01-01T00:00:00Z"
    httpx_mock.add_response(json={"data": True})
    await server.mcp.call_tool(tool, {**args, "before": before})
    [request] = httpx_mock.get_requests()
    assert (request.method, request.url.path) == ("DELETE", f"/api/maintenance/{path}")
    assert dict(request.url.params) == {"before_date": before}


@pytest.mark.parametrize(("tool", "args"), [
    ("gc_campaign_analytics", {"analytics_type": "links", "before": "2020-01-01T00:00:00Z"}),
    ("gc_subscribers", {"gc_type": "unconfirmed"}),
    ("gc_unconfirmed_subscriptions", {"before": "yesterday"}),
    ("gc_campaign_analytics", {"analytics_type": "all", "before": "2026-01-01"}),
    ("update_setting", {"key": "app.site_name", "value": "••••••••"}),
    ("update_setting", {"key": "maintenance.db", "value": {"vacuum": True, "password": "••••"}}),
    ("update_setting", {"key": "app.notify_emails", "value": ["••••"]}),
    ("update_mailing_list", {"list_id": 3, "description": ""}),
])
async def test_what_listmonk_cannot_do_or_would_corrupt_is_refused_unsent(
    real_client: ListmonkClient, httpx_mock: HTTPXMock, tool: str, args: dict[str, Any]
) -> None:
    with pytest.raises(ToolError, match="invalid|masked secret|cannot be cleared"):
        await server.mcp.call_tool(tool, args)
    assert httpx_mock.get_requests() == []


@pytest.mark.parametrize(("stored", "says"), [([], "no media file 5"), ([{"id": 5}], "HTTP 500")])
async def test_deleting_an_unknown_file_says_so(
    real_client: ListmonkClient, httpx_mock: HTTPXMock, stored: list[Any], says: str
) -> None:
    httpx_mock.add_response(method="DELETE", status_code=500, json={"message": "x"})
    httpx_mock.add_response(method="GET", json={"data": {"results": stored, "total": len(stored)}})
    with pytest.raises(ToolError, match=says):
        await server.mcp.call_tool("delete_media_file", {"media_id": 5})


async def test_a_tx_template_carries_its_subject(
    real_client: ListmonkClient, httpx_mock: HTTPXMock
) -> None:
    saved = {"id": 4, "name": "t", "type": "tx", "body": "a", "subject": "Hello"}
    httpx_mock.add_response(method="POST", url=f"{URL}/api/templates", json={"data": saved},
                            match_json={"name": "t", "type": "tx", "body": "a", "subject": "Hello"})
    httpx_mock.add_response(method="GET", url=f"{URL}/api/templates/4", json={"data": saved})
    httpx_mock.add_response(method="PUT", url=f"{URL}/api/templates/4", json={"data": saved},
                            match_json={"name": "t", "type": "tx", "body": "b", "subject": "Hello"})
    await server.mcp.call_tool("create_template",
                               {"name": "t", "body": "a", "type": "tx", "subject": "Hello"})
    await server.mcp.call_tool("update_template", {"template_id": 4, "body": "b"})


async def test_about_info_is_not_wrapped_in_data(
    real_client: ListmonkClient, httpx_mock: HTTPXMock
) -> None:
    httpx_mock.add_response(json={"version": "v6.1.0"})
    assert "v6.1.0" in _text(await server.mcp.call_tool("get_about_info", {}))


@pytest.mark.parametrize(("tool", "args", "many"), [
    ("list_bounces", {}, True),
    ("get_subscriber_bounces", {"subscriber_id": 3}, True),
    ("get_bounce", {"bounce_id": 1}, False),
])
async def test_bounces_name_their_campaign(
    real_client: ListmonkClient, httpx_mock: HTTPXMock, tool: str, args: dict[str, Any], many: bool
) -> None:
    bounce = {"id": 1, "type": "hard", "source": "api", "campaign": {"id": 2, "name": "June"}}
    httpx_mock.add_response(json={"data": [bounce] if many else bounce})
    assert "ampaign" in (text := _text(await server.mcp.call_tool(tool, args))) and "2 (June)" in text


@pytest.mark.parametrize(("action", "done"), [
    ("add", "added"), ("remove", "removed"), ("unsubscribe", "unsubscribed")])
async def test_list_changes_are_named_properly(
    real_client: ListmonkClient, httpx_mock: HTTPXMock, action: str, done: str
) -> None:
    httpx_mock.add_response(json={"data": True})
    text = _text(await server.mcp.call_tool("manage_subscriber_lists", {
        "subscriber_ids": [1], "target_list_ids": [2], "action": action}))
    assert text.startswith(f"Successfully {done} 1 subscriber(s) on 1 list(s). ")
    assert ("does not report unknown IDs" in text) == (action != "add")
