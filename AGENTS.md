# AGENTS.md

Commands, rules and pitfalls for `listmonk-mcp`. What the code shows is not repeated here.

This is a fork of `rhnvrm/listmonk-mcp`. Say in every pull request whether the
change stays in this fork or should go upstream.

## Commands

```sh
uv sync --locked --extra dev
uv run ruff check src/ tests/ scripts/
uv run mypy src/ scripts/
uv run pytest
uv run python scripts/check_workflow_guard.py
```

Dependency advisories: `uv export --locked --all-extras --no-hashes --no-emit-project > req.txt`,
then `uvx --from pip-audit==2.10.1 pip-audit -r req.txt --no-deps --disable-pip`.
Audit the lock, not the declared ranges, and upgrade only the affected packages
(`uv lock --upgrade-package ...`). `mcp` stays at `>=1.30,<2`: 2.x moves `FastMCP`.

CI runs Python 3.13. 3.11, the declared minimum, is only type-checked.

## Testing against Listmonk

Never test against a live Listmonk, and do not create API users or roles on one.
Which permissions the credential has is the operator's decision
(`campaigns:send` is separate from `campaigns:manage`).

For most work, point `LISTMONK_MCP_URL` at a stub. To find out what Listmonk does,
run a throwaway `listmonk/listmonk:v6.1.0` with its own Postgres, SMTP pointed at
a mail catcher and only `@example.test` addresses. Seed an API user into `users`
(`type='api'`, the token is the plaintext `password`, read at startup; v6.2.0 stores a hash, so create the user through `POST /api/users` there) and mount a
tmpfs at `/listmonk/uploads`, or media upload fails.

## Sending mail

- `send_gate.py` names every path that makes Listmonk send mail and what opens it.
  A new tool that can cause mail goes through it. The read token
  sends nothing but campaign tests to the configured own addresses.
- Unlike upstream, there are no tools for transactional, opt-in, import or
  SMTP-test mail.
- `change_campaign_status("running")` is the same request as `send_campaign`. Its
  status is normalised before the check, or `" Running"` would pass.
- A string argument in a URL can reach any endpoint. `_check_endpoint` refuses every
  path segment that is not a plain name; allowlist each string argument as well.
- Do not guard a side effect with a read followed by a write: the state can change
  in between. Build the request so that the side effect cannot happen.

Subscriber writes in Listmonk v6.1.0, measured:

| Request | Lists | Mail |
|---|---|---|
| `PUT /api/subscribers/:id` without `email` | — | rejected, "Invalid email" |
| `PUT` with `email`, without `lists` | **all subscriptions deleted** | 0 |
| `PATCH` status or attributes only | kept | **opt-in re-sent** for every unconfirmed double opt-in subscription |
| `PATCH` the same, `preconfirm_subscriptions: true` | kept, statuses unchanged | 0 |
| `PATCH` with `lists` including an unconfirmed double opt-in list | replaced | 1 |
| `PUT /api/subscribers/lists` (manage) | as asked | 0 |
| `POST /api/subscribers` on a double opt-in list, no preconfirm | created | 1 |

So every subscriber POST and PATCH carries `preconfirm_subscriptions: true` and no
lists, and membership changes only through `PUT /api/subscribers/lists`.
`TestOptinHookNeverRuns` holds every subscriber-write tool to that.

## What may reach a caller, a log or a metric

- No caller-supplied SQL goes to Listmonk. Its read-only dry run still reads any
  table, and its error text returns the data.
- A 5xx, or a message with database error text, is reduced to its status and a
  reference. Listmonk's own logs are not exposed for the same reason.
- A failed tool call raises `ToolError`. FastMCP reports a returned string as a
  success. `safe_execute_async` does this for every tool body and hides unexpected
  errors behind a reference.
- httpx logs full URLs at INFO, with subscriber addresses in them. `server.py` keeps
  the `httpx` and `httpcore` loggers at WARNING.
- A tool name in a request is caller-controlled: unregistered names share one metric
  label. No exception text, address, campaign body or credential in a label.

## Settings

Listmonk v6.2.0 stores any JSON for any key and restarts. Measured or read in its source:

- It stops at the start with a text in a number, an empty `app.lang`, another
  `upload.provider` than `filesystem` or `s3`, an enabled bounce mailbox that is not
  `pop`, an enabled SendGrid webhook with a valid key that is not an EC key, or too
  large a product of `app.concurrency` and `app.message_rate`, for which it reserves memory.
