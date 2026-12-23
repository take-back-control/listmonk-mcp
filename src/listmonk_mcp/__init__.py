"""Listmonk MCP Server package."""

# Core components
from .client import ListmonkAPIError, ListmonkClient
from .config import Config, get_config
from .server import __version__, mcp

__all__ = [
    "ListmonkClient",
    "ListmonkAPIError",
    "Config",
    "get_config",
    "mcp",
    "__version__",
]
