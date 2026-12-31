"""A campaign as one reader gets it. Listmonk previews only for a made-up one."""

import base64
import html
import json
import re
from typing import Any, Final

_ACTION: Final = re.compile(r"\{\{.*?\}\}", re.DOTALL)
_FIELD: Final = re.compile(r"\$?\.Subscriber\.(Attribs|Name|FirstName|LastName|Email)\b")
_SUBJECT: Final = re.compile(r"<p>=subject=(.*?)=end=</p>", re.DOTALL)


def _encoded(text: str) -> str:
    # Quotes and backslashes in a value would end the string or be changed by Markdown.
    return f'(b64dec "{base64.b64encode(text.encode()).decode()}")'


def for_reader(text: str, reader: dict[str, Any]) -> str:
    """``text`` with the values of ``reader`` where it names a field of its reader."""
    name = str(reader.get("name") or "")
    # Listmonk's own rule: the first and the last part with more than two bytes.
    parts = [part for part in name.split(" ") if len(part.encode()) > 2] or [name]
    values = {
        "Attribs": f"(fromJson {_encoded(json.dumps(reader.get('attribs') or {}))})",
        "Name": _encoded(name),
        "FirstName": _encoded(parts[0]),
        "LastName": _encoded(parts[-1]),
        "Email": _encoded(str(reader.get("email") or "")),
    }
    return _ACTION.sub(lambda action: _FIELD.sub(lambda field: values[field[1]], action[0]), text)


def with_subject(body: str, subject: str) -> str:
    """Listmonk fills in only the body, so the subject goes along at its end."""
    return f"{body}\n\n<p>=subject={subject}=end=</p>\n"


def split_subject(page: str) -> tuple[str, str | None]:
    """The page without the subject, and the subject."""
    found = _SUBJECT.search(page)
    if not found:
        return page, None
    return page[: found.start()].rstrip() + page[found.end() :], html.unescape(found[1])
