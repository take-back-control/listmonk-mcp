"""Which tools this server offers.

A tool that is switched off is missing from ``tools/list`` and refused by
``tools/call``, for every client.
"""

from fnmatch import fnmatchcase

from mcp.server.fastmcp.tools import Tool
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class ToolAccess(BaseSettings):
    """Settings of their own, so that a missing Listmonk setting cannot turn
    them off."""

    read_only: bool = Field(
        default=False, description="Offer only tools that change nothing"
    )
    tools: str = Field(
        default="", description="Comma-separated tools to offer; * matches any text"
    )
    disabled_tools: str = Field(
        default="", description="Comma-separated tools to switch off"
    )

    model_config = SettingsConfigDict(
        env_prefix="LISTMONK_MCP_",
        env_file=".env",
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        extra="ignore",
    )

    def choose(self, tools: dict[str, Tool]) -> dict[str, Tool]:
        """The tools to offer. A name that matches no tool is an error: a typing
        mistake must not leave a tool on."""
        only = _patterns("LISTMONK_MCP_TOOLS", self.tools, tools)
        off = _patterns("LISTMONK_MCP_DISABLED_TOOLS", self.disabled_tools, tools)
        chosen = {
            name: tool
            for name, tool in tools.items()
            if (not only or _matches(name, only))
            and not _matches(name, off)
            and (not self.read_only or reads(tool))
        }
        if not chosen:
            raise ValueError("these settings switch off every tool")
        return chosen


def reads(tool: Tool) -> bool:
    """Whether the tool changes nothing."""
    return tool.annotations is not None and tool.annotations.readOnlyHint is True


def _matches(name: str, patterns: list[str]) -> bool:
    return any(fnmatchcase(name, pattern) for pattern in patterns)


def _patterns(setting: str, value: str, tools: dict[str, Tool]) -> list[str]:
    patterns = [item.strip() for item in value.split(",") if item.strip()]
    for pattern in patterns:
        if not any(fnmatchcase(name, pattern) for name in tools):
            raise ValueError(f"{setting}: there is no tool named {pattern}")
    return patterns
