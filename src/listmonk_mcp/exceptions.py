"""Turn a failed tool call into an MCP error result."""

import logging
import uuid
from typing import Any

import httpx
from mcp.server.fastmcp.exceptions import ToolError

from .client import ListmonkAPIError

logger = logging.getLogger(__name__)


async def safe_execute_async(func: Any) -> Any:
    """Run a tool body. Every failure is raised as a ToolError, because FastMCP
    reports a returned string as a success."""
    try:
        return await func()
    except ToolError:
        raise
    except ListmonkAPIError as e:
        raise ToolError(str(e)) from None
    except (httpx.InvalidURL, UnicodeEncodeError):
        raise ToolError(
            "An argument is too long or contains broken characters. Shorten or retype it."
        ) from None
    except Exception:
        # Never return the traceback or the exception text: both carry
        # internals (paths, library state) to whoever called the tool. Log it
        # with a reference the caller can quote.
        ref = uuid.uuid4().hex[:12]
        logger.exception("unexpected error in tool (ref %s)", ref)
        raise ToolError(f"unexpected server error (ref {ref})") from None
