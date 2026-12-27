"""The page at ``/``, for people who open the server's address in a browser.

It says what the server is and how to connect. It names no version and no
setting: anyone can open it.
"""

import base64
import hashlib
import html
import os

from starlette.requests import Request
from starlette.responses import HTMLResponse, Response

from .views import ui_file

SOURCE = "https://github.com/take-back-control/listmonk-mcp"
_DARK = (
    "if(matchMedia('(prefers-color-scheme: dark)').matches)"
    "document.documentElement.dataset.theme='dark'"
)
# Client and how to add the server there; {} stands for the address.
_CONNECT = (
    ("Claude (web, desktop, mobile)",
     "Settings, Connectors, Add custom connector, then paste the address and give the token as the bearer token. This needs a client that can send one; sign-in with OAuth is not offered."),
    ("Claude Code",
     '<code>claude mcp add --transport http listmonk {} --header "Authorization: Bearer &lt;token&gt;"</code>'),
    ("Others", "Any client that supports MCP over Streamable HTTP and can send a fixed bearer token."),
)


def address(allowed_hosts: str | None = None) -> str:
    """What a client connects to: the first public host name, or this machine."""
    hosts = os.environ.get("LISTMONK_MCP_ALLOWED_HOSTS", "") if allowed_hosts is None else allowed_hosts
    names = [h.strip().lower() for h in hosts.split(",") if h.strip()]
    inside = (".local", ".svc", ".internal")
    first = next((h for h in names if not h.split(":")[0].endswith(inside)), "")
    if first:
        return f"https://{first}/mcp/"
    port = (os.environ.get("LISTMONK_MCP_BIND_ADDR") or ":3000").rpartition(":")[2]
    return f"http://localhost:{port}/mcp/"


def _hash(text: str) -> str:
    digest = hashlib.sha256(text.encode()).digest()
    return f"'sha256-{base64.b64encode(digest).decode()}'"


class StartPage:
    def __init__(self, url: str) -> None:
        shown = html.escape(url)
        style = ui_file("kit.css") + ui_file("start.css")
        script = ui_file("start.js")
        connect = "".join(
            f"<div><dt>{client}</dt><dd>{how.replace('{}', shown)}</dd></div>"
            for client, how in _CONNECT
        )
        self.html = (
            '<!doctype html><html lang="en"><head><meta charset="utf-8">'
            "<title>listmonk-mcp for AI assistants</title>"
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<meta name="robots" content="noindex">'
            f"<style>{style}</style><script>{_DARK}</script></head><body><main>"
            "<h1>listmonk-mcp for AI assistants</h1>"
            "<p>Your Listmonk newsletters for Claude and other AI clients: campaigns, "
            "subscribers, lists and templates. It works with a token from the person "
            "who runs this server.</p>"
            f'<div class="addr"><code>{shown}</code><button type="button" hidden>Copy</button></div>'
            f"<h2>How to connect</h2><dl>{connect}</dl>"
            f'<footer>Open source: <a href="{SOURCE}">{SOURCE}</a></footer></main>'
            f"<script>{script}</script></body></html>"
        )
        self.headers = {
            "Content-Security-Policy": (
                f"default-src 'none'; style-src {_hash(style)}; "
                f"script-src {_hash(_DARK)} {_hash(script)}; "
                "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
            ),
            "Cache-Control": "public, max-age=300",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
        }

    async def show(self, request: Request) -> Response:
        return HTMLResponse(self.html, headers=self.headers)
