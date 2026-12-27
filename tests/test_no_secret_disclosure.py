"""No caller-supplied SQL reaches Listmonk, and Listmonk's server errors are
not echoed to the caller.

Listmonk's dry run executes a caller's SQL expression and returns the database
error text verbatim, so the text can carry data the caller must never see. These
tests stand a sentinel in for any such data and need no real payload.
"""

from __future__ import annotations

import logging
import re
from collections.abc import AsyncIterator

import httpx
import pytest
from mcp.server.fastmcp.exceptions import ToolError
from pytest_httpx import HTTPXMock

from listmonk_mcp import server
from listmonk_mcp.client import ListmonkAPIError, ListmonkClient
from listmonk_mcp.config import Config

URL = "http://listmonk.test"
SENTINEL = "SENTINEL-SECRET-0f3a9c"


@pytest.fixture
async def real_client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ListmonkClient]:
    client = ListmonkClient(Config(url=URL, username="stub", password="token", max_retries=0))
    client._client = httpx.AsyncClient()
    monkeypatch.setattr(server, "get_client", lambda: client)
    yield client
    await client.close()


SQL_TOOLS = (
    "delete_subscribers_by_query",
    "blocklist_subscribers_by_query",
    "manage_subscriber_lists_by_query",
)


class TestNoCallerSql:
    @pytest.mark.parametrize("tool", SQL_TOOLS)
    def test_sql_query_tools_are_not_exposed(self, tool: str) -> None:
        assert server.mcp._tool_manager.get_tool(tool) is None
        assert server.create_http_server()._tool_manager.get_tool(tool) is None

    def test_no_tool_takes_a_query_argument(self) -> None:
        for name, tool in server.mcp._tool_manager._tools.items():
            assert "query" not in tool.parameters.get("properties", {}), name

    def test_client_has_no_query_write_methods(self) -> None:
        for name in ("delete_subscribers_by_query", "blocklist_subscribers_by_query",
                     "manage_subscriber_lists_by_query"):
            assert not hasattr(ListmonkClient, name), name

    async def test_email_lookup_builds_no_sql(
        self, real_client: ListmonkClient, httpx_mock: HTTPXMock
    ) -> None:
        email = "o'brien@example.test"
        httpx_mock.add_response(method="GET", json={"data": {"results": [
            {"id": 3, "email": "obrien@example.test"},
            {"id": 4, "email": email},
        ]}})
        result = await real_client.get_subscriber_by_email(email)

        (request,) = httpx_mock.get_requests()
        assert "query" not in request.url.params
        assert request.url.params["search"] == re.escape(email)
        # Exact match only, chosen here, not by an expression sent to Listmonk.
        assert result["data"]["id"] == 4

    async def test_email_lookup_without_an_exact_match_finds_nothing(
        self, real_client: ListmonkClient, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(method="GET", json={"data": {"results": [
            {"id": 3, "email": "a@example.test"}]}})
        with pytest.raises(ListmonkAPIError, match="not found"):
            await real_client.get_subscriber_by_email("b@example.test")


def test_a_missing_setting_does_not_print_the_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LISTMONK_MCP_URL", raising=False)
    monkeypatch.setenv("LISTMONK_MCP_USERNAME", "u")
    monkeypatch.setenv("LISTMONK_MCP_PASSWORD", SENTINEL)
    with pytest.raises(ValueError, match="url") as caught:
        Config(_env_file=None)  # type: ignore[call-arg]
    assert SENTINEL[-8:] not in str(caught.value)


class TestListmonkServerErrorsAreNotEchoed:
    @pytest.mark.parametrize("status", [500, 502, 503])
    async def test_server_error_text_never_reaches_the_caller_or_the_log(
        self, real_client: ListmonkClient, httpx_mock: HTTPXMock,
        caplog: pytest.LogCaptureFixture, status: int,
    ) -> None:
        httpx_mock.add_response(method="GET", url=f"{URL}/api/lists?per_page=all",
                                status_code=status, json={"message": f"pq: {SENTINEL}"})
        caplog.set_level(logging.DEBUG)
        with pytest.raises(ToolError) as caught:
            await server.mcp.call_tool("get_mailing_lists", {})
        text = str(caught.value)

        assert SENTINEL not in text
        assert SENTINEL not in caplog.text
        assert str(status) in text and "ref " in text

    async def test_database_error_text_in_a_4xx_is_not_echoed(
        self, real_client: ListmonkClient, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(method="GET", url=f"{URL}/api/lists?per_page=all",
                                status_code=400, json={"message": f"error: pq: {SENTINEL}"})
        with pytest.raises(ToolError) as caught:
            await server.mcp.call_tool("get_mailing_lists", {})
        text = str(caught.value)
        assert SENTINEL not in text

    async def test_ordinary_validation_messages_still_come_through(
        self, real_client: ListmonkClient, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(method="GET", url=f"{URL}/api/lists?per_page=all",
                                status_code=400, json={"message": "Invalid email."})
        with pytest.raises(ToolError) as caught:
            await server.mcp.call_tool("get_mailing_lists", {})
        text = str(caught.value)
        assert "Invalid email." in text


class TestNoLogPassthrough:
    """Listmonk's log buffer comes back with HTTP 200,
    past the error filter, carrying whatever Listmonk logged, database errors
    included. The tools that returned it are not exposed."""

    @pytest.mark.parametrize("tool", ["get_logs", "get_import_logs"])
    def test_log_tools_are_not_exposed(self, tool: str) -> None:
        assert server.mcp._tool_manager.get_tool(tool) is None
        assert server.create_http_server()._tool_manager.get_tool(tool) is None

    def test_client_cannot_fetch_logs(self) -> None:
        for name in ("get_logs", "get_import_logs"):
            assert not hasattr(ListmonkClient, name), name
