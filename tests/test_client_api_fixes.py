"""Request bodies the client sends, observed on the wire against a stub.

A wrong body still succeeds against a permissive server, so the stub records
requests and the assertions read the recorded body, not the client's return.

Each test names the mutation that turns it red, next to the assertion it turns.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import httpx
import pytest

from listmonk_mcp.client import ListmonkAPIError, ListmonkClient
from listmonk_mcp.config import Config

SETTINGS: dict[str, Any] = {
    "appearance.public.custom_css": "",
    "app.batch_size": 1000,
    "app.check_updates": True,
    "app.notify_emails": [],
    "maintenance.db": {"vacuum": False, "vacuum_cron_interval": "0 2 * * *"},
}

CAMPAIGN: dict[str, Any] = {
    "id": 7,
    "name": "August newsletter",
    "subject": "What we shipped",
    "lists": [{"id": 3, "name": "subscribers"}, {"id": 5, "name": "beta"}],
    "from_email": "news@example.test",
    "body": "<p>hello</p>",
    "altbody": None,
    "content_type": "richtext",
    "messenger": "email",
    "type": "regular",
    "tags": ["monthly"],
    "template_id": 2,
    "headers": [],
    "media": [{"id": 11, "filename": "chart.png"}],
    "attribs": {"issue": 48},
}


class RecordedRequest:
    def __init__(self, method: str, path: str, body: bytes) -> None:
        self.method = method
        self.path = path
        self.raw_body = body

    @property
    def json(self) -> Any:
        return json.loads(self.raw_body) if self.raw_body else None

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<{self.method} {self.path} {self.raw_body!r}>"


class StubListmonk:
    """A few endpoints returning canned JSON, recording what it was sent.

    Deliberately permissive: it accepts any body and answers 200. A stub that
    validated the payload the way listmonk does would make these tests pass for
    the wrong reason — they would be asserting that the stub rejects the old
    shape, which is a fact about the stub.
    """

    def __init__(self) -> None:
        self.requests: list[RecordedRequest] = []
        recorder = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: Any) -> None:
                pass

            def _record_and_reply(self, payload: Any) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                recorder.requests.append(
                    RecordedRequest(self.command, self.path, body)
                )
                encoded = json.dumps({"data": payload}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def do_GET(self) -> None:
                if self.path == "/api/health":
                    self._record_and_reply(True)
                elif self.path.startswith("/api/campaigns/"):
                    self._record_and_reply(CAMPAIGN)
                elif self.path == "/api/settings":
                    self._record_and_reply(SETTINGS)
                else:
                    self._record_and_reply({})

            def do_POST(self) -> None:
                self._record_and_reply(True)

            def do_PUT(self) -> None:
                self._record_and_reply(True)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        # Keep-alive handler threads block reading the next request, and a
        # non-daemon handler makes server_close() join them. Both defaults cost
        # about half a second per test; neither is load-bearing here.
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=lambda: self._server.serve_forever(poll_interval=0.02),
            daemon=True,
        )

    def __enter__(self) -> StubListmonk:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def last(self, method: str, path: str) -> RecordedRequest:
        """The most recent request to exactly ``path``.

        Exact, not substring: `"/api/settings" in "/api/settings/foo"` is true,
        so a substring match would let a correct body sent to the wrong
        endpoint pass the per-key/bulk distinction these tests draw.
        """
        for recorded in reversed(self.requests):
            if recorded.method == method and recorded.path == path:
                return recorded
        raise AssertionError(
            f"no {method} to {path!r}; saw {self.requests!r}"
        )


@pytest.fixture
def stub() -> Iterator[StubListmonk]:
    with StubListmonk() as running:
        yield running


@pytest.fixture
def client(stub: StubListmonk) -> Iterator[ListmonkClient]:
    """A real ListmonkClient pointed at the stub, via LISTMONK_MCP_URL's field."""
    config = Config(url=stub.url, username="stub", password="token")
    yield ListmonkClient(config)


