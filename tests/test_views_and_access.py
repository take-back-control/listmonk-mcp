"""The campaign view, the tool switches, --check-config and the start page."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
from mcp.server import FastMCP
from mcp.shared.memory import create_connected_server_and_client_session
from pydantic import ValidationError
from starlette.testclient import TestClient
from typer.testing import CliRunner

from listmonk_mcp import auth, server, start_page, views
from listmonk_mcp.config import Config
from listmonk_mcp.tool_access import ToolAccess, reads

ALL = server.mcp._tool_manager._tools
ROOT = Path(__file__).parent.parent


def _server(monkeypatch: pytest.MonkeyPatch, **env: str) -> FastMCP:
    for key, value in env.items():
        monkeypatch.setenv(f"LISTMONK_MCP_{key}", value)
    made = server.InstrumentedFastMCP("test")
    server._copy_tools(made)
    return made


class Campaigns:
    async def get_campaigns(self, **_: Any) -> dict[str, Any]:
        rows = [{"id": 1, "name": "News", "status": "draft", "body": "SECRET-BODY",
                 "lists": [{"id": 3, "name": "Readers"}]}]
        return {"data": {"results": rows, "total": 1}}


class TestSwitches:
    def test_all_tools_by_default(self) -> None:
        assert ToolAccess().choose(ALL) == ALL

    def test_read_only_leaves_only_tools_that_change_nothing(self) -> None:
        chosen = ToolAccess(read_only=True).choose(ALL)
        assert chosen and all(reads(tool) for tool in chosen.values())
        assert "send_campaign" not in chosen

    def test_switching_off_wins(self) -> None:
        access = ToolAccess(tools="get_*, send_campaign", disabled_tools="send_*")
        assert set(access.choose(ALL)) == {n for n in ALL if n.startswith("get_")}

    @pytest.mark.parametrize("field", ["tools", "disabled_tools"])
    def test_a_name_that_matches_no_tool_is_an_error(self, field: str) -> None:
        with pytest.raises(ValueError, match="there is no tool named sned_campaign"):
            ToolAccess(**{field: "sned_campaign"}).choose(ALL)

    def test_no_tool_left_is_an_error(self) -> None:
        with pytest.raises(ValueError, match="every tool"):
            ToolAccess(disabled_tools="*").choose(ALL)

    def test_a_wrong_value_stops_the_start(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("LISTMONK_MCP_READ_ONLY", "maybe")
        with pytest.raises(ValidationError):
            server.create_http_server()

    async def test_a_switched_off_tool_is_unlisted_and_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        made = _server(monkeypatch, READ_ONLY="true")
        async with create_connected_server_and_client_session(made) as client:
            names = {tool.name for tool in (await client.list_tools()).tools}
            assert "delete_campaign" not in names
            answer = await client.call_tool("delete_campaign", {"campaign_id": 1})
            assert answer.isError


class TestWrongArguments:
    async def test_each_is_named_in_one_line_without_its_value(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async with create_connected_server_and_client_session(_server(monkeypatch)) as client:
            answer = await client.call_tool(
                "add_subscriber", {"email": "a@example.com", "lists": "SECRET"}
            )
        assert answer.isError
        text = answer.content[0].text  # type: ignore[union-attr]
        assert text == (
            "add_subscriber did not run:\n"
            "- `name` is missing\n"
            "- `lists` input should be a valid list"
        )


class TestView:
    async def test_the_result_carries_the_data_and_the_same_text(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(server, "_client", Campaigns())
        async with create_connected_server_and_client_session(_server(monkeypatch)) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            assert tools["get_campaigns"].meta == views.CAMPAIGNS
            answer = await client.call_tool("get_campaigns", {})
            assert answer.structuredContent == {"result": answer.content[0].text}  # type: ignore[union-attr]
            assert answer.meta is not None
            data = answer.meta[views.DATA_KEY]
            assert data["campaigns"][0]["lists"] == ["Readers"]
            assert "SECRET-BODY" not in str(data)

    async def test_the_page_can_be_read_and_is_announced(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async with create_connected_server_and_client_session(_server(monkeypatch)) as client:
            content = (await client.read_resource(views.URI)).contents[0]  # type: ignore[arg-type]
            assert content.mimeType == views.MIME_TYPE
            assert content.meta == {"ui": {"csp": {}, "prefersBorder": True}}
            capabilities = client.get_server_capabilities()
            assert views.EXTENSION in capabilities.model_dump()["extensions"]  # type: ignore[union-attr]

    def test_the_page_cannot_insert_markup_or_load_anything(self) -> None:
        page = views.page()
        for banned in ("innerHTML =", "innerHTML=", "outerHTML", "insertAdjacentHTML",
                       "document.write", "eval(", "new Function", "fetch(",
                       "XMLHttpRequest", "src=", "@import", "url("):
            assert banned not in page, banned
        assert page.count("<script") == page.count("</script") == 1


class TestStartPage:
    def test_it_is_open_and_says_how_to_connect(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("LISTMONK_MCP_ALLOWED_HOSTS", "news.example.test")
        app = server.create_http_app(auth_settings=auth.AuthSettings(digests=(bytes(32),)))
        client = TestClient(app)
        answer = client.get("/")
        assert answer.status_code == 200
        assert "https://news.example.test/mcp/" in answer.text
        assert server.get_version() not in answer.text
        assert "unsafe-inline" not in answer.headers["content-security-policy"]
        assert client.post("/").status_code == 405
        assert client.get("/other").status_code == 401

    def test_the_address_cannot_break_out_of_the_page(self) -> None:
        assert "<script>alert" not in start_page.StartPage('"><script>alert(1)</script>').html


class TestCheckConfig:
    ENV = {
        "LISTMONK_MCP_URL": "http://listmonk.invalid",
        "LISTMONK_MCP_USERNAME": "u",
        "LISTMONK_MCP_PASSWORD": "SENTINEL-PASSWORD",
    }

    def test_it_lists_the_tools_and_no_secret(self) -> None:
        env = {**self.ENV, "LISTMONK_MCP_READ_ONLY": "true"}
        result = CliRunner().invoke(server.cli_app, ["--check-config"], env=env)
        assert result.exit_code == 0, result.output
        assert "get_campaigns (reads)" in result.output
        assert "changes data" not in result.output
        assert "SENTINEL" not in result.output

    def test_http_needs_a_token(self) -> None:
        args = ["--check-config", "--transport", "streamable-http"]
        result = CliRunner().invoke(server.cli_app, args, env=self.ENV)
        assert result.exit_code == 1
        assert auth.ENV_TOKEN_SHA256 in result.output


def test_every_setting_is_documented() -> None:
    source = "".join(p.read_text() for p in (ROOT / "src").rglob("*.py"))
    names = set(re.findall(r'"(LISTMONK_MCP_[A-Z0-9_]+)"', source))
    names |= {f"LISTMONK_MCP_{f.upper()}" for m in (Config, ToolAccess) for f in m.model_fields}
    names -= {server.ENV_BUILD_REVISION}
    readme = (ROOT / "README.md").read_text()
    missing = sorted(name for name in names if f"| `{name}` |" not in readme)
    assert missing == []


def test_the_tool_list_carries_no_titles_and_keeps_arguments() -> None:
    offered = server.create_http_server()._tool_manager._tools
    upload = offered["upload_media_file"].parameters
    assert "title" in upload["properties"]
    assert "title" not in upload
    assert upload["properties"]["title"] == {
        "anyOf": [{"type": "string"}, {"type": "null"}]
    }
    for name, tool in offered.items():
        assert set(tool.parameters["properties"]) == set(
            ALL[name].parameters["properties"]
        )
