"""The interactive campaign view, for clients that support MCP Apps (2026-01-26).

The view is a static page. The client shows it next to a tool result and hands
it that result; the page has no network access and no credentials. Its data
travels in the result's ``_meta``, which is not part of what the model reads.
Clients without support ignore both and show the text as before.
"""

from collections.abc import Sequence
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Final

from mcp.server import FastMCP
from mcp.types import CallToolResult, ContentBlock

EXTENSION: Final = "io.modelcontextprotocol/ui"
MIME_TYPE: Final = "text/html;profile=mcp-app"
URI: Final = "ui://listmonk-mcp/campaigns"
DATA_KEY: Final = "listmonk-mcp/view"

# For `@mcp.tool(meta=...)` on the tools whose results the view shows.
CAMPAIGNS: Final[dict[str, Any]] = {"ui": {"resourceUri": URI}}

_FIELDS: Final = (
    "id", "name", "subject", "from_email", "status", "type", "tags", "created_at",
    "started_at", "send_at", "sent", "to_send", "views", "clicks", "bounces",
    "rate", "net_rate",
)

_data: ContextVar[dict[str, Any] | None] = ContextVar("view_data", default=None)


def ui_file(name: str) -> str:
    return (Path(__file__).parent / "ui" / name).read_text(encoding="utf-8")


def page() -> str:
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        "<title>campaigns</title>"
        '<meta name="viewport" content="width=device-width,initial-scale=1"><style>'
        + ui_file("kit.css") + ui_file("campaigns.css")
        + '</style></head><body><main id="app"></main><script>'
        + ui_file("kit.js") + ui_file("campaigns.js")
        + "</script></body></html>"
    )


def register(server: FastMCP) -> None:
    """Serve the page and announce the extension."""
    html = page()
    # An empty csp names no domains: the client blocks every request.
    server.resource(
        URI,
        name="Campaigns",
        description="Campaigns with their progress and results",
        mime_type=MIME_TYPE,
        meta={"ui": {"csp": {}, "prefersBorder": True}},
    )(lambda: html)

    low_level = server._mcp_server
    capabilities = low_level.get_capabilities

    def with_extension(*args: Any, **kwargs: Any) -> Any:
        announced = capabilities(*args, **kwargs)
        return announced.model_copy(
            update={"extensions": {EXTENSION: {"mimeTypes": [MIME_TYPE]}}}
        )

    low_level.get_capabilities = with_extension  # type: ignore[method-assign]


def campaign(data: dict[str, Any]) -> dict[str, Any]:
    """The fields the view shows; the body stays out."""
    picked = {key: data[key] for key in _FIELDS if data.get(key) is not None}
    picked["lists"] = [
        lst.get("name") or str(lst.get("id")) for lst in data.get("lists") or []
    ]
    return picked


def begin() -> None:
    _data.set({})


def give(**data: Any) -> None:
    """Called by a tool: the data for the view of this result."""
    holder = _data.get()
    if holder is not None:
        holder.update(data)


def finish(result: Any) -> Any:
    """The tool result, with the data for the view if the tool gave any."""
    data = _data.get()
    if not data:
        return result
    content: Sequence[ContentBlock]
    content, structured = result if isinstance(result, tuple) else (result, None)
    return CallToolResult.model_validate(
        {
            "content": list(content),
            "structuredContent": structured,
            "_meta": {DATA_KEY: data},
        }
    )