class TestRetries:
    @pytest.mark.parametrize(
        ("method", "error", "attempts", "reason"),
        [
            ("POST", httpx.ReadTimeout, 1, "in time.*check before repeating"),
            # Waiting the full time again would outlast the caller.
            ("GET", httpx.ReadTimeout, 1, "in time. Try again"),
            ("POST", httpx.PoolTimeout, 1, "in time. Try again"),
            ("GET", httpx.ReadError, 2, "broke off. Try again"),
            ("POST", httpx.ConnectError, 2, "cannot be reached"),
        ],
    )
    async def test_a_write_that_was_sent_is_not_repeated(
        self, method: str, error: type[httpx.RequestError], attempts: int, reason: str
    ) -> None:
        sent: list[httpx.Request] = []

        def fail(request: httpx.Request) -> httpx.Response:
            sent.append(request)
            raise error("", request=request)

        client = ListmonkClient(
            Config(url="http://x.test", username="u", password="p", max_retries=1)
        )
        client._client = httpx.AsyncClient(transport=httpx.MockTransport(fail))
        with pytest.raises(ListmonkAPIError, match=reason):
            await client._request(method, "/api/campaigns")

        assert len(sent) == attempts

    @pytest.mark.parametrize(
        ("status", "body", "reason"),
        [
            (200, "<html>Back soon</html>", "web page instead of data"),
            (413, "<html>nginx</html>", "too large"),
            (429, "", "in a minute"),
            (503, "<html>nginx</html>", "not available right now"),
            (401, '{"message": "invalid session"}', "LISTMONK_MCP_PASSWORD"),
            (403, '{"message": "permission denied: campaigns:send"}', "campaigns:send. The role of"),
            (500, '{"message": "pq: a secret"}', "internal error \\(HTTP 500\\)"),
            (504, "", "check before repeating"),
        ],
    )
    async def test_a_failure_says_why(self, status: int, body: str, reason: str) -> None:
        client = ListmonkClient(Config(url="http://x.test", username="u", password="p"))
        client._client = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(status, text=body))
        )
        with pytest.raises(ListmonkAPIError, match=reason) as caught:
            await client._request("POST", "/api/campaigns")
        assert "nginx" not in str(caught.value)


async def test_listings_are_not_cut_off_at_the_first_page() -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        ids = list(range(250))
        if params["per_page"] != "all":
            start = (int(params["page"]) - 1) * int(params["per_page"])
            ids = ids[start : start + int(params["per_page"])]
        rows = [{"id": i} for i in ids]
        return httpx.Response(200, json={"data": {"results": rows, "total": 250}})

    client = ListmonkClient(Config(url="http://x.test", username="u", password="p"))
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(answer))

    assert len((await client.get_lists())["data"]["results"]) == 250
    assert [m["id"] for m in await client.get_media()] == list(range(250))


class TestTestCampaignSendsFullPayload:
    """Listmonk validates the test request as a full campReq.

    Sending only ``{"subscribers": [...]}`` fails with "Invalid length for name"
    because the empty name fails ``strHasLen``.
    """

    async def test_body_carries_the_saved_campaign_fields(
        self, client: ListmonkClient, stub: StubListmonk
    ) -> None:
        async with client:
            await client.test_campaign(7, ["someone@example.test"])

        body = stub.last("POST", "/api/campaigns/7/test").json

        # Mutation: restore `data = {"subscribers": subscribers}` in
        # ListmonkClient.test_campaign. Every assertion below fails on the
        # missing keys; the four listed first are the ones listmonk's
        # strHasLen validation rejects.
        assert body["name"] == "August newsletter"
        assert body["subject"] == "What we shipped"
        assert body["body"] == "<p>hello</p>"
        assert body["messenger"] == "email"
        assert body["content_type"] == "richtext"
        assert body["from_email"] == "news@example.test"
        assert body["type"] == "regular"
        assert body["template_id"] == 2

    async def test_lists_are_flattened_to_ids(
        self, client: ListmonkClient, stub: StubListmonk
    ) -> None:
        async with client:
            await client.test_campaign(7, ["someone@example.test"])

        # Mutation: drop the comprehension and pass `camp.get("lists", [])`
        # straight through. listmonk's campReq binds `lists` as []int, so the
        # objects the GET returns are not what the POST may carry back.
        assert stub.last("POST", "/api/campaigns/7/test").json["lists"] == [3, 5]

    async def test_attachments_are_included(
        self, client: ListmonkClient, stub: StubListmonk
    ) -> None:
        async with client:
            await client.test_campaign(7, ["someone@example.test"])

        assert stub.last("POST", "/api/campaigns/7/test").json["media"] == [11]

    async def test_recipients_survive_the_merge(
        self, client: ListmonkClient, stub: StubListmonk
    ) -> None:
        async with client:
            await client.test_campaign(7, ["a@example.test", "b@example.test"])

        # Mutation: remove the `"subscribers": subscribers` key. Merging the
        # saved campaign in is only useful if it does not displace the thing
        # the caller asked for.
        assert stub.last("POST", "/api/campaigns/7/test").json["subscribers"] == [
            "a@example.test",
            "b@example.test",
        ]

    async def test_it_reads_the_campaign_before_testing_it(
        self, client: ListmonkClient, stub: StubListmonk
    ) -> None:
        async with client:
            await client.test_campaign(7, ["someone@example.test"])

        # Mutation: delete the `await self.get_campaign(campaign_id)` line.
        # Without the GET there is nothing to merge, and the three assertions
        # above would be satisfied by hardcoded defaults.
        methods = [(r.method, r.path) for r in stub.requests]
        assert ("GET", "/api/campaigns/7") in methods
        assert methods.index(("GET", "/api/campaigns/7")) < methods.index(
            ("POST", "/api/campaigns/7/test")
        )


