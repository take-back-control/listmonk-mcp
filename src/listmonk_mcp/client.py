"""Listmonk API client abstraction using httpx."""

import asyncio
import base64
import binascii
import html
import itertools
import logging
import os
import re
import stat
import uuid
import weakref
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import httpx
from httpx import AsyncClient, Response

from .config import Config

logger = logging.getLogger(__name__)


class ListmonkAPIError(Exception):
    """Base exception for Listmonk API errors."""


_AGAIN = "Try again in a few minutes."
_AGAIN_SOON = "Try again in a minute."
_MAYBE_DONE = "Listmonk may have applied the change; check before repeating it."


def _no_answer(error: httpx.RequestError, changes: bool) -> str:
    """Why Listmonk gave no answer, without its address."""
    if isinstance(error, httpx.ConnectError | httpx.ConnectTimeout):
        return f"Listmonk cannot be reached. {_AGAIN}"
    slow = isinstance(error, httpx.TimeoutException)
    reason = "Listmonk did not answer in time." if slow else "The connection to Listmonk broke off."
    # A request that waited for a free connection was never sent.
    sent = not isinstance(error, httpx.PoolTimeout)
    return f"{reason} {_MAYBE_DONE if changes and sent else _AGAIN}"


def _status_text(status: int) -> str:
    """What a status without a usable message means, and what to do next."""
    if status == 401:
        return (
            "Listmonk does not accept this server's API user (HTTP 401). Whoever runs the server must check "
            "LISTMONK_MCP_USERNAME and LISTMONK_MCP_PASSWORD; trying again does not help."
        )
    if status == 413:
        return "This is too large for Listmonk or the proxy before it (HTTP 413)."
    if status == 429:
        return f"Listmonk gets too many requests (HTTP 429). {_AGAIN_SOON}"
    if status in (502, 503, 504):
        return f"Listmonk is not available right now (HTTP {status}). {_AGAIN}"
    if status >= 500:
        return f"Listmonk had an internal error (HTTP {status}); its log says more."
    return f"Listmonk returned HTTP {status}"


class ListmonkServerError(ListmonkAPIError):
    """A failure inside Listmonk, whose detail is withheld."""


class ListmonkRefusal(ListmonkAPIError):
    """Listmonk understood the request and refused it, so nothing was changed."""


class PartialChange(ListmonkAPIError):
    """A later request failed after an earlier one had changed something."""


class SubscriberNotFound(ListmonkAPIError):
    """No subscriber has this address."""


class RequestValidationError(ListmonkAPIError):
    """A request refused before anything is sent to Listmonk."""


# A path segment is a plain name or number. Anything else could steer an
# interpolated argument to another endpoint: update_setting("../campaigns/316/
# status") was PUT /api/campaigns/316/status, a campaign send past the gate.
# Database error text in a Listmonk message (lib/pq errors, SQLSTATE codes).
# A placeholder that fails for everyone: a field that Listmonk's own records
# lack. Other faults of a preview can come from its made-up subscriber, whose
# attributes differ from those of a real one.
_UNKNOWN_FIELD = re.compile(
    r"can't evaluate field \S+ in type \*?(models|manager)\."
    r"|at <\(?\$?\.(Subscriber|Campaign)\)?\.(?!Attribs\b)[^>]*>: can't evaluate field"
)
_DB_ERROR_TEXT = re.compile(r"\bpq:|SQLSTATE|\bERROR:\s", re.IGNORECASE)

_SAFE_SEGMENT = re.compile(r"^[A-Za-z0-9_.:-]+$")


def _check_endpoint(endpoint: str) -> None:
    path = endpoint.lstrip("/")
    for segment in path.split("/"):
        if segment in ("", ".", "..") or not _SAFE_SEGMENT.match(segment):
            raise RequestValidationError(f"refused request path {endpoint!r}")


class MediaValidationError(RequestValidationError):
    """A media file that is refused before anything is sent to Listmonk."""


# Extensions this client uploads, with the content type it declares and a check
# that the bytes are what the extension claims. Listmonk's own default
# `upload.extensions` also allows "*"; the MCP is deliberately narrower.
MEDIA_CONTENT_TYPES: dict[str, str] = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
}

_SVG_ELEMENT = re.compile(r"<svg[\s>/]")

# What can run a script when an SVG is opened directly: script elements, HTML
# inside the SVG, event handlers, javascript: URLs and XSL stylesheets. Custom
# entities and another declared encoding could hide any of them from this check.
_SVG_ACTIVE = re.compile(
    r"<([^\s<>/:]+:)?(script|foreignObject)\b|www\.w3\.org/1999/xhtml|\son\w+\s*="
    r"|<\?xml-stylesheet|<!ENTITY",
    re.IGNORECASE,
)
_SVG_OTHER_ENCODING = re.compile(
    r"\s*<\?xml[^>]*\sencoding\s*=\s*[\"'](?!utf-8[\"'])", re.IGNORECASE
)


def _svg_can_run_script(text: str) -> bool:
    decoded = html.unescape(text)
    # URL parsers drop tabs and newlines, so "java&#10;script:" still runs.
    urls = re.sub(r"[\t\r\n]", "", decoded).lower()
    return bool(
        _SVG_ACTIVE.search(text)
        or _SVG_ACTIVE.search(decoded)
        or _SVG_OTHER_ENCODING.match(text)
        or "javascript:" in urls
    )


def _looks_like(ext: str, data: bytes) -> bool:
    if ext in (".jpg", ".jpeg"):
        return data.startswith(b"\xff\xd8\xff")
    if ext == ".png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if ext == ".gif":
        return data[:6] in (b"GIF87a", b"GIF89a")
    if ext == ".webp":
        return data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    if ext == ".svg":
        # Text, not parsed: an XML parser on caller-supplied bytes is attack
        # surface this check does not need. Listmonk serves the file as is.
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            return False
        return text.lstrip().startswith("<") and bool(_SVG_ELEMENT.search(text))
    return False


def _media_type(filename: str) -> tuple[str, str]:
    """Return (extension, content type) or refuse an unsupported type."""
    ext = Path(filename).suffix.lower()
    if ext not in MEDIA_CONTENT_TYPES:
        supported = ", ".join(sorted(MEDIA_CONTENT_TYPES))
        raise MediaValidationError(
            f"Unsupported file type {ext or '(none)'!r} for {filename!r}; supported: {supported}"
        )
    return ext, MEDIA_CONTENT_TYPES[ext]


def _check_size(size: int, max_bytes: int | None, filename: str) -> None:
    if size == 0:
        raise MediaValidationError(f"File {filename!r} is empty")
    if max_bytes is not None and size > max_bytes:
        raise MediaValidationError(
            f"File {filename!r} is {size} bytes; the upload limit is {max_bytes} bytes"
        )


