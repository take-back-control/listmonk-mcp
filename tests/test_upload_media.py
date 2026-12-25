"""upload_media_file: what is sent, and what is refused before anything is sent."""

from __future__ import annotations

import base64
import re
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
from mcp.server.fastmcp.exceptions import ToolError
from pytest_httpx import HTTPXMock

from listmonk_mcp import server
from listmonk_mcp.client import ListmonkClient
from listmonk_mcp.config import Config

# An 8x8 red JPEG generated with ffmpeg for this test: no third-party image.
TINY_JPEG = base64.b64decode(
    "/9j/4AAQSkZJRgABAgAAAQABAAD//gAQTGF2YzYxLjE5LjEwMQD/2wBDAAgEBAQEBAUFBQUF"
    "BQYGBgYGBgYGBgYGBgYHBwcICAgHBwcGBgcHCAgICAkJCQgICAgJCQoKCgwMCwsODg4RERT/"
    "xABMAAEBAAAAAAAAAAAAAAAAAAAABgEBAQAAAAAAAAAAAAAAAAAABgcQAQAAAAAAAAAAAAAA"
    "AAAAAAARAQAAAAAAAAAAAAAAAAAAAAD/wAARCAAIAAgDASIAAhEAAxEA/9oADAMBAAIRAxEA"
    "PwCLAFF/f//Z"
)

# The shape of the title the agent sent: long, with an apostrophe.
TITLE = "Fixture sleeve, landscape crop from someone's article"


class MediaStub:
    """POST /api/media answering the way Listmonk does, recording the body."""

    def __init__(self) -> None:
        self.bodies: list[tuple[str, bytes]] = []
        recorder = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: Any) -> None:
                pass

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length)
                recorder.bodies.append((self.headers["Content-Type"], body))
                # Echo the multipart filename back, as Listmonk does.
                match = re.search(rb'name="file"; filename="([^"]+)"', body)
                name = match.group(1) if match else b"unknown"
                encoded = (
                    b'{"data":{"id":10,"filename":"' + name + b'",'
                    b'"url":"http://stub.test/uploads/' + name + b'"}}'
                )
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=lambda: self._server.serve_forever(poll_interval=0.02),
            daemon=True,
        )

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def __enter__(self) -> MediaStub:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


def _text(result: Any) -> str:
    content, _metadata = result
    return "\n".join(block.text for block in content if hasattr(block, "text"))


def _closed_port_url() -> str:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    return f"http://127.0.0.1:{port}"


