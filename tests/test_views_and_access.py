"""The campaign view, the tool switches, --check-config and the start page."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from mcp.server import FastMCP
from mcp.shared.memory import create_connected_server_and_client_session
from starlette.testclient import TestClient
from typer.testing import CliRunner

from listmonk_mcp import auth, server, start_page, views
from listmonk_mcp.config import KNOWN_SETTINGS, Config, unknown_settings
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
        with pytest.raises(ValueError, match="LISTMONK_MCP_READ_ONLY: Input should be"):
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

    @pytest.mark.parametrize(("tool", "args", "unknown"), [
        ("blocklist_bounced_subscribers", {"subscriber_ids": [4]}, "subscriber_ids"),
        ("list_bounces", {"subscriber_id": 20}, "subscriber_id"),
        ("batch_replace_in_campaign_body",
         {"campaign_id": 9, "replacements": [{"search": "a", "replace": "b", "regex": True}]},
         "replacements.0.regex"),
    ])
    async def test_an_unknown_argument_is_an_error(
        self, monkeypatch: pytest.MonkeyPatch, tool: str, args: dict[str, Any], unknown: str
    ) -> None:
        # No client: a call that got through would fail with another error.
        async with create_connected_server_and_client_session(_server(monkeypatch)) as client:
            answer = await client.call_tool(tool, args)
        assert answer.isError
        text = answer.content[0].text  # type: ignore[union-attr]
        wrong, _, names = text.partition("\nIts arguments: ")
        assert wrong == f"{tool} did not run:\n- `{unknown}` is not an argument of this tool"
        # Only for the tool itself: a field inside an argument has other names.
        assert names == {
            "blocklist_bounced_subscribers": "none",
            "list_bounces": "`page`, `per_page`, `campaign_id`, `source`",
        }.get(tool, "")


class TestView:
    async def test_the_result_carries_the_data_and_the_same_text(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(server, "_client", Campaigns())
        async with create_connected_server_and_client_session(_server(monkeypatch)) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            assert tools["get_campaigns"].meta == views.CAMPAIGNS
            answer = await client.call_tool("get_campaigns", {})
            assert "- ID: 1 | News" in answer.content[0].text  # type: ignore[union-attr]
            # The text once: not repeated here, and not described in the tool list.
            assert answer.structuredContent is None
            assert all(tool.outputSchema is None for tool in tools.values())
            assert answer.meta is not None
            data = answer.meta[views.DATA_KEY]
            assert data["campaigns"][0]["lists"] == ["Readers"]
            assert "SECRET-BODY" not in str(data)

    @pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
    def test_the_page_accepts_an_answer_without_structured_content(self) -> None:
        # The page's own script, with a stand-in for everything of the browser.
        script = """
            const any = new Proxy(function () {}, {
              get: (_, key) => key === Symbol.toPrimitive ? () => "" : any,
              set: () => true, apply: () => any, construct: () => any });
            const page = { document: any, window: any, addEventListener: any, matchMedia: any, CSS: any, Intl };
            const vm = require("node:vm"), answer = { content: [{ type: "text", text: "Found 1" }] };
            const run = `(() => { ${require("node:fs").readFileSync(0, "utf8")}; return resultData; })()`;
            console.log(JSON.stringify(vm.runInNewContext(run, page)(answer)));
        """
        source = views.ui_file("kit.js") + views.ui_file("campaigns.js")
        done = subprocess.run(["node", "-e", script], input=source, capture_output=True, text=True)
        assert done.stdout == '{"result":"Found 1"}\n', done.stderr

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

    def test_example_values_are_named(self) -> None:
        lines = (ROOT / ".env.example").read_text().splitlines()
        env = dict(line.split("=", 1) for line in lines if line and not line.startswith("#"))
        result = CliRunner().invoke(server.cli_app, ["--check-config"], env=env)
        assert result.exit_code == 1
        for name in ("URL", "USERNAME", "PASSWORD"):
            assert f"LISTMONK_MCP_{name}" in result.output
        assert "your-api-token" not in result.output

    def test_http_needs_a_token(self) -> None:
        args = ["--check-config", "--transport", "streamable-http"]
        result = CliRunner().invoke(server.cli_app, args, env=self.ENV)
        assert result.exit_code == 1
        assert auth.ENV_TOKEN_SHA256 in result.output

    @pytest.mark.parametrize("host", ["https://lm.example.org", "lm.example.org/mcp"])
    def test_an_address_is_not_a_host_name(self, host: str) -> None:
        env = {**self.ENV, auth.ENV_TOKEN_SHA256: "0" * 64, server.ENV_ALLOWED_HOSTS: host}
        args = ["--check-config", "--transport", "streamable-http"]
        result = CliRunner().invoke(server.cli_app, args, env=env)
        assert result.exit_code == 1
        assert "host names without https:// or a path" in result.output

    def test_wrong_settings_are_named_as_variables(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for name in self.ENV:
            monkeypatch.delenv(name, raising=False)
        env = {"LISTMONK_MCP_URL": "SENTINEL", "LISTMONK_MCP_USERNAME": "u",
               "LISTMONK_MCP_TIMEOUT": "SENTINEL"}
        result = CliRunner().invoke(server.cli_app, ["--check-config"], env=env)
        assert result.exit_code == 1
        assert "LISTMONK_MCP_PASSWORD is required but not set\n" in result.output
        assert "LISTMONK_MCP_URL: URL must start with http:// or https://\n" in result.output
        assert "LISTMONK_MCP_TIMEOUT: Input should be a valid integer" in result.output
        assert "pydantic" not in result.output
        assert "SENTINEL" not in result.output

    def test_a_misspelled_setting_is_named_without_its_value(self) -> None:
        env = {**self.ENV, "LISTMONK_MCP_READONLY": "SENTINEL-VALUE"}
        result = CliRunner().invoke(server.cli_app, ["--check-config"], env=env)
        assert result.exit_code == 0, result.output
        assert result.output.startswith(
            "Settings are valid.\nUnknown setting, ignored: LISTMONK_MCP_READONLY\n")
        assert result.output.count("Unknown setting") == 1
        assert "SENTINEL" not in result.output

    def test_a_misspelled_setting_in_the_env_file_is_named(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        Path(".env").write_text("LISTMONK_MCP_READONLY=SENTINEL\nOTHER=1\n")
        result = CliRunner().invoke(server.cli_app, ["--check-config"], env=self.ENV)
        assert "ignored: LISTMONK_MCP_READONLY\n" in result.output, result.output
        assert result.output.count("Unknown setting") == 1
        assert "SENTINEL" not in result.output

    def test_what_kubernetes_adds_is_not_called_unknown(self) -> None:
        names = ["SERVICE_HOST", "SERVICE_PORT", "PORT_80_TCP", "READONLY"]
        unknown = unknown_settings(f"LISTMONK_MCP_{name}" for name in names)
        assert unknown == ["LISTMONK_MCP_READONLY"]
        assert unknown_settings(["LISTMONK_MCP_PORT_X"]) == ["LISTMONK_MCP_PORT_X"]

    def test_every_setting_in_the_example_is_known(self) -> None:
        text = (ROOT / ".env.example").read_text()
        names = set(re.findall(r"^(?:# )?(LISTMONK_MCP_\w+)=", text, re.MULTILINE))
        assert names and names <= KNOWN_SETTINGS


def test_every_setting_is_documented() -> None:
    source = "".join(p.read_text() for p in (ROOT / "src").rglob("*.py"))
    names = set(re.findall(r'"(LISTMONK_MCP_[A-Z0-9_]+)"', source))
    names |= {f"LISTMONK_MCP_{f.upper()}" for m in (Config, ToolAccess) for f in m.model_fields}
    assert names == KNOWN_SETTINGS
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