def _check_content(ext: str, data: bytes, filename: str) -> None:
    if not _looks_like(ext, data):
        kind = ext.lstrip(".").upper().replace("JPG", "JPEG")
        raise MediaValidationError(f"File {filename!r} is not a valid {kind} image")
    if ext == ".svg" and _svg_can_run_script(data.decode("utf-8-sig")):
        # Listmonk serves uploads unchanged on the admin pages' origin, where a
        # script could send a campaign with the admin's login.
        raise MediaValidationError(
            f"File {filename!r} contains a script or something that can run one. "
            "Save it as a plain UTF-8 SVG without scripts, event handlers, "
            "embedded HTML or custom entities"
        )


def read_media_file(file_path: str, max_bytes: int | None) -> tuple[str, bytes, str]:
    """Read and validate a file on the server's own filesystem.

    Opened once and checked on the descriptor, so the file cannot be swapped
    between the check and the read; O_NONBLOCK keeps a FIFO from blocking the
    open; the read is bounded at max_bytes + 1, so a file that grows after
    fstat is still refused without reading all of it. Returns (filename,
    content, content type).
    """
    path = Path(file_path)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except FileNotFoundError:
        raise MediaValidationError(
            f"File not found: {file_path} (on the MCP server's host). file_path is read "
            "by the server process; from a client on another host, send the bytes as "
            "content_base64 with filename instead"
        ) from None
    except PermissionError as e:
        raise MediaValidationError(f"File {file_path} is not readable: {e.strerror}") from None
    except (OSError, ValueError) as e:  # ValueError: NUL in the path
        reason = e.strerror if isinstance(e, OSError) else str(e)
        raise MediaValidationError(f"File {file_path} is not accessible: {reason}") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise MediaValidationError(f"{file_path} is not a regular file")
        ext, content_type = _media_type(path.name)
        # Refuse an oversized file from its size, before reading it into memory.
        _check_size(info.st_size, max_bytes, path.name)
        with os.fdopen(fd, "rb") as handle:
            fd = -1  # owned by handle now
            try:
                data = handle.read() if max_bytes is None else handle.read(max_bytes + 1)
            except OSError as e:
                raise MediaValidationError(
                    f"File {file_path} is not readable: {e.strerror}"
                ) from None
    finally:
        if fd >= 0:
            os.close(fd)
    _check_size(len(data), max_bytes, path.name)
    _check_content(ext, data, path.name)
    return path.name, data, content_type


def _decoded_length(encoded: str) -> int:
    """The exact byte length base64 ``encoded`` decodes to, without decoding."""
    return len(encoded) // 4 * 3 - len(encoded) + len(encoded.rstrip("="))


def decode_media_content(
    content_base64: str, filename: str | None, max_bytes: int | None
) -> tuple[str, bytes, str]:
    """Decode and validate bytes sent by the caller. Returns as read_media_file."""
    if not filename:
        raise MediaValidationError("filename is required with content_base64")
    if (
        filename in (".", "..")
        or Path(filename).name != filename
        or "\\" in filename
        or "\x00" in filename
    ):
        raise MediaValidationError(f"filename must be a plain file name, got {filename!r}")
    ext, content_type = _media_type(filename)
    if max_bytes is not None:
        # Refuse before copying: line-wrapped base64 is at most a few percent
        # whitespace, so twice the encoded limit bounds what normalising costs.
        encoded_limit = (max_bytes + 2) // 3 * 4
        if len(content_base64) > 2 * encoded_limit + 1024:
            raise MediaValidationError(
                f"File {filename!r} is over the upload limit of {max_bytes} bytes"
            )
    encoded = "".join(content_base64.split())
    if len(encoded) % 4:
        raise MediaValidationError(f"content_base64 for {filename!r} is not valid base64")
    if max_bytes is not None and _decoded_length(encoded) > max_bytes:
        # Exact, padding included, and before anything is decoded.
        raise MediaValidationError(
            f"File {filename!r} is {_decoded_length(encoded)} bytes; "
            f"the upload limit is {max_bytes} bytes"
        )
    try:
        data = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        raise MediaValidationError(f"content_base64 for {filename!r} is not valid base64") from None
    _check_size(len(data), max_bytes, filename)
    _check_content(ext, data, filename)
    return filename, data, content_type


def _is_past(send_at: Any) -> bool:
    """Whether a send date as Listmonk returns it (RFC 3339) has passed."""
    return isinstance(send_at, str) and datetime.fromisoformat(send_at) <= datetime.now(UTC)


def _moment(name: str, value: str, outcome: str) -> str:
    """A moment as Listmonk reads it: with seconds and a time zone."""
    try:
        at = datetime.fromisoformat(value.strip())
    except ValueError:
        at = None
    if at is None or at.tzinfo is None:
        raise RequestValidationError(
            f"invalid {name} {value!r}: it needs a date, a time and a time zone, such as "
            f"2027-01-05T09:00:00+08:00. {outcome}"
        )
    return at.isoformat(timespec="seconds").replace("+00:00", "Z")


def _inclusive_end(value: str) -> str:
    """The end of an analytics period; a plain date covers its whole day."""
    # No zone: like a plain date, it is read in the database's own.
    return f"{value}T23:59:59.999999" if len(value) == 10 else value


def _check_date(name: str, value: str) -> None:
    try:
        if not re.match(r"\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2}|$)", value):
            raise ValueError
        datetime.fromisoformat(value)
    except ValueError:
        raise RequestValidationError(
            f"invalid {name} {value!r}; use a date such as 2026-01-31 or 2026-01-31T10:00:00Z"
        ) from None


def _setting_needs(value: Any, current: Any) -> str | None:
    """What a setting must be when ``value`` cannot replace ``current``."""
    if isinstance(current, dict):
        if not isinstance(value, dict) or value.keys() - current.keys():
            return f"an object with no other keys than {', '.join(current)}"
        for key, item in value.items():
            if needs := _setting_needs(item, current[key]):
                return f"an object in which {key!r} is {needs}"
        return None
    if isinstance(current, bool):
        return None if isinstance(value, bool) else "true or false"
    if isinstance(current, str):
        return None if isinstance(value, str) else "a text"
    if isinstance(current, int | float):
        # Listmonk has only whole numbers, and cannot read 500.0 as one.
        whole = isinstance(value, int) and not isinstance(value, bool) and abs(value) < 2**31
        return None if whole else "a whole number"
    # A list, or null for one never set.
    texts = isinstance(value, list) and all(isinstance(item, str) for item in value)
    return None if texts else "a list of texts"


def _is_masked(value: Any) -> bool:
    """Whether a settings value holds a secret as get_settings masks it."""
    if isinstance(value, dict):
        return any(_is_masked(v) for v in value.values())
    if isinstance(value, list):
        return any(_is_masked(v) for v in value)
    return isinstance(value, str) and bool(value) and not value.strip("•")


