"""Bearer authentication for the streamable-HTTP transport.

Every request to the MCP endpoint must carry ``Authorization: Bearer <token>``.
The server never holds a token in plaintext: it is configured with the SHA-256
hex digests of the tokens it accepts, ``LISTMONK_MCP_AUTH_TOKEN_SHA256``, comma
separated so a token can be rotated without downtime. A request is checked
before the MCP session manager sees it, so an anonymous caller gets ``401`` and
no session, no tool list and no tool call.

The HTTP transport refuses to start without at least one digest, and there is
no way round that: a development server takes the digest of a development
token like any other.
stdio is not affected: it is a local process talking to its parent.

``/health`` stays unauthenticated. It is what the kubelet probes, and it
carries no Listmonk detail.

There are two identities. The read identity (``LISTMONK_MCP_AUTH_TOKEN_SHA256``)
can use every tool but never send. The send identity
(``LISTMONK_MCP_SEND_TOKEN_SHA256``) is a separate token held only by the
client mount that asks a person before every call; :mod:`listmonk_mcp.send_gate`
lets campaign sends through for it alone. The middleware records which
identity a request carries in the ASGI scope state (:data:`IDENTITY_KEY`), so a
tool reads it from the request instead of trusting an argument. A digest may
not be both: the identities must be distinct tokens.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final

from starlette.types import ASGIApp, Receive, Scope, Send

from . import metrics

logger = logging.getLogger(__name__)

ENV_TOKEN_SHA256: Final = "LISTMONK_MCP_AUTH_TOKEN_SHA256"
ENV_SEND_TOKEN_SHA256: Final = "LISTMONK_MCP_SEND_TOKEN_SHA256"

# Key in the ASGI scope state; the value is READ or SEND.
IDENTITY_KEY: Final = "listmonk_mcp_identity"
READ: Final = "read"
SEND: Final = "send"

_DIGEST_RE: Final = re.compile(r"^[0-9a-f]{64}$")

# RFC 6750. No error_description: it would tell a prober which of "absent",
# "malformed" and "wrong" it hit.
_CHALLENGE: Final = b'Bearer realm="listmonk-mcp"'
_BODY: Final = b'{"error":"unauthorized"}'


class AuthConfigError(ValueError):
    """The auth configuration is missing or malformed. Startup must stop."""


@dataclass(frozen=True)
class AuthSettings:
    digests: tuple[bytes, ...]
    send_digests: tuple[bytes, ...] = ()

    def __post_init__(self) -> None:
        if not self.digests:
            raise AuthConfigError("at least one token digest is required")
        if set(self.digests) & set(self.send_digests):
            raise AuthConfigError("the send token must differ from every read token")


def token_digest(token: str) -> str:
    """SHA-256 hex digest of a token, the form the server is configured with."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _digests(source: Mapping[str, str], name: str) -> list[bytes]:
    digests: list[bytes] = []
    for part in source.get(name, "").split(","):
        item = part.strip().lower()
        if not item:
            continue
        if not _DIGEST_RE.match(item):
            # Never echo the value: it may be a plaintext token pasted into
            # the wrong variable.
            raise AuthConfigError(
                f"{name} entries must be 64 hex characters "
                "(the SHA-256 of a token, not the token itself)"
            )
        digests.append(bytes.fromhex(item))
    return digests


def settings_from_env(env: Mapping[str, str] | None = None) -> AuthSettings:
    """Read and validate the auth settings. Raises :class:`AuthConfigError`."""
    source = os.environ if env is None else env
    digests = _digests(source, ENV_TOKEN_SHA256)
    send_digests = _digests(source, ENV_SEND_TOKEN_SHA256)

    if not digests:
        raise AuthConfigError(
            f"refusing to serve MCP over HTTP without authentication: set "
            f"{ENV_TOKEN_SHA256} to the SHA-256 of the client token"
        )
    return AuthSettings(digests=tuple(digests), send_digests=tuple(send_digests))


def _bearer_token(scope: Scope) -> str | None:
    for name, value in scope.get("headers", []):
        if name == b"authorization":
            try:
                text = value.decode("latin-1")
            except UnicodeDecodeError:  # pragma: no cover - latin-1 decodes all bytes
                return None
            scheme, _, token = text.partition(" ")
            if scheme.lower() != "bearer":
                return None
            token = token.strip()
            return token or None
    return None


def identity(settings: AuthSettings, scope: Scope) -> str | None:
    """READ or SEND for a request carrying a configured token, else None."""
    token = _bearer_token(scope)
    if token is None:
        return None
    presented = hashlib.sha256(token.encode("utf-8")).digest()
    # Compare against every digest, so timing does not reveal which one (or
    # whether any) matched early.
    read = send = False
    for digest in settings.digests:
        read |= hmac.compare_digest(presented, digest)
    for digest in settings.send_digests:
        send |= hmac.compare_digest(presented, digest)
    if send:
        return SEND
    return READ if read else None


def is_authorized(settings: AuthSettings, scope: Scope) -> bool:
    """Whether the request carries a token whose digest is configured."""
    return identity(settings, scope) is not None


_KNOWN_METHODS: Final = frozenset(
    {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}
)


def path_class(path: str) -> str:
    """The endpoint a request was for, from a fixed set; never the raw path."""
    if path == "/mcp" or path.startswith("/mcp/"):
        return "mcp"
    if path == "/health":
        return "health"
    return "other"


def method_class(method: str) -> str:
    """The request method, or OTHER for an extension method a client made up."""
    return method if method in _KNOWN_METHODS else "OTHER"


def log_rejection(scope: Scope) -> None:
    """One WARNING line per rejected request, with fixed fields only.

    Status, method, endpoint class and a reason code. No header value, token,
    query string or body: anything a caller sent may be a secret pasted into
    the wrong place. The reason separates an absent credential from one that
    did not match; the 401 itself still says neither.
    """
    reason = "missing" if _bearer_token(scope) is None else "rejected"
    logger.warning(
        "rejected request status=401 method=%s path_class=%s reason=%s",
        method_class(str(scope.get("method", ""))) if scope["type"] == "http" else "-",
        path_class(str(scope.get("path", ""))),
        reason,
    )


class BearerAuthMiddleware:
    """ASGI middleware: ``401`` for any HTTP request without a valid token."""

    def __init__(
        self,
        app: ASGIApp,
        settings: AuthSettings,
        exempt_paths: frozenset[str] = frozenset(),
    ) -> None:
        self.app = app
        self.settings = settings
        self.exempt_paths = exempt_paths

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        kind = scope["type"]
        if kind == "lifespan":
            await self.app(scope, receive, send)
            return
        if kind == "http" and scope.get("path") in self.exempt_paths:
            await self.app(scope, receive, send)
            return
        who = identity(self.settings, scope)
        if who is not None:
            metrics.record_auth("ok")
            # Set unconditionally, so a value a client might smuggle into the
            # scope by other means can never survive.
            scope.setdefault("state", {})[IDENTITY_KEY] = who
            await self.app(scope, receive, send)
            return

        metrics.record_auth("rejected")
        log_rejection(scope)
        if kind != "http":
            # websocket, or anything else: no route here wants it unauthenticated.
            await send({"type": "websocket.close", "code": 1008})
            return
        await send(
            {
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"www-authenticate", _CHALLENGE),
                    (b"content-length", str(len(_BODY)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": _BODY})