class TestUpdateSettingSendsRawValue:
    """UpdateSettingsByKey binds the body as json.RawMessage.

    Wrapping the value in ``{"value": ...}`` stores the whole object under the
    key.
    """

    async def test_string_value_is_the_whole_body(
        self, client: ListmonkClient, stub: StubListmonk
    ) -> None:
        async with client:
            await client.update_setting(
                "appearance.public.custom_css", "body {}"
            )

        recorded = stub.last("PUT", "/api/settings/appearance.public.custom_css")

        # Mutation: restore `json_data={"value": value}`. The body becomes
        # {"value": "body {}"} and both assertions fail — the second is
        # the one that names the actual breakage, since a wrapper is exactly
        # what listmonk writes into the settings document verbatim.
        assert recorded.json == "body {}"
        assert recorded.raw_body == b'"body {}"'

    @pytest.mark.parametrize(
        ("key", "value"),
        [("app.batch_size", 42), ("app.check_updates", True), ("app.check_updates", False),
         ("app.notify_emails", ["a", "b"]), ("maintenance.db", {"vacuum": True})],
        ids=["int", "true", "false", "array", "object"],
    )
    async def test_non_string_values_are_not_wrapped_either(
        self, client: ListmonkClient, stub: StubListmonk, key: str, value: Any
    ) -> None:
        async with client:
            await client.update_setting(key, value)

        recorded = stub.last("PUT", f"/api/settings/{key}")

        # Mutation: as above. The object case is the one that
        # makes the wrapper invisible to a naive assertion — a wrapped body is
        # also a JSON object, so asserting only "the body is a dict" would stay
        # green against the bug.
        assert recorded.json == value

        # The bytes, not just the decoded value: `True == 1` and `False == 0`
        # in Python, so a regression serialising booleans as integers would
        # leave the assertion above green on exactly the two cases where
        # listmonk cares about the difference. json.dumps(True) is "true".
        # Compact separators are httpx's, not a choice made here.
        assert recorded.raw_body == json.dumps(
            value, separators=(",", ":")
        ).encode()

    async def test_a_null_value_is_refused(
        self, client: ListmonkClient, stub: StubListmonk
    ) -> None:
        """httpx sends ``json=None`` as an empty body, and no setting needs a null."""
        async with client:
            with pytest.raises(ListmonkAPIError, match="needs a whole number"):
                await client.update_setting("app.batch_size", None)

        assert "PUT" not in {r.method for r in stub.requests}


class TestScheduleCampaignSavesSendAtFirst:
    """listmonk's status endpoint binds only ``status``.

    ``PUT /api/campaigns/{id}/status`` with ``{"status": "scheduled",
    "send_at": ...}`` drops the date, and core refuses ``scheduled`` while the
    stored ``send_at`` is null: "Campaign needs a date to be scheduled." The
    date has to be saved on the campaign first, then the status changed.
    """

    SEND_AT = "2026-11-27T07:00:00Z"

    async def test_send_at_is_saved_before_the_status_change(
        self, client: ListmonkClient, stub: StubListmonk
    ) -> None:
        async with client:
            await client.schedule_campaign(7, self.SEND_AT)

        # Mutation: restore the single status PUT carrying send_at. There is
        # no PUT to /api/campaigns/7 at all, so `index` raises.
        methods = [(r.method, r.path) for r in stub.requests]
        update = methods.index(("PUT", "/api/campaigns/7"))
        status = methods.index(("PUT", "/api/campaigns/7/status"))
        assert update < status
        assert stub.last("PUT", "/api/campaigns/7").json["send_at"] == self.SEND_AT
        assert stub.last("PUT", "/api/campaigns/7/status").json == {"status": "scheduled"}

    async def test_update_keeps_lists_media_and_attribs(
        self, client: ListmonkClient, stub: StubListmonk
    ) -> None:
        async with client:
            await client.schedule_campaign(7, self.SEND_AT)

        body = stub.last("PUT", "/api/campaigns/7").json
        assert body["lists"] == [3, 5]
        assert body["media"] == [11]
        assert body["attribs"] == {"issue": 48}

    async def test_update_does_not_rewrite_content(
        self, client: ListmonkClient, stub: StubListmonk
    ) -> None:
        async with client:
            await client.schedule_campaign(7, self.SEND_AT)

        # Unsent fields keep their stored values server-side; sending them
        # back would race any edit made between the GET and the PUT.
        body = stub.last("PUT", "/api/campaigns/7").json
        assert set(body) == {"lists", "media", "attribs", "send_at"}
