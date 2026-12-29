"""Read-only preview tools."""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from mcp.server.fastmcp.exceptions import ToolError
from pytest_httpx import HTTPXMock

from listmonk_mcp import server
from listmonk_mcp.client import ListmonkClient
from listmonk_mcp.config import Config


def _text(result: Any) -> str:
    """Extract the text payload returned by FastMCP's in-process dispatcher."""
    content, _metadata = result
    return "\n".join(block.text for block in content if hasattr(block, "text"))


@pytest.mark.parametrize("campaign_id", ["not-an-id", 0])
async def test_malformed_ids_are_rejected_before_a_request(
    monkeypatch: pytest.MonkeyPatch, httpx_mock: HTTPXMock, campaign_id: Any
) -> None:
    client = ListmonkClient(Config(url="http://listmonk.test", username="u", password="p"))
    client._client = httpx.AsyncClient()
    monkeypatch.setattr(server, "get_client", lambda: client)

    with pytest.raises(ToolError):
        await server.mcp.call_tool("preview_existing_campaign", {"campaign_id": campaign_id})

    assert httpx_mock.get_requests() == []


async def test_previews_return_the_html_page(
    monkeypatch: pytest.MonkeyPatch, httpx_mock: HTTPXMock
) -> None:
    def template_page(request: httpx.Request) -> httpx.Response:
        assert request.headers["content-type"] == "application/x-www-form-urlencoded"
        form = parse_qs(request.content.decode())
        assert form["template_type"] == ["tx"]
        return httpx.Response(200, html=form["body"][0])

    url = "http://listmonk.test"
    httpx_mock.add_response(url=f"{url}/api/health", json={"data": True})
    httpx_mock.add_response(url=f"{url}/api/campaigns/7", json={"data": {"id": 7, "subject": "S"}})
    httpx_mock.add_response(url=f"{url}/api/campaigns/7/preview", text="<p>campaign page</p>")
    httpx_mock.add_callback(template_page, method="POST", url=f"{url}/api/templates/preview")
    async with ListmonkClient(Config(url=url, username="u", password="p")) as client:
        monkeypatch.setattr(server, "get_client", lambda: client)
        campaign = await server.mcp.call_tool("preview_existing_campaign", {"campaign_id": 7, "as_html": True})
        template = await server.mcp.call_tool(
            "preview_template_body", {"body": "<p>template page</p>", "template_type": "tx"}
        )
    assert "<p>campaign page</p>" in _text(campaign)
    assert "<p>template page</p>" in _text(template)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"
