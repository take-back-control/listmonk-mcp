# listmonk-mcp

Connects an AI assistant to a [Listmonk](https://listmonk.app) newsletter
server on behalf of its operator: subscribers, lists, campaigns, templates,
media, bounces and settings, with sending email behind a hard gate.

Part of [Take Back Control](https://github.com/take-back-control): self-hosted MCP servers
for services you run or own.

**This is a fork of [rhnvrm/listmonk-mcp](https://github.com/rhnvrm/listmonk-mcp)**
(MIT, © 2025 Rohan Verma), which wrote the original server and tool set. The
fork adds an authenticated Streamable HTTP transport, the send gate, tool
annotations, metrics and a hardened container image. It is **not published to
PyPI**: `uvx listmonk-mcp` and `pip install listmonk-mcp` install the upstream
package, not this fork. Use the container image or run it from source.

## What it can do

| Tool | Access | What it does |
|---|---|---|
| `add_subscriber` | write · additive | Add a new subscriber to Listmonk. |
| `add_subscribers` | write · additive | Add up to 100 people to lists in one call. |
| `archive_campaign` | write · destructive · reaches others | Toggle whether a campaign appears on the public archive page. Publishing needs the send identity. |
| `batch_replace_in_campaign_body` | write · destructive | Perform multiple search-and-replace operations in one go. |
| `blocklist_bounced_subscribers` | write · destructive | Blocklist ALL subscribers with a bounce record. For selected ones, use blocklist_subscribers. |
| `blocklist_subscriber` | write · destructive | Blocklist a single subscriber (cannot be re-subscribed without manual action). |
| `blocklist_subscribers` | write · destructive | Blocklist multiple subscribers in one call. |
| `change_campaign_status` | write · destructive · reaches others | Change a campaign's status. |
| `change_subscriber_status` | write · destructive | Change subscriber status. |
| `check_listmonk_health` | read | Check that Listmonk answers, and name settings that still have sample values. |
| `create_campaign` | write · additive | Create a new email campaign. |
| `create_mailing_list` | write · additive | Create a new mailing list. |
| `create_template` | write · additive | Create a new email template. To make it the default, use set_default_template. |
| `delete_bounce` | write · destructive | Delete a single bounce record. |
| `delete_bounces` | write · destructive | Delete bounce records. |
| `delete_campaign` | write · destructive | Delete a campaign permanently. |
| `delete_campaigns` | write · destructive | Delete multiple campaigns in one call. |
| `delete_mailing_list` | write · destructive | Delete a mailing list. |
| `delete_media_file` | write · destructive | Delete a media file from Listmonk. |
| `delete_subscriber_bounces` | write · destructive | Delete all bounce records for a single subscriber. |
| `delete_template` | write · destructive | Delete an email template. |
| `gc_campaign_analytics` | write · destructive | Delete campaign analytics older than the given timestamp. |
| `gc_subscribers` | write · destructive | Garbage collect subscribers. |
| `gc_unconfirmed_subscriptions` | write · destructive | Delete unconfirmed double-opt-in subscriptions older than the given timestamp. |
| `get_about_info` | read | Get version / build / runtime info about this Listmonk instance. |
| `get_bounce` | read | Get a single bounce record by ID. |
| `get_campaign` | read | Get a specific campaign by ID including its results, send date and full body content. |
| `get_campaign_analytics` | read | Get campaign analytics (views, clicks, links, or bounces). |
| `get_campaigns` | read | Get all campaigns with optional status filter, with their results and send dates. |
| `get_dashboard_charts` | read | Get dashboard chart data (campaign views, link clicks over time). |
| `get_dashboard_counts` | read | Get dashboard counts (subscribers, lists, campaigns, etc). |
| `get_import_status` | read | Get the status of the current/last subscriber import. |
| `get_list_subscribers_tool` | read | Get subscribers for a specific mailing list. |
| `get_mailing_lists` | read | Get all mailing lists. |
| `get_media_list` | read | Get all media files from Listmonk. |
| `get_running_campaign_stats` | read | Get live stats for currently running campaigns (sent, to_send, rate). |
| `get_settings` | read | Get the full server settings document. |
| `get_subscriber_activity` | read | Get a subscriber's campaign views and link clicks. |
| `get_subscriber_bounces` | read | Get bounce records for a single subscriber. |
| `get_subscriber_by_email` | read | Find a subscriber by email address: ID, name, status, lists with the subscription status of each, and attributes. |
| `get_template` | read | Get a specific template by ID including its full body content. |
| `get_templates` | read | Get all email templates. |
| `list_bounces` | read | List bounce records with pagination and filtering. |
| `manage_subscriber_lists` | write · destructive | Bulk add / remove / unsubscribe subscribers from lists. |
| `patch_subscriber` | write · destructive | Patch a subscriber's lists or status (more surgical than update_subscriber). |
| `preview_existing_campaign` | read | Show an existing campaign as readers will get it, without sending it: the text with its links, and how many people it would go to. With `subscriber_id` as that person gets it. |
| `preview_template_body` | read | Render a preview of an unsaved template body. |
| `reload_app` | write · additive | Trigger a hot-reload of the Listmonk app (re-reads settings). |
| `remove_subscriber` | write · destructive | Remove a subscriber from Listmonk. |
| `replace_in_campaign_body` | write · destructive | Search and replace text in a campaign body (simple string matching). |
| `schedule_campaign` | write · additive · reaches others | Schedule a campaign for future delivery. |
| `search_subscribers` | read | Find subscribers by part of their name or email address, on any list or none. |
| `send_campaign` | write · additive · reaches others | Send a campaign to its lists now. |
| `set_default_template` | write · destructive | Mark a template of type campaign as the default for new campaigns. |
| `test_campaign` | write · additive · reaches others | Send a test of a campaign to specific email addresses without affecting list members. |
| `update_campaign` | write · destructive | Update an existing campaign. |
| `update_mailing_list` | write · destructive | Update an existing mailing list. |
| `update_setting` | write · destructive | Update a single settings key, except mail server, messenger, login, admin-page, public script, bounce, upload and sending speed settings, which are changed in the Listmonk admin pages. Refuses values Listmonk could not start with. |
| `update_subscriber` | write · destructive | Update the given fields of a subscriber. |
| `update_subscribers` | write · destructive | Set the same attributes for up to 100 people in one call. |
| `update_template` | write · destructive | Update an existing email template. To make it the default, use set_default_template. |
| `upload_media_file` | write · additive | Upload an image (jpg, jpeg, png, gif, webp, svg) to Listmonk. |

*Access* comes from each tool's MCP annotations (`readOnlyHint`, `destructiveHint`,
`idempotentHint`, `openWorldHint`). Clients use them to decide what to confirm with
you first. "Reaches others" means the call makes Listmonk email someone or publishes
to the public archive. No tool takes a SQL expression.

Clients that support [MCP Apps](https://modelcontextprotocol.io/extensions/apps/overview)
show campaigns as a list with progress and results, and analytics as a chart. The
view is a static page without network access; other clients get the same result as text.

### Sending

The read identity never sends email. A campaign send needs the separate send
identity and an approval per campaign (below). Without it every
email-producing path is refused before Listmonk is asked:

- `send_campaign`, `schedule_campaign`, and `change_campaign_status` to
  `running` or `scheduled` (pausing, cancelling and `draft` still work)
- `test_campaign`, except to the deployment's own addresses (below)

There are no tools for transactional mail, opt-in mail, SMTP tests, or starting
or stopping a subscriber import (Listmonk emails the admins when an import ends).

Send from the Listmonk admin UI, or through the send identity below.

**Approved campaign sends (send identity).** Set `LISTMONK_MCP_SEND_TOKEN_SHA256`
to the SHA-256 of a second, separate token and `LISTMONK_MCP_SEND_LISTS` to the
list ids it may send to. Give that token only to a client
mount that asks a person before every call (for example an MCP server configured to ask before
every call). For that identity alone, `send_campaign`,
`schedule_campaign` and `change_campaign_status` to `running`/`scheduled` act
when the request names the campaign by id **and** its exact subject, every
list of the campaign is a send list, and the campaign is `draft` or `paused`.
Anything else is refused with nothing sent. The identity comes
from the request's bearer token, never from an argument; the read token can
never send, and the two tokens must differ.

A scheduled campaign cannot be edited, sent or moved to another date: set it to
`draft` first (`paused` and `cancelled` work only on a running one), then send or schedule it with a new approval. `send_campaign` clears a
saved send date, so the campaign goes out now. Template edits are not checked, so changing a template
can change a scheduled campaign that uses it. Deleting one that a scheduled, running or paused campaign uses is refused.

**One opening without approval: test sends to the owner's own addresses.** Set
`LISTMONK_MCP_TEST_RECIPIENTS` to a comma-separated list of the operator's own
addresses. `test_campaign` then sends a campaign test when every recipient is on
that list, compared case-insensitively, and refuses the whole test if any
recipient is not. An address that is not a subscriber gets nothing, and the result
names it. Unset or empty keeps every test refused. Nothing else
opens: sends, schedules and sending status changes stay refused whatever the
list holds.

## Quick start

Make a token for your MCP client. The server gets only its SHA-256, the second line:

```sh
TOKEN=$(openssl rand -hex 32); echo "$TOKEN"
printf %s "$TOKEN" | sha256sum | cut -d' ' -f1
```

Copy `.env.example` to `.env`, fill it in (see
[Create API User and Token](#create-api-user-and-token)), and start the server:

```sh
docker run --rm --platform linux/amd64 -p 3000:3000 --env-file .env ghcr.io/take-back-control/listmonk-mcp:latest
```

The image is built for `linux/amd64` only. Docker Desktop emulates it on Apple
Silicon; on an ARM Linux host, run the server from source.

The server speaks plain HTTP on port 3000. Put a TLS reverse proxy in front of it
and add `https://<your-host>/mcp/` as a remote MCP server in your client, with that
token as the bearer token. On the same machine, `http://localhost:3000/mcp/` works too.

From source, for a local stdio client:

```sh
git clone https://github.com/take-back-control/listmonk-mcp.git
cd listmonk-mcp
uv sync --locked
uv run listmonk-mcp
```

For HTTP from source: `uv run --env-file .env listmonk-mcp --transport streamable-http`.

### Create API User and Token

1. In the Listmonk admin, open **Admin → Users** and add a user of type **API**.
2. Give it a role with the permissions the assistant should have.
3. Save, and copy the token Listmonk shows. The user name goes into
   `LISTMONK_MCP_USERNAME` and the token into `LISTMONK_MCP_PASSWORD`.

"invalid session" or a 403 from Listmonk means a wrong user name or token, or a
missing permission.

## Connecting a client

| Client | How |
|---|---|
| Claude (web, desktop, mobile) | Customize → Connectors → Add → Add custom connector → `https://<your-host>/mcp/`, sign-in method "API key" with the token from above, sent as `Authorization: Bearer`. On a Team or Enterprise plan everyone who uses the connector shares the one key you enter |
| Claude Code | `claude mcp add --transport http listmonk https://<your-host>/mcp/ --header "Authorization: Bearer <token>"` |
| Local stdio clients | The JSON block below |
| Other | Any client that speaks MCP Streamable HTTP and can send a bearer token |

The server does not offer OAuth to clients, so clients that only support OAuth connectors
cannot use it.

Claude Desktop, Cursor, Windsurf and Cline read this block from their MCP settings file
(in VS Code's `mcp.json` the outer key is `servers`):

```json
{
  "mcpServers": {
    "listmonk": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/listmonk-mcp", "listmonk-mcp"],
      "env": {
        "LISTMONK_MCP_URL": "http://localhost:9000",
        "LISTMONK_MCP_USERNAME": "your-api-username",
        "LISTMONK_MCP_PASSWORD": "your-api-token"
      }
    }
  }
}
```

## Authentication

Static bearer tokens. Every request to `/mcp/` must carry `Authorization:
Bearer <token>`, including each request inside a session: the session id is
not a credential. The server holds only SHA-256 digests of accepted tokens
(`LISTMONK_MCP_AUTH_TOKEN_SHA256`, comma-separated for rotation), never a
plaintext token, and the HTTP transport refuses to start without one. A second,
separate token (`LISTMONK_MCP_SEND_TOKEN_SHA256`) is the only identity that can
send a campaign. `/health` and the start page `/` are open. stdio is a local process and has no
authentication.

Towards Listmonk the server uses one API user (`LISTMONK_MCP_USERNAME` and its
API token in `LISTMONK_MCP_PASSWORD`). Nothing is stored by the server.

## Configuration

| Variable | Required | Default | Meaning |
|---|---|---|---|
| `LISTMONK_MCP_URL` | yes | — | Listmonk base URL. |
| `LISTMONK_MCP_USERNAME` | yes | — | Listmonk API user. |
| `LISTMONK_MCP_PASSWORD` | yes | — | That user's API token (not a login password). |
| `LISTMONK_MCP_TRANSPORT` | no | `stdio` (image: `streamable-http`) | `stdio` or `streamable-http`. |
| `LISTMONK_MCP_AUTH_TOKEN_SHA256` | for HTTP | — | Lowercase hex SHA-256 of each accepted token, comma-separated. |
| `LISTMONK_MCP_ALLOWED_HOSTS` | for HTTP | loopback only | Host names the public listener answers to, comma-separated. The start page shows the first public one. |
| `LISTMONK_MCP_READ_ONLY` | no | `false` | `true` offers only the tools that change nothing. |
| `LISTMONK_MCP_TOOLS` | no | all | Comma-separated tools to offer; `*` stands for any text, as in `get_*`. |
| `LISTMONK_MCP_DISABLED_TOOLS` | no | none | Comma-separated tools to switch off, also with `*`. Wins over the two settings above. |
| `LISTMONK_MCP_BIND_ADDR` | no | `0.0.0.0:3000` | Public listener (`/mcp/`, `/health`). |
| `LISTMONK_MCP_METRICS_BIND_ADDR` | no | `$POD_IP:9090`, else `127.0.0.1:9090` | Listener for `/metrics`. Never `0.0.0.0` by default. |
| `LISTMONK_MCP_SEND_TOKEN_SHA256` | no | — | SHA-256 of the separate send token. Must differ from every read token. |
| `LISTMONK_MCP_SEND_LISTS` | no | — | List ids the send identity may send to. Empty keeps every send refused. |
| `LISTMONK_MCP_TEST_RECIPIENTS` | no | — | Addresses `test_campaign` may send to. Empty keeps every test refused. |
| `LISTMONK_MCP_TIMEOUT` | no | `30` | Listmonk request timeout, seconds. |
| `LISTMONK_MCP_MAX_RETRIES` | no | `3` | Retries after a failed connection, and for reads after a timeout. |
| `LISTMONK_MCP_MAX_UPLOAD_BYTES` | no | `5120000` | Largest media upload. |
| `POD_IP` | no | — | Set by Kubernetes; used for the metrics default. |

A tool that is switched off is missing from the list and refused when called. A
name that no tool has stops startup.

To check your settings without starting the server:

```sh
docker run --rm --platform linux/amd64 --env-file .env ghcr.io/take-back-control/listmonk-mcp:latest --check-config
```

## Security

- **Transport:** Streamable HTTP. `Host` is checked against
  `LISTMONK_MCP_ALLOWED_HOSTS` plus loopback (anything else gets 421), and
  `Origin` against `https://` on those hosts plus loopback; requests without
  `Origin` (non-browser clients) are accepted.
- **Sending:** every path that makes Listmonk email someone is refused before
  Listmonk is asked, unless the send gate above lets it through.
- **Scripts:** Listmonk serves uploads and the public archive from the same address as
  its admin pages, so a script there could act with an admin's login, sending included.
  An SVG that can run a script is refused. Publishing with `archive_campaign` needs the
  send identity. The HTML is not checked, and the read identity can still edit a
  campaign that is already published: publish only content you trust.
- **Logging:** rejections log fixed fields only, access logs carry no query
  strings, and tokens are never logged (tests feed sentinel secrets and check
  the captured logs).
- **Image:** Python slim base pinned by digest, non-root (UID 65532); every
  release image is scanned with Trivy before it is published.
- Report vulnerabilities privately: see [SECURITY.md](SECURITY.md).

## Operations

Health: `GET /health` (status, version, revision). Metrics: `9090/metrics`
(Prometheus), on a separate listener that should not be exposed with `/mcp/`.

## Compatibility

| | |
|---|---|
| MCP protocol | 2024-11-05 to 2025-11-25, negotiated via `initialize`; no 2026-07-28 or `server/discover` |
| SDK | Python `mcp` 1.30.0 |
| Python | 3.11 or later (image: 3.13) |

## Development

```sh
uv sync --locked --extra dev
uv run ruff check src/ tests/ scripts/
uv run mypy src/ scripts/
uv run pytest
uv run python scripts/check_workflow_guard.py
```

A local Listmonk for testing:

```sh
docker compose -f docs/listmonk-docker-compose.yml up -d
```

Open <http://localhost:9000> and create the admin user on the first visit.

Engineering notes for contributors and agents are in [`AGENTS.md`](AGENTS.md).

## License

MIT (SPDX: `MIT`) — Copyright (c) 2025 Rohan Verma (rhnvrm), as in [LICENSE](LICENSE).
This fork keeps that licence and its copyright notice.
