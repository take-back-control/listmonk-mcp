"""MCP protocol annotations that drive client-side read/write policy."""

from pathlib import Path

from listmonk_mcp import server

AGENT_READ_ONLY_TOOLS = {
    "check_listmonk_health",
    "get_subscriber_activity",
    "get_mailing_lists",
    "get_list_subscribers_tool",
    "get_campaigns",
    "get_campaign",
    "preview_existing_campaign",
    "get_running_campaign_stats",
    "get_campaign_analytics",
    "get_templates",
    "get_template",
    "preview_template_body",
    "get_media_list",
}

PRODUCTION_DELIVERY_TOOLS = {"send_campaign", "schedule_campaign"}


def test_agent_read_policy_is_explicit_without_weakening_delivery_gate() -> None:
    tools = server.mcp._tool_manager._tools

    missing = sorted((AGENT_READ_ONLY_TOOLS | PRODUCTION_DELIVERY_TOOLS) - tools.keys())
    read_tools_without_hint = sorted(
        name
        for name in AGENT_READ_ONLY_TOOLS
        if getattr(tools[name].annotations, "readOnlyHint", None) is not True
    )
    delivery_tools_marked_read_only = sorted(
        name
        for name in PRODUCTION_DELIVERY_TOOLS
        if getattr(tools[name].annotations, "readOnlyHint", None) is True
    )

    assert (missing, read_tools_without_hint, delivery_tools_marked_read_only) == (
        [],
        [],
        [],
    )


# Every registered tool with its four hints: (readOnly, destructive, idempotent,
# openWorld). The convention is in server._hints. A tool added without a row
# here, or a row whose tool is gone, fails the test below.
EXPECTED_HINTS: dict[str, tuple[bool, bool, bool, bool]] = {
    "check_listmonk_health": (True, False, True, False),
    "add_subscriber": (False, False, False, False),
    "add_subscribers": (False, False, False, False),
    "update_subscriber": (False, True, True, False),
    "update_subscribers": (False, True, True, False),
    "remove_subscriber": (False, True, True, False),
    "change_subscriber_status": (False, True, True, False),
    "patch_subscriber": (False, True, True, False),
    "blocklist_subscriber": (False, True, True, False),
    "blocklist_subscribers": (False, True, True, False),
    "manage_subscriber_lists": (False, True, True, False),
    "get_subscriber_activity": (True, False, True, False),
    "get_subscriber_by_email": (True, False, True, False),
    "get_subscriber_bounces": (True, False, True, False),
    "delete_subscriber_bounces": (False, True, True, False),
    "search_subscribers": (True, False, True, False),
    "list_bounces": (True, False, True, False),
    "get_bounce": (True, False, True, False),
    "delete_bounce": (False, True, True, False),
    "delete_bounces": (False, True, True, False),
    "blocklist_bounced_subscribers": (False, True, True, False),
    "get_import_status": (True, False, True, False),
    "get_mailing_lists": (True, False, True, False),
    "create_mailing_list": (False, False, False, False),
    "update_mailing_list": (False, True, True, False),
    "delete_mailing_list": (False, True, True, False),
    "get_list_subscribers_tool": (True, False, True, False),
    "get_campaigns": (True, False, True, False),
    "get_campaign": (True, False, True, False),
    "preview_existing_campaign": (True, False, True, False),
    "create_campaign": (False, False, False, False),
    "update_campaign": (False, True, True, False),
    "send_campaign": (False, False, False, True),
    "schedule_campaign": (False, False, False, True),
    "test_campaign": (False, False, False, True),
    "change_campaign_status": (False, True, False, True),
    "archive_campaign": (False, True, True, True),
    "delete_campaign": (False, True, True, False),
    "delete_campaigns": (False, True, True, False),
    "get_running_campaign_stats": (True, False, True, False),
    "get_campaign_analytics": (True, False, True, False),
    "get_templates": (True, False, True, False),
    "get_template": (True, False, True, False),
    "create_template": (False, False, False, False),
    "update_template": (False, True, True, False),
    "delete_template": (False, True, True, False),
    "set_default_template": (False, True, True, False),
    "preview_template_body": (True, False, True, False),
    "get_settings": (True, False, True, False),
    "update_setting": (False, True, True, False),
    "reload_app": (False, False, True, False),
    "get_about_info": (True, False, True, False),
    "get_dashboard_counts": (True, False, True, False),
    "get_dashboard_charts": (True, False, True, False),
    "gc_subscribers": (False, True, True, False),
    "gc_campaign_analytics": (False, True, True, False),
    "gc_unconfirmed_subscriptions": (False, True, True, False),
    "get_media_list": (True, False, True, False),
    "upload_media_file": (False, False, False, False),
    "delete_media_file": (False, True, True, False),
    "replace_in_campaign_body": (False, True, False, False),
    "batch_replace_in_campaign_body": (False, True, False, False),
}


def test_every_tool_declares_all_four_hints_as_the_table_says() -> None:
    tools = server.mcp._tool_manager._tools

    assert sorted(tools) == sorted(EXPECTED_HINTS), (
        "tools without a row: "
        f"{sorted(set(tools) - set(EXPECTED_HINTS))}; "
        f"rows without a tool: {sorted(set(EXPECTED_HINTS) - set(tools))}"
    )
    wrong = {
        name: (actual, EXPECTED_HINTS[name])
        for name, tool in tools.items()
        if (
            actual := (
                getattr(tool.annotations, "readOnlyHint", None),
                getattr(tool.annotations, "destructiveHint", None),
                getattr(tool.annotations, "idempotentHint", None),
                getattr(tool.annotations, "openWorldHint", None),
            )
        )
        != EXPECTED_HINTS[name]
    }
    assert wrong == {}


def _readme_access(read_only: bool, destructive: bool, open_world: bool) -> str:
    base = "read" if read_only else ("write · destructive" if destructive else "write · additive")
    return f"{base} · reaches others" if open_world else base


def test_readme_tool_table_matches_expected_hints() -> None:
    """The README tool table is generated from the tools; keep it from drifting."""
    readme = (Path(__file__).resolve().parent.parent / "README.md").read_text(encoding="utf-8")
    rows: dict[str, str] = {}
    for line in readme.splitlines():
        if not line.startswith("| `"):
            continue
        name, sep, rest = line[3:].partition("` | ")
        access, sep2, _ = rest.partition(" | ")
        if sep and sep2 and access.startswith(("read", "write")):
            rows[name] = access
    expected = {
        name: _readme_access(hints[0], hints[1], hints[3]) for name, hints in EXPECTED_HINTS.items()
    }
    assert rows == expected