- It starts, but cannot read its settings any more, with `10.5` or `500.0` in a number
  or a number in a list of texts.
- It serves the folder in `upload.filesystem.upload_path` to everyone, without a login.
  With `.` that includes its own `config.toml`.

A key that can stop the start or publish files and that nobody sets through an assistant goes into
`_ADMIN_ONLY_SETTING`, not into a check of its values. `_check_setting` checks the rest.
Check a new Listmonk version for more.

## Answers

- Listmonk answers 200 for an unknown ID in blocklist and delete calls, and drops an
  unknown list, an unusable template and an unknown content type from a campaign.
  Read first and refuse; the read serves the report, it does not guard a send.
- An unknown or non-campaign template set as default leaves no default at all.
- `search` for subscribers is a regular expression: send it through `re.escape`.
- Tools have no output schema, or every answer goes out twice. `kit.js` is shared and
  expects structured data, so `campaigns.js` has its own `resultData`.

## HTTP transport

- Every `/mcp/` request needs a bearer token, also inside a session: the session id
  is not a credential. There is no unauthenticated mode.
- The endpoint is `/mcp/`; `/mcp` redirects to it. `streamable_http_path` must be
  `"/mcp/"`, or the redirect turns round.
- Without the public host name in `LISTMONK_MCP_ALLOWED_HOSTS` every request gets
  421, and the log does not say why.
- `/metrics` has its own listener and never defaults to `0.0.0.0`, so that it is not
  public with `/mcp/`.
- FastMCP runs its `lifespan` once per MCP session, not per process. Over HTTP the
  Listmonk client belongs to the ASGI lifespan, or one session closes the client
  another is using.
- `sse_starlette` keeps one exit event across event loops. Tests that open several
  sessions reset it (`tests/test_auth.py`).

## Media

- `upload_media_file` reads `file_path` on the server's filesystem. A caller on
  another host sends `content_base64` and `filename`.
- Every refusal is a `MediaValidationError` before any request. A path is opened once
  with `O_NONBLOCK`, checked with `fstat` on that descriptor and read up to limit + 1
  bytes, so it cannot block, be swapped or grow past the limit.
- `max_upload_bytes` may be `None` (no limit): check for it before comparing.
- SVG gets text checks, not a parser. Listmonk serves it as uploaded, on the admin
  pages' origin and without a CSP, so whatever can run a script is refused.
  The public archive serves a campaign's scripts the same way, and is not checked.
- Listmonk v6.1.0 ignores the `title` field, adds a suffix to an existing file name
  (report the name it returns), gives no file size, and has no `PUT /api/media/:id`.

## Campaign edits

Measured against Listmonk v6.1.0:

- A start with a future `send_at` answers `running` but stores `scheduled`. Clear the
  date first and read the status back; the reply proves nothing.
- `scheduled` is refused for a campaign that is already scheduled, but a `send_at` sent
  before it is saved. The gate therefore refuses scheduled campaigns.
- Every edit fails while the stored `send_at` is in the past, unless it sends `null`.
- Fields left out of the `PUT`, such as `name` and `body`, are kept.

Hold `_campaign_lock` from reading a campaign to writing it: clients call tools in parallel.

What Listmonk does when `media` or `attribs` is missing from a campaign `PUT`, or the
name or tags from a list `PUT`, was not measured, so every update sends the saved values.

## Image and workflows

- Build the venv at its final path with `--no-editable`. A moved or editable venv
  fails when the container starts, not when it is built.
- Use `uv sync --locked`. `--frozen` does not notice a lock that is out of date.
- The lock is not the whole image: the base has its own Python and Debian packages.
  Audit both. pip is removed from the runtime image.
- An image index with attestations has no `containerimage.config.digest`. Resolve
  the single `linux/amd64` manifest and check its config, never the scan's own claim.
- The release scans one OCI archive and publishes those same bytes. The gate refuses
  every CRITICAL finding, every fixable HIGH and every secret, and an empty report.
- CI never logs in to a registry. Only a `vX.Y.Z` tag on `main` that matches the
  `pyproject.toml` version publishes, and a prerelease leaves `latest` alone.
- Branch guards in workflows must say `main`; any other name disables them silently.
  PyYAML reads the key `on:` as `True`, so `document["on"]` fails.
- Require the `python` check on `main`, not `container`: `container` is skipped when
  `python` fails, and a skipped required check counts as passed.
