"""httpx must not log request URLs: Listmonk queries carry subscriber data."""

import logging

import listmonk_mcp.server  # noqa: F401  (importing configures logging)


def test_http_client_loggers_do_not_log_request_urls() -> None:
    for name in ("httpx", "httpcore"):
        assert not logging.getLogger(name).isEnabledFor(logging.INFO), name
