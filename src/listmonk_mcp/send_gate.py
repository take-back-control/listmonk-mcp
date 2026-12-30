"""The send gate: email goes out only on the paths opened below.

Every tool path that makes Listmonk email someone is refused before any
request to Listmonk:

* ``send`` - ``send_campaign``
* ``schedule`` - ``schedule_campaign``
* ``status`` - ``change_campaign_status`` to ``running`` or ``scheduled``, which
  is the same request ``send_campaign`` makes; gating ``send_campaign`` alone
  would leave this open
* ``test`` - ``test_campaign``, real mail to real subscribers, except to the
  configured own addresses (``LISTMONK_MCP_TEST_RECIPIENTS``); see
  :func:`check_test`

There is no tool for transactional mail, opt-in mail, the SMTP test, or
starting or stopping an import (Listmonk emails the admins when one ends).
Subscriber writes are not gated: they are built so that Listmonk's opt-in hook
never runs (see ``ListmonkClient.create_subscriber``), which needs no check and
so has no race. Measured against Listmonk v6.1.0; see AGENTS.md.

Two openings, both deliberate operator decisions:

* A test of a campaign sent only to the operator's own addresses, without approval: every
  recipient must be on the configured allow-list, or the whole test is
  refused. An empty allow-list keeps it refused like the rest.
* A campaign send, schedule, or status change to running or scheduled, approved
  by the operator case by case (:func:`check_campaign_send`). It needs all of: the
  separate send identity (:mod:`listmonk_mcp.auth`), held only by the client
  mount that asks before every call, never the read token; the campaign
  named by id *and* by its exact subject, so the approval request names the
  campaign that goes out; every list of the campaign on the configured send
  lists (``LISTMONK_MCP_SEND_LISTS``, empty keeps sends refused); and the
  campaign in a state Listmonk would start from. No argument, flag or
  environment variable opens a send for the read identity.

Pausing and cancelling are never gated: they stop mail.

Authentication (:mod:`listmonk_mcp.auth`) decides who may talk to the server
at all; this gate holds even for an authenticated caller.
"""

from __future__ import annotations

import logging
from typing import Final, NoReturn

from . import metrics

logger = logging.getLogger(__name__)

ACTIONS: Final = frozenset({"send", "schedule", "status", "test"})

# change_campaign_status values that make Listmonk send. Everything else
# (paused, cancelled, draft) stops or holds mail and is not gated.
SENDING_STATUSES: Final = frozenset({"running", "scheduled"})


class SendRefused(Exception):
    """A gated action was refused. The message is safe to return to a caller."""


def check(action: str, what: str) -> NoReturn:
    """Refuse ``action``. Always raises :class:`SendRefused`; never touches
    Listmonk.

    ``what`` describes the attempt for the log line and the refusal, e.g.
    ``campaign 316``. It is never a metric label and never carries an email
    address.
    """
    if action not in ACTIONS:
        raise ValueError(f"unknown send-gate action {action!r}")
    metrics.record_send_gate(action, "refused")
    logger.warning("send gate refused: %s %s", action, what)
    raise SendRefused(
        f"Refused: this server does not send email ({action}, {what}). Nothing "
        "was sent and Listmonk was not asked to send. Sending is done in the "
        "Listmonk admin UI by a person."
    )


# Statuses a campaign may be started or scheduled from. Not "scheduled":
# Listmonk refuses to start or schedule it, but would save a new date first.
_STARTABLE: Final = frozenset({"draft", "paused"})


def check_campaign_send(
    action: str,
    campaign: dict[str, object],
    *,
    sender: bool,
    subject: str | None,
    allowed_lists: frozenset[int],
    what: str,
) -> None:
    """Allow one approved campaign send, schedule or start; otherwise refuse
    like :func:`check`.

    ``campaign`` is the campaign as Listmonk returns it (``data`` of
    ``GET /api/campaigns/:id``). ``sender`` says whether the request carries
    the send identity. ``subject`` is the subject the caller named, which must
    equal the campaign's exactly.
    """
    if action not in {"send", "schedule", "status"}:
        raise ValueError(f"not a campaign send action: {action!r}")
    if not sender or not allowed_lists:
        check(action, what)
    reason = None
    raw_lists = campaign.get("lists")
    lists = {
        item["id"]
        for item in (raw_lists if isinstance(raw_lists, list) else [])
        if isinstance(item, dict) and "id" in item
    }
    if None in lists:  # how Listmonk returns a list deleted since
        reason = "the campaign names a deleted list"
    elif not lists or not lists <= allowed_lists:
        barred = ", ".join(str(one) for one in sorted(lists - allowed_lists, key=str))
        reason = (
            f"the campaign targets a list that may not be sent to: {barred}. Whoever runs this "
            "server adds the ID to LISTMONK_MCP_SEND_LISTS"
            if barred
            else "the campaign has no list"
        )
    elif subject is None or subject.strip() != str(campaign.get("subject") or "").strip():
        reason = "the subject named does not match the campaign's subject"
    elif campaign.get("status") == "scheduled":
        reason = "the campaign is already scheduled; set its status to draft first"
    elif str(campaign.get("status") or "") not in _STARTABLE:
        reason = f"the campaign is already {campaign.get('status') or 'in an unknown state'}"
    if reason is not None:
        metrics.record_send_gate(action, "refused")
        logger.warning("send gate refused: %s %s (%s)", action, what, reason)
        raise SendRefused(
            f"Refused: {reason} ({action}, {what}). This call sent nothing."
        )
    metrics.record_send_gate(action, "allowed")
    logger.warning("send gate allowed: %s %s for the send identity", action, what)


def check_test(subscribers: list[str], allowed: frozenset[str], what: str) -> list[str]:
    """Allow a test send only when every recipient is an allow-listed own
    address; return the normalised recipients to send to. Otherwise refuse,
    never echoing an address.

    ``allowed`` holds normalised (stripped, lower-case) addresses, see
    :meth:`listmonk_mcp.config.Config.test_recipient_set`.
    """
    recipients = sorted({s.strip().lower() for s in subscribers})
    if not allowed or not recipients or not set(recipients) <= allowed:
        if allowed:
            metrics.record_send_gate("test", "refused")
            logger.warning("send gate refused: test %s (recipient not allow-listed)", what)
            raise SendRefused(
                f"Refused: test sends go only to the configured own addresses (test, {what}). "
                "Nothing was sent and Listmonk was not asked to send. Adding the address as a "
                "subscriber does not change this: whoever runs this server adds it to "
                "LISTMONK_MCP_TEST_RECIPIENTS."
            )
        check("test", what)
    metrics.record_send_gate("test", "allowed")
    logger.info("send gate allowed: test %s to allow-listed addresses", what)
    return recipients