def _use_client(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    client = ListmonkClient(Config(url=url, username="stub", password="token"))
    client._client = httpx.AsyncClient()
    monkeypatch.setattr(server, "get_client", lambda: client)


@pytest.fixture
def jpeg(tmp_path: Path) -> Path:
    path = tmp_path / "tiny.jpg"
    path.write_bytes(TINY_JPEG)
    return path


class TestFailuresNameTheirReason:
    async def test_missing_file_names_the_path(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        missing = tmp_path / "not-on-this-host.jpg"
        _use_client(monkeypatch, _closed_port_url())

        text = await _upload({"file_path": str(missing), "title": TITLE})

        assert f"File not found: {missing}" in text

    async def test_transport_failure_is_reported_as_such(
        self, monkeypatch: pytest.MonkeyPatch, jpeg: Path
    ) -> None:
        _use_client(monkeypatch, _closed_port_url())

        text = await _upload({"file_path": str(jpeg), "title": TITLE})

        assert "Media upload failed" in text
        assert "check before repeating" not in text

    async def test_timeout_says_to_check_before_repeating(
        self, monkeypatch: pytest.MonkeyPatch, jpeg: Path, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_exception(httpx.ReadTimeout(""))
        _use_client(monkeypatch, "http://listmonk.test")

        text = await _upload({"file_path": str(jpeg)})

        assert "check before repeating" in text


class TestSmallJpegUpload:
    async def test_multipart_carries_file_type_and_title(
        self, monkeypatch: pytest.MonkeyPatch, jpeg: Path
    ) -> None:
        with MediaStub() as stub:
            _use_client(monkeypatch, stub.url)
            result = await server.mcp.call_tool(
                "upload_media_file", {"file_path": str(jpeg), "title": TITLE}
            )

        assert "Successfully uploaded 'tiny.jpg' (ID: 10)" in _text(result)
        assert "URL: http://stub.test/uploads/tiny.jpg" in _text(result)

        [(content_type, body)] = stub.bodies
        assert content_type.startswith("multipart/form-data; boundary=")
        assert b'name="file"; filename="tiny.jpg"' in body
        assert b"Content-Type: image/jpeg" in body
        assert TINY_JPEG in body
        assert b'name="title"' in body
        assert TITLE.encode() in body


SVG = (Path(__file__).parent / "fixtures" / "tiny-original.svg").read_bytes()
PNG_MAGIC = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8


def _use_limited_client(
    monkeypatch: pytest.MonkeyPatch, url: str, max_upload_bytes: int | None
) -> None:
    config = Config(
        url=url, username="stub", password="token", max_upload_bytes=max_upload_bytes
    )
    client = ListmonkClient(config)
    client._client = httpx.AsyncClient()
    monkeypatch.setattr(server, "get_client", lambda: client)


async def _upload(arguments: dict[str, Any]) -> str:
    try:
        return _text(await server.mcp.call_tool("upload_media_file", arguments))
    except ToolError as refused:
        return f"refused: {refused}"


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


@pytest.fixture
def svg(tmp_path: Path) -> Path:
    path = tmp_path / "tiny-original.svg"
    path.write_bytes(SVG)
    return path


class TestSvgUpload:
    """An original SVG uploads and the result carries its URL."""

    async def test_by_file_path(self, monkeypatch: pytest.MonkeyPatch, svg: Path) -> None:
        with MediaStub() as stub:
            _use_client(monkeypatch, stub.url)
            text = await _upload({"file_path": str(svg)})

        assert "Successfully uploaded 'tiny-original.svg' (ID: 10)" in text
        assert "URL: http://stub.test/uploads/tiny-original.svg" in text
        [(_, body)] = stub.bodies
        assert b"Content-Type: image/svg+xml" in body
        assert SVG in body

    async def test_by_content_from_a_remote_caller(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Nothing on the server's disk: the bytes travel in the request.
        with MediaStub() as stub:
            _use_client(monkeypatch, stub.url)
            text = await _upload(
                {"content_base64": _b64(SVG), "filename": "tiny-original.svg"}
            )

        assert "URL: http://stub.test/uploads/tiny-original.svg" in text
        [(_, body)] = stub.bodies
        assert b'name="file"; filename="tiny-original.svg"' in body
        assert b"Content-Type: image/svg+xml" in body
        assert SVG in body

    async def test_unseen_path_explains_where_the_file_must_be(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with MediaStub() as stub:
            _use_client(monkeypatch, stub.url)
            text = await _upload({"file_path": "/opt/data/profiles/x/not-here.svg"})

        _rejected(text, "File not found")
        assert "content_base64" in text
        assert stub.bodies == []


def _rejected(text: str, needle: str) -> None:
    assert text.startswith("refused: "), text
    assert needle in text, text


class TestControlledValidation:
    """Each failure is an error and nothing reaches Listmonk."""

    @pytest.mark.parametrize(
        ("filename", "data", "needle"),
        [
            ("fake.svg", PNG_MAGIC, "not a valid SVG"),
            ("fake.svg", b"\xff\xfe\x00not utf-8", "not a valid SVG"),
            ("fake.png", SVG, "not a valid PNG"),
            ("fake.jpg", b"hello", "not a valid JPEG"),
            ("fake.gif", b"GIF00a", "not a valid GIF"),
            ("fake.webp", b"RIFF\x00\x00\x00\x00WAVE", "not a valid WEBP"),
        ],
    )
    async def test_invalid_content_for_its_type(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        filename: str,
        data: bytes,
        needle: str,
    ) -> None:
        path = tmp_path / filename
        path.write_bytes(data)
        with MediaStub() as stub:
            _use_client(monkeypatch, stub.url)
            by_path = await _upload({"file_path": str(path)})
            by_content = await _upload({"content_base64": _b64(data), "filename": filename})

        _rejected(by_path, needle)
        _rejected(by_content, needle)
        assert stub.bodies == []

    @pytest.mark.parametrize("svg_text", [
        "<svg><script>alert(1)</script></svg>",
        '<svg xmlns:s="http://www.w3.org/2000/svg"><s:script href="//x.test/a.js"/></svg>',
        '<svg\nonload = "alert(1)"/>',
        '<svg><a href="java&#10;script:alert(1)"><text>x</text></a></svg>',
        "<svg><foreignObject/></svg>",
        '<svg xmlns:h="http://www.w3.org/1999/xhtm&#108;"><h:iframe srcdoc="x"/></svg>',
        '<!DOCTYPE svg [<!ENTITY x "&#60;script/>">]><svg>&x;</svg>',
        '<?xml-stylesheet type="text/xsl" href="x.xsl"?><svg/>',
        '<?xml version="1.0" encoding="iso-2022-jp"?><svg/>',
    ], ids=["script", "prefixed-script", "handler", "javascript-url", "foreign-object",
            "html", "entity", "stylesheet", "encoding"])
    async def test_an_svg_that_can_run_a_script_is_refused(
        self, monkeypatch: pytest.MonkeyPatch, svg_text: str
    ) -> None:
        with MediaStub() as stub:
            _use_client(monkeypatch, stub.url)
            text = await _upload({"content_base64": _b64(svg_text.encode()), "filename": "x.svg"})
        _rejected(text, "contains a script")
        assert stub.bodies == []

    async def test_an_ordinary_editor_svg_still_uploads(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        svg_text = (
            '<?xml version="1.0" encoding="UTF-8" standalone="no"?>\n'
            '<!DOCTYPE svg PUBLIC "-//W3C//DTD SVG 1.1//EN" "http://www.w3.org/Graphics/SVG/1.1/DTD/svg11.dtd">\n'
            '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink">'
            "<style>.a{fill:#fff}</style><desc>icon on a description</desc>"
            '<use xlink:href="#a" class="a"/></svg>'
        )
        with MediaStub() as stub:
            _use_client(monkeypatch, stub.url)
            text = await _upload({"content_base64": _b64(svg_text.encode()), "filename": "x.svg"})
        assert "Successfully uploaded" in text

    @pytest.mark.parametrize("filename", ["notes.txt", "image.bmp", "noextension", "x.svgz"])
    async def test_unsupported_type(
        self, monkeypatch: pytest.MonkeyPatch, filename: str
    ) -> None:
        with MediaStub() as stub:
            _use_client(monkeypatch, stub.url)
            text = await _upload({"content_base64": _b64(SVG), "filename": filename})

        _rejected(text, "Unsupported file type")
        assert stub.bodies == []

    async def test_unreadable_file(
        self, monkeypatch: pytest.MonkeyPatch, svg: Path
    ) -> None:
        import os

        if os.geteuid() == 0:
            pytest.skip("root reads files regardless of mode")
        svg.chmod(0)
        try:
            with MediaStub() as stub:
                _use_client(monkeypatch, stub.url)
                text = await _upload({"file_path": str(svg)})
        finally:
            svg.chmod(0o600)

        _rejected(text, "not readable")
        assert stub.bodies == []

    async def test_directory_is_not_a_file(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        folder = tmp_path / "folder.svg"
        folder.mkdir()
        with MediaStub() as stub:
            _use_client(monkeypatch, stub.url)
            text = await _upload({"file_path": str(folder)})

        _rejected(text, "not a regular file")
        assert stub.bodies == []

    async def test_empty_file(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        empty = tmp_path / "empty.svg"
        empty.write_bytes(b"")
        with MediaStub() as stub:
            _use_client(monkeypatch, stub.url)
            by_path = await _upload({"file_path": str(empty)})
            by_content = await _upload({"content_base64": "", "filename": "empty.svg"})

        _rejected(by_path, "empty")
        _rejected(by_content, "empty")
        assert stub.bodies == []

    @pytest.mark.parametrize(
        ("arguments", "needle"),
        [
            ({}, "exactly one of file_path or content_base64"),
            ({"file_path": "/x.svg", "content_base64": "PHN2Zz4=", "filename": "x.svg"},
             "exactly one of file_path or content_base64"),
            ({"content_base64": "PHN2Zz4="}, "filename is required"),
            ({"content_base64": "PHN2Zz4=", "filename": "../x.svg"}, "plain file name"),
            ({"content_base64": "PHN2Zz4=", "filename": "dir/x.svg"}, "plain file name"),
            ({"content_base64": "not base64!", "filename": "x.svg"}, "not valid base64"),
        ],
    )
    async def test_malformed_arguments(
        self, monkeypatch: pytest.MonkeyPatch, arguments: dict[str, Any], needle: str
    ) -> None:
        with MediaStub() as stub:
            _use_client(monkeypatch, stub.url)
            text = await _upload(arguments)

        _rejected(text, needle)
        assert stub.bodies == []


class TestSizeLimit:
    """The size limit, its exact boundary, and a None limit."""

    async def test_exactly_the_limit_is_accepted(
        self, monkeypatch: pytest.MonkeyPatch, svg: Path
    ) -> None:
        with MediaStub() as stub:
            _use_limited_client(monkeypatch, stub.url, max_upload_bytes=len(SVG))
            by_path = await _upload({"file_path": str(svg)})
            by_content = await _upload(
                {"content_base64": _b64(SVG), "filename": "tiny-original.svg"}
            )

        assert "Successfully uploaded" in by_path
        assert "Successfully uploaded" in by_content
        assert len(stub.bodies) == 2

    async def test_one_byte_over_is_rejected_before_any_request(
        self, monkeypatch: pytest.MonkeyPatch, svg: Path
    ) -> None:
        with MediaStub() as stub:
            _use_limited_client(monkeypatch, stub.url, max_upload_bytes=len(SVG) - 1)
            by_path = await _upload({"file_path": str(svg)})
            by_content = await _upload(
                {"content_base64": _b64(SVG), "filename": "tiny-original.svg"}
            )

        _rejected(by_path, f"{len(SVG)} bytes")
        _rejected(by_path, f"limit is {len(SVG) - 1} bytes")
        _rejected(by_content, "limit is")
        assert stub.bodies == []

    async def test_none_limit_means_no_limit(
        self, monkeypatch: pytest.MonkeyPatch, svg: Path
    ) -> None:
        with MediaStub() as stub:
            _use_limited_client(monkeypatch, stub.url, max_upload_bytes=None)
            text = await _upload({"file_path": str(svg)})

        assert "Successfully uploaded" in text
        assert len(stub.bodies) == 1

    def test_default_limit_matches_listmonk_default(self) -> None:
        # Listmonk's upload.max_file_size default is 5000 (KB).
        config = Config(url="http://x.test", username="u", password="p")
        assert config.max_upload_bytes == 5000 * 1024

    @pytest.mark.parametrize("bad", [0, -1])
    def test_non_positive_limit_is_a_config_error(self, bad: int) -> None:
        from pydantic import ValidationError as PydanticValidationError

        with pytest.raises(PydanticValidationError):
            Config(url="http://x.test", username="u", password="p", max_upload_bytes=bad)


class _ListingClient:
    def __init__(self, media: list[dict[str, Any]]) -> None:
        self.media = media

    async def get_media(self) -> list[dict[str, Any]]:
        return self.media


class TestListingSizes:
    """Listmonk v6.1.0 returns meta {} for SVG; size may be absent or None."""

    @pytest.mark.parametrize(
        "meta", [{}, {"size": None}, {"size": "12"}, None, {"size": True}]
    )
    async def test_missing_or_odd_size_does_not_crash(
        self, monkeypatch: pytest.MonkeyPatch, meta: Any
    ) -> None:
        media = [{"id": 1, "filename": "a.svg", "url": "http://x/a.svg",
                  "created_at": "2026-10-09T13:33:40Z", "meta": meta}]
        monkeypatch.setattr(server, "get_client", lambda: _ListingClient(media))

        text = _text(await server.mcp.call_tool("get_media_list", {}))

        assert "Size: unknown" in text
        assert "URL: http://x/a.svg" in text

    async def test_numeric_size_is_shown(self, monkeypatch: pytest.MonkeyPatch) -> None:
        media = [{"id": 1, "filename": "a.png", "url": "http://x/a.png",
                  "created_at": "2026-10-09T13:33:40Z", "meta": {"size": 2048}}]
        monkeypatch.setattr(server, "get_client", lambda: _ListingClient(media))

        assert "Size: 2.0 KB" in _text(await server.mcp.call_tool("get_media_list", {}))


class TestUploadEdgeCases:
    async def test_nul_in_path_is_controlled(self, monkeypatch: pytest.MonkeyPatch) -> None:
        with MediaStub() as stub:
            _use_client(monkeypatch, stub.url)
            text = await _upload({"file_path": "/tmp/a\x00b.svg"})

        _rejected(text, "not accessible")
        assert stub.bodies == []

    async def test_fifo_is_refused_without_blocking(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        import asyncio
        import os

        fifo = tmp_path / "pipe.svg"
        os.mkfifo(fifo)
        with MediaStub() as stub:
            _use_client(monkeypatch, stub.url)
            text = await asyncio.wait_for(_upload({"file_path": str(fifo)}), timeout=5)

        _rejected(text, "not a regular file")
        assert stub.bodies == []

    async def test_padding_limit_plus_one_is_refused_before_decoding(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 5 bytes and 4 bytes both encode to 8 characters; only padding tells
        # them apart. Mutation: check (max + 2) // 3 * 4 against the encoded
        # length instead of the exact decoded length, and b64decode runs.
        from listmonk_mcp import client as client_module

        def must_not_decode(*args: Any, **kwargs: Any) -> bytes:
            raise AssertionError("decoded an oversized upload")

        monkeypatch.setattr(client_module.base64, "b64decode", must_not_decode)
        with MediaStub() as stub:
            _use_limited_client(monkeypatch, stub.url, max_upload_bytes=4)
            text = await _upload({"content_base64": _b64(b"<svg>"), "filename": "x.svg"})

        _rejected(text, "5 bytes; the upload limit is 4 bytes")
        assert stub.bodies == []

    async def test_line_wrapped_base64_at_exactly_the_limit_uploads(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        wrapped = base64.encodebytes(SVG).decode()  # 76-column lines, newlines
        assert "\n" in wrapped.strip()
        with MediaStub() as stub:
            _use_limited_client(monkeypatch, stub.url, max_upload_bytes=len(SVG))
            text = await _upload({"content_base64": wrapped, "filename": "tiny-original.svg"})

        assert "Successfully uploaded" in text
        [(_, body)] = stub.bodies
        assert SVG in body

    async def test_whitespace_padded_oversize_is_refused_before_normalising(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bloated = _b64(SVG) + " " * 100_000
        with MediaStub() as stub:
            _use_limited_client(monkeypatch, stub.url, max_upload_bytes=len(SVG))
            text = await _upload({"content_base64": bloated, "filename": "tiny-original.svg"})

        _rejected(text, "over the upload limit")
        assert stub.bodies == []

    async def test_growth_after_fstat_is_still_bounded(
        self, monkeypatch: pytest.MonkeyPatch, svg: Path
    ) -> None:
        # Simulate a file that is larger at read time than fstat said.
        import os as os_module

        from listmonk_mcp import client as client_module

        real_fstat = os_module.fstat

        class Shrunk:
            def __init__(self, info: os_module.stat_result) -> None:
                self._info = info
                self.st_size = 1

            def __getattr__(self, name: str) -> Any:
                return getattr(self._info, name)

        monkeypatch.setattr(client_module.os, "fstat", lambda fd: Shrunk(real_fstat(fd)))
        with MediaStub() as stub:
            _use_limited_client(monkeypatch, stub.url, max_upload_bytes=len(SVG) - 1)
            text = await _upload({"file_path": str(svg)})

        _rejected(text, f"is {len(SVG)} bytes")
        assert stub.bodies == []