class ListmonkClient:
    """Async HTTP client for Listmonk API operations."""

    def __init__(self, config: Config):
        self.config = config
        self.base_url = config.url.rstrip('/')
        self._client: AsyncClient | None = None
        # One lock per campaign, list or template being changed; an entry goes when
        # its last user does.
        self._locks: weakref.WeakValueDictionary[str, asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )
        self._settings_lock = asyncio.Lock()

    async def __aenter__(self) -> "ListmonkClient":
        """Async context manager entry."""
        await self.connect()
        return self

    async def __aexit__(self, exc_type: type[BaseException] | None, exc_val: BaseException | None, exc_tb: object) -> None:
        """Async context manager exit."""
        await self.close()

    async def connect(self) -> None:
        """Initialize the HTTP client with authentication."""
        # Use API token authentication format: "username:token"
        auth_token = f"{self.config.username}:{self.config.password}"

        self._client = AsyncClient(
            timeout=self.config.timeout,
            limits=httpx.Limits(max_keepalive_connections=5, max_connections=10),
            headers={
                "User-Agent": "Listmonk-MCP-Server",
                "Accept": "application/json",
                "Authorization": f"token {auth_token}"
            }
        )

        # Test connection with health check
        await self.health_check()

    async def close(self) -> None:
        """Close the HTTP client."""
        if self._client:
            await self._client.aclose()
            self._client = None

    def _get_client(self) -> AsyncClient:
        """Get the HTTP client, raising error if not connected."""
        if self._client is None:
            raise RuntimeError("Client not connected. Call connect() first or use as async context manager.")
        return self._client

    def _build_url(self, endpoint: str) -> str:
        """Build full URL from endpoint. Refuses traversal and anything that is
        not a plain path segment, before any request (see _check_endpoint)."""
        _check_endpoint(endpoint)
        return urljoin(f"{self.base_url}/", endpoint.lstrip('/'))

    async def _request(
        self,
        method: str,
        endpoint: str,
        params: dict[str, Any] | None = None,
        json_data: Any = None,
        form_data: dict[str, str] | None = None,
        retry_count: int = 0
    ) -> dict[str, Any]:
        """Make HTTP request with retry logic and error handling."""
        url = self._build_url(endpoint)
        client = self._get_client()

        try:
            response = await client.request(
                method=method,
                url=url,
                params=params,
                json=json_data,
                data=form_data,
            )

            return await self._handle_response(response, page=endpoint.endswith("/preview"))

        except httpx.RequestError as e:
            # Listmonk may have acted on a write whose reply never came, so a
            # write is repeated only when the connection was never made.
            unsent = isinstance(e, httpx.ConnectError | httpx.ConnectTimeout)
            slow = isinstance(e, httpx.TimeoutException)
            if (method == "GET" or unsent) and not slow and retry_count < self.config.max_retries:
                await asyncio.sleep(2 ** retry_count)  # Exponential backoff
                return await self._request(method, endpoint, params, json_data, form_data, retry_count + 1)

            raise ListmonkAPIError(_no_answer(e, changes=method != "GET")) from e

    async def _handle_response(self, response: Response, page: bool = False) -> dict[str, Any]:
        """The data of a response. ``page``: a web page is the expected answer."""
        try:
            response_data = response.json()
        except Exception:
            response_data = {"text": response.text}
            if response.is_success and response.text.strip() and not page:
                raise ListmonkAPIError(
                    "Listmonk's address answered with a web page instead of data. It may be in "
                    "maintenance, or LISTMONK_MCP_URL is not its address."
                ) from None

        if response.is_success:
            return response_data  # type: ignore[no-any-return]

        # Handle API errors. A 5xx, or any message carrying database error
        # text, is reduced to its status and a reference: Listmonk returns
        # database errors verbatim, and their text can carry data the caller
        # must not see. Neither the message nor the body is kept or logged.
        status = response.status_code
        raw = response_data.get("message") if isinstance(response_data, dict) else None
        # Listmonk says "invalid session" for a wrong password.
        error_message = raw if isinstance(raw, str) and raw and status != 401 else _status_text(status)
        if status == 403:
            error_message += ". The role of this server's API user in Listmonk decides what it may do."
        if status >= 500 or _DB_ERROR_TEXT.search(error_message):
            ref = uuid.uuid4().hex[:12]
            logger.warning("Listmonk returned HTTP %d; detail withheld (ref %s)", status, ref)
            lost = status in (502, 504) and response.request.method != "GET"
            text = _status_text(status)
            if lost:
                text = text.replace(_AGAIN, _MAYBE_DONE)
            raise ListmonkServerError(f"{text} (ref {ref})")
        raise ListmonkRefusal(error_message)

    # Health and Authentication
    async def health_check(self) -> dict[str, Any]:
        """Check if Listmonk server is healthy and accessible."""
        return await self._request("GET", "/api/health")

    # Subscriber Operations
    async def get_subscriber(self, subscriber_id: int) -> dict[str, Any]:
        """Get subscriber by ID."""
        return await self._request("GET", f"/api/subscribers/{subscriber_id}")

    async def get_subscriber_by_email(self, email: str) -> dict[str, Any]:
        """Get subscriber by email address.

        Uses Listmonk's ``search`` and picks the exact address here: no
        caller input is ever sent as SQL (see AGENTS.md).
        """
        wanted = email.strip().lower()
        params = {"search": re.escape(email.strip()), "per_page": 100}
        response = await self._request("GET", "/api/subscribers", params=params)

        for row in (response.get("data") or {}).get("results") or []:
            if isinstance(row, dict) and str(row.get("email", "")).strip().lower() == wanted:
                return {"data": row}
        raise SubscriberNotFound(
            f"Subscriber with email {email[:320]} not found. search_subscribers finds people "
            "by part of a name or address."
        )

    async def search_subscribers(
        self, text: str, page: int = 1, per_page: int = 20, list_id: int | None = None
    ) -> dict[str, Any]:
        """Find subscribers by part of a name or address. ``text`` is never SQL.

        Listmonk reads ``search`` as a regular expression, so it is escaped.
        """
        text = text.strip()
        if not text:
            raise RequestValidationError("text is empty; give part of a name or address")
        params = {"search": re.escape(text), "page": page, "per_page": per_page}
        if list_id is not None:
            params["list_id"] = list_id
        return await self._request("GET", "/api/subscribers", params=params)

    # Every subscriber create and update below sends no lists and
    # preconfirm_subscriptions: true. That is what keeps Listmonk v6.1.0's
    # opt-in hook from running at all (core.InsertSubscriber and
    # UpdateSubscriberWithLists call it only without preconfirm), and with no
    # lists in the request it creates and confirms no subscription. List
    # membership changes only through PUT /api/subscribers/lists, which never
    # runs the hook (measured). A read-then-decide check here was racy: a list
    # switched to double opt-in between the read and the write still mailed.

    async def create_subscriber(
        self,
        email: str,
        name: str,
        status: str = "enabled",
        attribs: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create a subscriber with no lists. Add lists with add_subscriptions."""
        data = {
            "email": email,
            "name": name,
            "status": status,
            "lists": [],
            "attribs": attribs or {},
            "preconfirm_subscriptions": True,
        }
        return await self._request("POST", "/api/subscribers", json_data=data)

    async def add_subscriptions(
        self, subscriber_ids: list[int], list_ids: list[int], subscription_status: str
    ) -> dict[str, Any]:
        """Subscribe to lists with an explicit status. Sends no opt-in mail."""
        if subscription_status not in ("confirmed", "unconfirmed", "unsubscribed"):
            raise RequestValidationError(f"invalid subscription status {subscription_status!r}")
        return await self.manage_subscriber_lists(subscriber_ids, list_ids, "add", subscription_status)

    async def set_subscriber_lists(self, subscriber_id: int, list_ids: list[int]) -> bool:
        """Make the subscriber's visible lists exactly ``list_ids``.

        Returns whether anything was changed. Raises PartialChange when lists
        were added but the others could not be removed.

        New subscriptions are added ``unconfirmed`` and existing ones keep
        their status. Lists this credential cannot see are not touched (Listmonk
        does not return them), which is what PUT and PATCH did too.
        """
        data = (await self.get_subscriber(subscriber_id)).get("data") or {}
        current = {row.get("id") for row in data.get("lists") or [] if isinstance(row, dict)}
        target = set(list_ids)
        to_add = sorted(target - current)
        to_remove = sorted(lid for lid in current - target if isinstance(lid, int))
        if to_add:
            await self.add_subscriptions([subscriber_id], to_add, "unconfirmed")
        if to_remove:
            try:
                await self.manage_subscriber_lists([subscriber_id], to_remove, "remove")
            except ListmonkAPIError as e:
                if not to_add:
                    raise
                raise PartialChange(str(e)) from None
        return bool(to_add or to_remove)

    async def update_subscriber(
        self,
        subscriber_id: int,
        email: str | None = None,
        name: str | None = None,
        status: str | None = None,
        attribs: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Update the given fields of a subscriber; everything else is kept.

        PATCH, not PUT. Measured against Listmonk v6.1.0: PUT without
        ``lists`` deletes every subscription the subscriber has, and PUT
        without ``email`` is rejected. Lists are changed with
        set_subscriber_lists, never here (see create_subscriber).
        """
        data: dict[str, Any] = {}
        if email is not None:
            data["email"] = email
        if name is not None:
            data["name"] = name
        if status is not None:
            data["status"] = status
        if attribs is not None:
            data["attribs"] = attribs
        data["preconfirm_subscriptions"] = True

        return await self._request("PATCH", f"/api/subscribers/{subscriber_id}", json_data=data)

    async def delete_subscriber(self, subscriber_id: int) -> dict[str, Any]:
        """Delete a subscriber."""
        return await self._request("DELETE", f"/api/subscribers/{subscriber_id}")

    async def set_subscriber_status(self, subscriber_id: int, status: str) -> dict[str, Any]:
        """Set subscriber status ``enabled`` or ``disabled``.

        PATCH with ``preconfirm_subscriptions: true`` and no lists: no list
        change, no opt-in mail (see update_subscriber). Blocklisting has its
        own endpoint, :meth:`blocklist_subscriber`, which also unsubscribes.
        """
        data = {"status": status, "preconfirm_subscriptions": True}
        return await self._request("PATCH", f"/api/subscribers/{subscriber_id}", json_data=data)

    async def blocklist_subscriber(self, subscriber_id: int) -> dict[str, Any]:
        """Blocklist a single subscriber."""
        return await self._request("PUT", f"/api/subscribers/{subscriber_id}/blocklist")

    async def blocklist_subscribers(self, subscriber_ids: list[int]) -> dict[str, Any]:
        """Blocklist multiple subscribers in one call."""
        return await self._request(
            "PUT",
            "/api/subscribers/blocklist",
            json_data={"ids": subscriber_ids},
        )

    async def manage_subscriber_lists(
        self,
        subscriber_ids: list[int],
        target_list_ids: list[int],
        action: str,
        status: str | None = None,
    ) -> dict[str, Any]:
        """Bulk add / remove / unsubscribe subscribers from lists.

        Args:
            subscriber_ids: Subscriber IDs to update.
            target_list_ids: Lists to operate on.
            action: One of "add", "remove", "unsubscribe".
            status: Optional subscription status (e.g. "confirmed", "unconfirmed").
        """
        data: dict[str, Any] = {
            "ids": subscriber_ids,
            "action": action,
            "target_list_ids": target_list_ids,
        }
        if status is not None:
            data["status"] = status
        try:
            return await self._request("PUT", "/api/subscribers/lists", json_data=data)
        except ListmonkServerError as e:
            # Listmonk answers an unknown ID with 500.
            if "HTTP 500" not in str(e):
                raise
            raise ListmonkAPIError(f"{e}; check that the list and subscriber IDs exist") from None

    async def get_subscriber_activity(self, subscriber_id: int) -> dict[str, Any]:
        """Get a subscriber's activity log (opt-ins, bounces, list changes)."""
        return await self._request("GET", f"/api/subscribers/{subscriber_id}/activity")

    async def get_subscriber_bounces(self, subscriber_id: int) -> dict[str, Any]:
        """Get bounce records for a single subscriber."""
        return await self._request("GET", f"/api/subscribers/{subscriber_id}/bounces")

    async def delete_subscriber_bounces(self, subscriber_id: int) -> dict[str, Any]:
        """Delete all bounce records for a single subscriber."""
        return await self._request("DELETE", f"/api/subscribers/{subscriber_id}/bounces")

    # Bounce Operations
    async def get_bounces(
        self,
        page: int = 1,
        per_page: int = 20,
        campaign_id: int | None = None,
        source: str | None = None,
        order_by: str = "created_at",
        order: str = "desc",
    ) -> dict[str, Any]:
        """Get bounce records with pagination and filtering."""
        params: dict[str, Any] = {
            "page": page,
            "per_page": per_page,
            "order_by": order_by,
            "order": order,
        }
        if campaign_id is not None:
            params["campaign_id"] = campaign_id
        if source is not None:
            params["source"] = source
        return await self._request("GET", "/api/bounces", params=params)

    async def get_bounce(self, bounce_id: int) -> dict[str, Any]:
        """Get a single bounce record by ID."""
        return await self._request("GET", f"/api/bounces/{bounce_id}")

    async def delete_bounce(self, bounce_id: int) -> dict[str, Any]:
        """Delete a single bounce record."""
        return await self._request("DELETE", f"/api/bounces/{bounce_id}")

    async def delete_bounces(self, bounce_ids: list[int]) -> dict[str, Any]:
        """Delete the named bounce records."""
        params = {"id": [str(bid) for bid in bounce_ids]}
        return await self._request("DELETE", "/api/bounces", params=params)

    async def blocklist_bounced_subscribers(self) -> dict[str, Any]:
        """Blocklist every subscriber with a bounce record."""
        return await self._request("PUT", "/api/bounces/blocklist")

    # Subscriber Import Operations
    async def get_import_status(self) -> dict[str, Any]:
        """Get the status of the current/last subscriber import."""
        return await self._request("GET", "/api/import/subscribers")

    # List Operations
    async def get_lists(self) -> dict[str, Any]:
        """Get all mailing lists."""
        return await self._request("GET", "/api/lists", params={"per_page": "all"})

    async def get_list(self, list_id: int) -> dict[str, Any]:
        """Get mailing list by ID."""
        return await self._request("GET", f"/api/lists/{list_id}")

    async def create_list(
        self,
        name: str,
        type: str = "public",
        optin: str = "single",
        tags: list[str] | None = None,
        description: str | None = None
    ) -> dict[str, Any]:
        """Create a new mailing list."""
        data = {
            "name": name,
            "type": type,
            "optin": optin,
            "tags": tags or [],
        }
        if description:
            data["description"] = description

        return await self._request("POST", "/api/lists", json_data=data)

    async def update_list(
        self,
        list_id: int,
        name: str | None = None,
        type: str | None = None,
        optin: str | None = None,
        tags: list[str] | None = None,
        description: str | None = None
    ) -> dict[str, Any]:
        """Update an existing mailing list.

        The saved name and tags are sent when the caller gives none, so that
        the PUT cannot clear them.
        """
        if description == "":
            raise RequestValidationError(
                "Listmonk ignores an empty description, so it cannot be cleared here. "
                "Nothing was changed."
            )
        async with self._lock("list", list_id):
            current = (await self.get_list(list_id)).get("data") or {}
            data: dict[str, Any] = {
                "name": current.get("name") if name is None else name,
                "tags": current.get("tags") or [] if tags is None else tags,
            }
            if type is not None:
                data["type"] = type
            if optin is not None:
                data["optin"] = optin
            if description is not None:
                data["description"] = description

            return await self._request("PUT", f"/api/lists/{list_id}", json_data=data)

    async def delete_list(self, list_id: int) -> dict[str, Any]:
        """Delete a mailing list."""
        return await self._request("DELETE", f"/api/lists/{list_id}")

    async def get_list_subscribers(self, list_id: int, page: int = 1, per_page: int = 20) -> dict[str, Any]:
        """Get subscribers for a specific list."""
        params = {"page": page, "per_page": per_page, "list_id": list_id}
        return await self._request("GET", "/api/subscribers", params=params)

    # Campaign Operations
    async def get_campaigns(
        self,
        page: int = 1,
        per_page: int = 20,
        status: str | None = None
    ) -> dict[str, Any]:
        """Get campaigns with pagination and filtering."""
        params: dict[str, Any] = {"page": page, "per_page": per_page}
        if status:
            params["status"] = status

        return await self._request("GET", "/api/campaigns", params=params)

    async def campaigns_with_template(self, template_id: int, status: str) -> list[int]:
        """The IDs of the campaigns in this status that use the template."""
        found: list[int] = []
        for page in itertools.count(1):
            data = (await self.get_campaigns(page, 100, status)).get("data") or {}
            rows = data.get("results") or []
            found += [c["id"] for c in rows if c.get("template_id") == template_id]
            if not rows or page * 100 >= data.get("total", 0):
                break
        return found

    async def get_campaign(self, campaign_id: int) -> dict[str, Any]:
        """Get campaign by ID."""
        return await self._request("GET", f"/api/campaigns/{campaign_id}")

    async def create_campaign(
        self,
        name: str,
        subject: str,
        lists: list[int],
        type: str = "regular",
        content_type: str | None = None,
        body: str | None = None,
        template_id: int | None = None,
        tags: list[str] | None = None,
        from_email: str | None = None,
        copy_of: int | None = None,
    ) -> dict[str, Any]:
        """Create a new campaign, from the saved one ``copy_of`` if given."""
        await self._check_lists(lists)
        base: dict[str, Any] = {}
        if copy_of is not None:
            base = (await self.get_campaign(copy_of)).get("data") or {}
            if "optin" in (type, base.get("type")):
                raise RequestValidationError(
                    "Listmonk writes the text of an opt-in campaign itself, so there is nothing to copy. "
                    'Create one with type "optin" and without copy_of. Nothing was created.'
                )
            saved_type = base.get("content_type") or "richtext"
            if content_type not in (None, saved_type) and not body:
                raise RequestValidationError(
                    f"Campaign {copy_of} is {saved_type}. For another content_type give the body too. "
                    "Nothing was created."
                )
        content_type = content_type or base.get("content_type") or "richtext"
        if template_id is not None:
            await self._check_template(template_id, content_type, imports=not body)
        data: dict[str, Any] = {
            "name": name,
            "subject": subject,
            "lists": lists,
            "type": type,
            "content_type": content_type,
            "tags": (base.get("tags") if tags is None else tags) or []
        }
        if base:
            data["media"] = self._saved_campaign_fields(base)["media"]
            data["attribs"] = base.get("attribs") or {}
            kept = ["messenger", "headers", "from_email"]
            visual = content_type == "visual"
            # Its template is only where a visual campaign got its content from.
            kept += [] if visual else ["template_id"]
            # A new body has no use for the old plain text or the old blocks, and the
            # content of a new visual template comes only into an empty campaign.
            renewed = body or (visual and template_id is not None)
            kept += [] if renewed else ["body", "body_source", "altbody"]
            data |= {key: base[key] for key in kept if base.get(key)}

        if body:
            data["body"] = body
        if template_id is not None:
            data["template_id"] = template_id
        if from_email:
            data["from_email"] = from_email

        return await self._request("POST", "/api/campaigns", json_data=data)

    # Listmonk drops an unknown list or an unusable template and reports success.
    async def _check_lists(self, list_ids: list[int]) -> None:
        data = (await self.get_lists()).get("data") or []
        rows = data.get("results") or [] if isinstance(data, dict) else data
        if unknown := sorted(set(list_ids) - {row.get("id") for row in rows}):
            raise RequestValidationError(
                f"There is no list with ID {', '.join(map(str, unknown))}. Nothing was changed."
            )

    async def _check_template(self, template_id: int, content_type: Any, imports: bool = False) -> None:
        """``imports``: a new visual campaign without a body takes that of a visual template."""
        wanted = "campaign"
        if content_type == "visual":
            if not imports:
                raise RequestValidationError(
                    "No template is applied to a visual campaign. Leave out template_id. "
                    "Nothing was changed."
                )
            wanted = "campaign_visual"
        kind = ((await self.get_template(template_id)).get("data") or {}).get("type")
        if kind != wanted:
            raise RequestValidationError(
                f"Template {template_id} has the type {kind}; one of type {wanted} "
                f"is needed here. Nothing was changed."
            )

    async def update_campaign(
        self,
        campaign_id: int,
        name: str | None = None,
        subject: str | None = None,
        lists: list[int] | None = None,
        body: str | Callable[[str], str] | None = None,
        tags: list[str] | None = None,
        template_id: int | None = None,
        from_email: str | None = None,
    ) -> dict[str, Any]:
        """Update an existing campaign.

        ``body`` may be a function from the saved body to the new one. It runs
        under the campaign's lock, so parallel edits do not undo each other.

        The saved media and attribs, and the saved lists when the caller gives
        none, are sent back so that the PUT cannot clear them. A scheduled campaign is
        refused: its send was approved with the content and lists it has.
        """
        async with self._lock("campaign", campaign_id):
            camp = (await self.get_campaign(campaign_id)).get("data") or {}
            if camp.get("status") == "scheduled":
                raise RequestValidationError(
                    f"Campaign {campaign_id} is scheduled and was not changed. "
                    "Set its status to draft first, then schedule it again."
                )
            data = self._saved_campaign_fields(camp)
            if lists is not None:
                await self._check_lists(lists)
                data["lists"] = lists
            elif not data["lists"]:
                raise RequestValidationError(
                    f"Campaign {campaign_id} was not changed: its list was deleted. Give lists in "
                    "update_campaign to edit it. To send it through this server, create it again."
                )
            if template_id is not None:
                await self._check_template(template_id, camp.get("content_type"))
                data["template_id"] = template_id
            if name is not None:
                data["name"] = name
            if subject is not None:
                data["subject"] = subject
            if body is not None:
                data["body"] = body(camp.get("body") or "") if callable(body) else body
            if tags is not None:
                data["tags"] = tags
            if from_email is not None:
                # Listmonk puts the sender of its settings in place of an empty one.
                data["from_email"] = from_email
            if _is_past(camp.get("send_at")):
                # Listmonk refuses every edit while the saved date is in the past.
                data["send_at"] = None

            return await self._request("PUT", f"/api/campaigns/{campaign_id}", json_data=data)

    def _lock(self, kind: str, item_id: int) -> asyncio.Lock:
        """The lock to hold from reading something to writing it back."""
        return self._locks.setdefault(f"{kind} {item_id}", asyncio.Lock())

    @staticmethod
    def _saved_campaign_fields(camp: dict[str, Any]) -> dict[str, Any]:
        """The fields every campaign PUT sends back so that it cannot clear them."""
        return {
            "lists": [lst.get("id") for lst in camp.get("lists") or [] if lst.get("id")],
            "media": [m.get("id") for m in camp.get("media") or [] if m.get("id")],
            "attribs": camp.get("attribs") or {},
        }

    async def _check_placeholders(self, campaign_id: int) -> None:
        """Refuse a campaign with an unknown placeholder. Listmonk would mark
        it finished without a single email, and it cannot be started again."""
        try:
            await self.get_campaign_preview(campaign_id)
        except ListmonkAPIError as e:
            if _UNKNOWN_FIELD.search(str(e)):
                raise ListmonkAPIError(
                    f"Campaign {campaign_id} has a placeholder that Listmonk does not know, "
                    f"so nothing was sent or scheduled: {e}"
                ) from None

    async def send_campaign(
        self, campaign_id: int, approve: Callable[[dict[str, Any]], None] = lambda _: None
    ) -> dict[str, Any]:
        """Send a campaign immediately.

        ``approve`` sees the campaign that is sent and raises to stop it. No
        other call can change the campaign in between.

        Listmonk v6.1.0 stores ``scheduled`` for a campaign with a future
        ``send_at``, although its reply says ``running``. So a saved date is
        cleared first and the stored status is read back.
        """
        async with self._lock("campaign", campaign_id):
            camp = (await self.get_campaign(campaign_id)).get("data") or {}
            approve(camp)
            await self._check_placeholders(campaign_id)
            had_date = bool(camp.get("send_at"))
            if had_date:
                update = {**self._saved_campaign_fields(camp), "send_at": None}
                await self._request("PUT", f"/api/campaigns/{campaign_id}", json_data=update)
            try:
                result = await self._set_campaign_status(campaign_id, "running")
            except ListmonkAPIError as e:
                if not had_date:
                    raise
                raise ListmonkAPIError(
                    f"{str(e).rstrip('.')}. The saved send date of campaign {campaign_id} "
                    "was already cleared."
                ) from None
            try:
                stored = (await self.get_campaign(campaign_id)).get("data") or {}
            except ListmonkAPIError as e:
                # Only the cause: a repeated call could resume a paused campaign.
                cause = str(e).replace(f" {_AGAIN}", "").replace(f" {_AGAIN_SOON}", "")
                raise ListmonkAPIError(
                    f"Listmonk accepted the start of campaign {campaign_id}, but its status "
                    f"could not be read back ({cause.rstrip('.')}). Check it before repeating the call."
                ) from None
        if stored.get("status") == "scheduled":
            raise ListmonkAPIError(
                f"Campaign {campaign_id} was not sent: Listmonk scheduled it for "
                f"{stored.get('send_at')}. Set its status to draft to stop it."
            )
        return result

    async def schedule_campaign(
        self,
        campaign_id: int,
        send_at: str,
        approve: Callable[[dict[str, Any]], None] = lambda _: None,
    ) -> dict[str, Any]:
        """Schedule a campaign for future delivery, if ``approve`` allows it.

        Listmonk's status endpoint binds only ``status`` and refuses
        ``scheduled`` while the stored campaign has no ``send_at`` ("Campaign
        needs a date to be scheduled."), so a ``send_at`` sent alongside the
        status was silently dropped. The date is saved first with
        ``PUT /api/campaigns/{id}``, the way the admin UI does it, and only
        then is the status changed.

        The saved lists, media and attribs are sent back so that the update
        cannot clear them.
        """
        send_at = _moment("send_at", send_at, "Nothing was scheduled.")
        async with self._lock("campaign", campaign_id):
            camp = (await self.get_campaign(campaign_id)).get("data") or {}
            approve(camp)
            await self._check_placeholders(campaign_id)
            update = {**self._saved_campaign_fields(camp), "send_at": send_at}
            await self._request("PUT", f"/api/campaigns/{campaign_id}", json_data=update)
            try:
                return await self._set_campaign_status(campaign_id, "scheduled")
            except ListmonkAPIError as e:
                raise ListmonkAPIError(
                    f"{str(e).rstrip('.')}. The new send date of campaign {campaign_id} "
                    "was already saved."
                ) from None

    async def get_campaign_preview(self, campaign_id: int) -> dict[str, Any]:
        """Get the campaign preview, an HTML page returned under "text"."""
        return await self._request("GET", f"/api/campaigns/{campaign_id}/preview")

    async def preview_campaign_body(self, campaign_id: int, body: str, content_type: str) -> dict[str, Any]:
        """The same page with another body, which is not saved."""
        data = {"body": body, "content_type": content_type}
        return await self._request("POST", f"/api/campaigns/{campaign_id}/preview", form_data=data)

    async def test_campaign(
        self,
        campaign_id: int,
        subscribers: list[str],
    ) -> dict[str, Any]:
        """Send a test of the campaign to one or more subscriber emails.

        Listmonk's test endpoint validates the full campaign payload
        (name/subject/lists/body/messenger/content_type), so we fetch the
        saved campaign and merge those fields into the test request — same
        pattern as update_campaign.

        Note: recipients must already exist as subscribers in listmonk;
        the test handler looks them up by email and silently sends nothing
        if no record matches.
        """
        await self._check_placeholders(campaign_id)
        current = await self.get_campaign(campaign_id)
        camp = current.get("data", {})

        data: dict[str, Any] = {
            "name": camp.get("name", ""),
            "subject": camp.get("subject", ""),
            "lists": [lst.get("id") for lst in camp.get("lists", []) if lst.get("id")],
            "from_email": camp.get("from_email", ""),
            "body": camp.get("body", ""),
            "altbody": camp.get("altbody") or "",
            "content_type": camp.get("content_type", "richtext"),
            "messenger": camp.get("messenger", "email"),
            "type": camp.get("type", "regular"),
            "tags": camp.get("tags", []) or [],
            "template_id": camp.get("template_id", 0),
            "headers": camp.get("headers", []) or [],
            "media": [m.get("id") for m in camp.get("media") or [] if m.get("id")],
            "subscribers": subscribers,
        }
        return await self._request("POST", f"/api/campaigns/{campaign_id}/test", json_data=data)

    async def change_campaign_status(
        self,
        campaign_id: int,
        status: str,
        approve: Callable[[dict[str, Any]], None] = lambda _: None,
    ) -> dict[str, Any]:
        """Change a campaign's status (draft, scheduled, running, paused, cancelled)."""
        if status == "running":
            return await self.send_campaign(campaign_id, approve)
        if status == "scheduled":
            async with self._lock("campaign", campaign_id):
                approve((await self.get_campaign(campaign_id)).get("data") or {})
                await self._check_placeholders(campaign_id)
                return await self._set_campaign_status(campaign_id, status)
        return await self._set_campaign_status(campaign_id, status)

    async def _set_campaign_status(self, campaign_id: int, status: str) -> dict[str, Any]:
        return await self._request(
            "PUT", f"/api/campaigns/{campaign_id}/status", json_data={"status": status}
        )

    async def archive_campaign(
        self,
        campaign_id: int,
        archive: bool,
        archive_template_id: int | None = None,
        archive_meta: dict[str, Any] | None = None,
        archive_slug: str | None = None,
    ) -> dict[str, Any]:
        """Toggle a campaign's archive flag and optionally update archive metadata."""
        data: dict[str, Any] = {"archive": archive}
        if archive_template_id is not None:
            data["archive_template_id"] = archive_template_id
        if archive_meta is not None:
            data["archive_meta"] = archive_meta
        if archive_slug is not None:
            data["archive_slug"] = archive_slug
        return await self._request("PUT", f"/api/campaigns/{campaign_id}/archive", json_data=data)

    async def delete_campaign(self, campaign_id: int) -> dict[str, Any]:
        """Delete a single campaign."""
        return await self._request("DELETE", f"/api/campaigns/{campaign_id}")

    async def delete_campaigns(self, campaign_ids: list[int]) -> dict[str, Any]:
        """Delete multiple campaigns by ID."""
        params = {"id": [str(cid) for cid in campaign_ids]}
        return await self._request("DELETE", "/api/campaigns", params=params)

    async def get_running_campaign_stats(self) -> dict[str, Any]:
        """Get stats for currently running campaigns."""
        return await self._request("GET", "/api/campaigns/running/stats")

    async def get_campaign_analytics(
        self,
        analytics_type: str,
        campaign_ids: list[int],
        from_date: str,
        to_date: str,
    ) -> dict[str, Any]:
        """Get campaign analytics by type (views, clicks, links, bounces).

        Args:
            analytics_type: One of "views", "clicks", "links", "bounces".
            campaign_ids: Campaigns to fetch analytics for.
            from_date: ISO date lower bound.
            to_date: ISO date upper bound, inclusive.
        """
        if analytics_type not in ("views", "clicks", "links", "bounces"):
            raise RequestValidationError(
                f"invalid analytics_type {analytics_type!r}; use views, clicks, links or bounces"
            )
        _check_date("from_date", from_date)
        _check_date("to_date", to_date)
        if to_date[:10] < from_date[:10]:
            raise RequestValidationError(f"to_date {to_date!r} is before from_date {from_date!r}")
        params = {
            "id": [str(cid) for cid in campaign_ids],
            "from": from_date,
            "to": _inclusive_end(to_date),
        }
        return await self._request("GET", f"/api/campaigns/analytics/{analytics_type}", params=params)

    # Template Operations
    async def get_templates(self) -> dict[str, Any]:
        """Get all email templates."""
        return await self._request("GET", "/api/templates")

    async def get_template(self, template_id: int) -> dict[str, Any]:
        """Get template by ID."""
        return await self._request("GET", f"/api/templates/{template_id}")

    async def create_template(
        self,
        name: str,
        body: str,
        type: str = "campaign",
        subject: str | None = None
    ) -> dict[str, Any]:
        """Create a new email template. Listmonk requires a subject for type ``tx``."""
        data = {
            "name": name,
            "body": body,
            "type": type,
        }
        if subject is not None:
            data["subject"] = subject
        return await self._request("POST", "/api/templates", json_data=data)

    async def update_template(
        self,
        template_id: int,
        name: str | None = None,
        body: str | None = None,
        subject: str | None = None
    ) -> dict[str, Any]:
        """Update an existing template.

        Fetches the current template first and merges changes, as Listmonk
        requires all fields in PUT requests.
        """
        async with self._lock("template", template_id):
            # Fetch current template to get all existing values
            current = await self.get_template(template_id)
            template_data = current.get("data", {})

            # Build update data with current values as defaults
            # IMPORTANT: type must be included, otherwise Listmonk validates as transactional template
            data: dict[str, Any] = {
                "name": name if name is not None else template_data.get("name", ""),
                "type": template_data.get("type", "campaign"),
                "body": body if body is not None else template_data.get("body", ""),
                "subject": subject if subject is not None else template_data.get("subject", ""),
            }

            return await self._request("PUT", f"/api/templates/{template_id}", json_data=data)

    async def delete_template(self, template_id: int) -> dict[str, Any]:
        """Delete a template."""
        return await self._request("DELETE", f"/api/templates/{template_id}")

    async def set_default_template(self, template_id: int) -> dict[str, Any]:
        """Mark a campaign template as the default for new campaigns.

        For any other ID Listmonk reports success and leaves no default at all.
        """
        await self._check_template(template_id, None)
        return await self._request("PUT", f"/api/templates/{template_id}/default")

    async def preview_template_body(
        self,
        body: str,
        template_type: str = "campaign",
    ) -> dict[str, Any]:
        """Render a preview of a template body without saving it."""
        data = {"body": body, "template_type": template_type}
        return await self._request("POST", "/api/templates/preview", form_data=data)

    # Settings & Admin Operations
    async def get_settings(self) -> dict[str, Any]:
        """Get the full server settings document."""
        return await self._request("GET", "/api/settings")

    _SETTING_KEY = re.compile(r"^[a-z0-9_]+(\.[a-z0-9_]+)*$")
    # These could redirect all mail, change who may log in, or run a script in
    # an admin's browser, each of which gets around the send gate. The public
    # pages share the admin pages' origin and login cookie.
    # A wrong value for bounce handling, uploads or the sending speed can keep
    # Listmonk from starting or publish the server's files, and nobody sets these
    # through an assistant.
    _ADMIN_ONLY_SETTING = re.compile(
        r"^(smtp|messengers|security|appearance\.admin|appearance\.public\.custom_js"
        r"|bounce|upload|app\.concurrency|app\.message_rate)(\.|$)"
    )

    async def update_setting(self, key: str, value: Any) -> dict[str, Any]:
        """Update a single settings key.

        Listmonk's per-key settings handler reads the request body as a raw
        JSON value and writes it directly into the settings document — so
        the body must be the value itself (e.g. a JSON string for a string
        setting), NOT wrapped in {"value": ...}. Wrapping causes listmonk
        to store the whole object and breaks the field.
        """
        if not self._SETTING_KEY.match(key):
            raise RequestValidationError(f"invalid settings key {key!r}")
        if self._ADMIN_ONLY_SETTING.match(key):
            raise RequestValidationError(
                f"{key!r} is changed in the Listmonk admin pages, not here. Nothing was changed."
            )
        if _is_masked(value):
            # get_settings masks secrets; storing the mask would destroy the secret.
            raise RequestValidationError(
                f"The value for {key!r} contains a masked secret, which would replace the "
                "saved one. Change this setting in the Listmonk admin UI."
            )
        async with self._settings_lock:
            self._check_setting(key, value, (await self.get_settings()).get("data") or {})
            return await self._request("PUT", f"/api/settings/{key}", json_data=value)

    @staticmethod
    def _check_setting(key: str, value: Any, saved: dict[str, Any]) -> None:
        """Refuse a value that Listmonk stores but then cannot start with or read."""
        if key not in saved:
            raise RequestValidationError(f"There is no setting {key!r}. Nothing was changed.")
        needs = _setting_needs(value, saved[key])
        if needs is None and key == "app.lang" and not value:
            needs = "a language code such as 'en'"
        if needs is not None:
            raise RequestValidationError(f"{key!r} needs {needs}. Nothing was changed.")

    async def reload_app(self) -> dict[str, Any]:
        """Trigger a hot-reload of the Listmonk app."""
        return await self._request("POST", "/api/admin/reload")

    async def get_about_info(self) -> dict[str, Any]:
        """Get version / build / runtime info."""
        return await self._request("GET", "/api/about")

    async def get_dashboard_counts(self) -> dict[str, Any]:
        """Get dashboard counts (subscribers, lists, campaigns, etc)."""
        return await self._request("GET", "/api/dashboard/counts")

    async def get_dashboard_charts(self) -> dict[str, Any]:
        """Get dashboard chart data (campaign views, link clicks over time)."""
        return await self._request("GET", "/api/dashboard/charts")

    # Maintenance Operations
    async def gc_subscribers(self, gc_type: str) -> dict[str, Any]:
        """Garbage collect subscribers.

        Args:
            gc_type: One of "blocklisted", "orphan".
        """
        if gc_type not in ("blocklisted", "orphan"):
            raise RequestValidationError(
                f"invalid gc_type {gc_type!r}; use blocklisted or orphan. Nothing was deleted."
            )
        return await self._request("DELETE", f"/api/maintenance/subscribers/{gc_type}")

    async def gc_campaign_analytics(self, analytics_type: str, before: str) -> dict[str, Any]:
        """Delete campaign analytics ("views", "clicks", "all") older than the given ISO timestamp."""
        if analytics_type not in ("views", "clicks", "all"):
            raise RequestValidationError(
                f"invalid analytics_type {analytics_type!r}; use views, clicks or all. "
                "Nothing was deleted."
            )
        before = _moment("before", before, "Nothing was deleted.")
        return await self._request(
            "DELETE",
            f"/api/maintenance/analytics/{analytics_type}",
            params={"before_date": before},
        )

    async def gc_unconfirmed_subscriptions(self, before: str) -> dict[str, Any]:
        """Delete unconfirmed double-opt-in subscriptions older than the given ISO timestamp."""
        before = _moment("before", before, "Nothing was deleted.")
        return await self._request(
            "DELETE",
            "/api/maintenance/subscriptions/unconfirmed",
            params={"before_date": before},
        )

    # Media Operations
    async def get_media(self) -> list[dict[str, Any]]:
        """Get all media files, page by page."""
        media: list[dict[str, Any]] = []
        for page in itertools.count(1):
            params = {"page": page, "per_page": 100}
            data = (await self._request("GET", "/api/media", params=params))["data"]
            media += data["results"] or []
            if not data["results"] or len(media) >= data["total"]:
                break
        return media

    async def upload_media(
        self,
        file_path: str | None = None,
        title: str | None = None,
        *,
        content_base64: str | None = None,
        filename: str | None = None,
    ) -> dict[str, Any]:
        """Upload a media file.

        Exactly one source: ``file_path``, read on the server's own filesystem,
        or ``content_base64`` with ``filename``, for a caller on another host.
        Every refusal is a MediaValidationError raised before any request.

        Args:
            file_path: Path to the file on the MCP server's host
            title: Sent as a form field. Listmonk v6.1.0 ignores it and keeps
                the (possibly suffixed) file name.
            content_base64: The file's bytes, base64-encoded
            filename: File name for content_base64, extension included

        Returns:
            Dict containing the uploaded media data including URL
        """
        if (file_path is None) == (content_base64 is None):
            raise MediaValidationError(
                "Give exactly one of file_path or content_base64 (with filename)"
            )
        max_bytes = self.config.max_upload_bytes
        if file_path is not None:
            name, file_content, content_type = read_media_file(file_path, max_bytes)
        else:
            assert content_base64 is not None
            name, file_content, content_type = decode_media_content(
                content_base64, filename, max_bytes
            )

        url = self._build_url("/api/media")

        # Use filename as title if not provided
        if title is None:
            title = name

        # Prepare multipart form data
        files = {
            'file': (name, file_content, content_type)
        }
        data = {}
        if title:
            data['title'] = title

        try:
            response = await self._get_client().post(url, files=files, data=data)
            return await self._handle_response(response)
        except httpx.RequestError as e:
            raise ListmonkAPIError(f"Media upload failed: {_no_answer(e, changes=True)}") from e

    async def delete_media(self, media_id: int) -> dict[str, Any]:
        """Delete a media file.

        Args:
            media_id: ID of the media file to delete
        """
        try:
            return await self._request("DELETE", f"/api/media/{media_id}")
        except ListmonkAPIError as e:
            # Listmonk answers an unknown id with a server error.
            if "HTTP 500" not in str(e) or any(
                m["id"] == media_id for m in await self.get_media()
            ):
                raise
            raise ListmonkAPIError(f"There is no media file {media_id}; see get_media_list.") from None


async def create_client(config: Config) -> ListmonkClient:
    """Create and connect a Listmonk client."""
    client = ListmonkClient(config)
    await client.connect()
    return client
