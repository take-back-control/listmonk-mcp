"""A campaign as one reader gets it. Listmonk previews only for a made-up one."""

import base64
import html
import json
import re
from typing import Any, Final

_ACTION: Final = re.compile(r"\{\{(-?\s)?(.*?)(\s-?)?\}\}", re.DOTALL)
_READER: Final = re.compile(r"(?:\$\w*)?\.Subscriber\b")
_NOT_PRINTED: Final = re.compile(
    r"(?:if|else|end|with|range|define|block|template|break|continue)\b|/\*|\$\w*\s*:?=(?!=)"
)
_UNKNOWN: Final = re.compile(r"\{\{[^}]*\.(CreatedAt|UpdatedAt|Lists)\b")
_SUBJECT: Final = re.compile(r"<p>=subject=(.*?)=end=</p>", re.DOTALL)


def _encoded(text: str) -> str:
    # Quotes and backslashes in a value would end the string or be changed by Markdown.
    return f'(b64dec "{base64.b64encode(text.encode()).decode()}")'


def has_code(text: str) -> bool:
    """Listmonk's own rule. Other text is sent as it is."""
    return "}}" in text.partition("{{")[2]


def with_reader(body: str, reader: dict[str, Any], *, markdown: bool) -> str:
    """``body`` after a line that names the values of ``reader``."""
    name = str(reader.get("name") or "")
    # Listmonk's own rule: the first and the last part with more than two bytes.
    parts = [part for part in name.split(" ") if len(part.encode()) > 2] or [name]
    values = {
        "Name": name, "FirstName": parts[0], "LastName": parts[-1],
        "Email": reader.get("email") or "", "Status": reader.get("status") or "", "UUID": reader.get("uuid") or "",
    }
    fields = " ".join(f'"{field}" {_encoded(str(value))}' for field, value in values.items())
    attributes = f"(fromJson {_encoded(json.dumps(reader.get('attribs') or {}))})"
    line = f'{{{{ $mcpReader := dict "ID" {int(reader.get("id") or 0)} {fields} "Attribs" {attributes} }}}}'
    # Markdown leaves the quotes alone only inside HTML.
    return f"<div>{line}</div>\n\n{for_reader(body)}" if markdown else line + for_reader(body)


def for_reader(text: str) -> str:
    return _ACTION.sub(lambda action: _READER.sub("$mcpReader", action[0]), text)


def unknown_fields(text: str) -> list[str]:
    """What a campaign says about its reader and a preview cannot fill in."""
    return sorted(set(_UNKNOWN.findall(text)))


def _shown(action: re.Match[str]) -> str:
    left, code, right = action[1] or " ", action[2], action[3] or " "
    if _NOT_PRINTED.match(code) or not code:
        return action[0]
    return f'{{{{{left}ternary "<no value>" ({code}) (kindIs "invalid" ({code})){right}}}}}'


def with_subject(body: str, subject: str) -> str:
    """Listmonk fills in only the body, so the subject goes along at its end. In a body
    a missing value shows as nothing, in a subject as ``<no value>``."""
    return f"{body}\n\n<p>=subject={_ACTION.sub(_shown, subject)}=end=</p>\n"


def split_subject(page: str) -> tuple[str, str | None]:
    """The page without the subject, and the subject."""
    found = _SUBJECT.search(page)
    if not found:
        return page, None
    return page[: found.start()].rstrip() + page[found.end() :], html.unescape(found[1])
