"""Server-side rendering for the status page.

One renderer, used for both the HTML page and the JSON payload, so the
first paint and the auto-refresh always agree. Every value that reaches the
browser is escaped here.
"""
from __future__ import annotations

from datetime import datetime, timezone
from html import escape
from pathlib import Path

TEMPLATE_DIR = Path(__file__).parent / "templates"

VERDICT_CLASS = {"LIVE": "live", "DEGRADED": "degraded", "DOWN": "down"}


def _fmt_time(value: datetime | None) -> str:
    if value is None:
        return "never"
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _age(value: datetime | None, now: datetime | None = None) -> str:
    if value is None:
        return "never"
    reference = now or datetime.now(timezone.utc)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    seconds = int((reference - value).total_seconds())
    if seconds < 60:
        return f"{seconds}s ago"
    if seconds < 3600:
        return f"{seconds // 60}m ago"
    if seconds < 86400:
        return f"{seconds // 3600}h ago"
    return f"{seconds // 86400}d ago"


def render_checks(checks: list[dict]) -> str:
    """The health checks, each with its own outcome."""
    if not checks:
        return '<li class="check"><span class="name">no checks ran</span></li>'
    rows = []
    for check in checks:
        state = "ok" if check["ok"] else "bad"
        mark = "OK" if check["ok"] else "FAIL"
        rows.append(
            '<li class="check {state}">'
            '<span class="mark">{mark}</span>'
            '<span class="name">{name}</span>'
            '<span class="detail">{detail}</span>'
            "</li>".format(
                state=state,
                mark=mark,
                name=escape(str(check["name"])),
                detail=escape(str(check["detail"])),
            )
        )
    return "".join(rows)


def render_activity(activity: dict) -> str:
    """The background activity cards, stale ones marked."""
    cards = []
    for label, key in (
        ("Reconcile sweep", "reconciler"),
        ("Nirvana poll", "nirvana_poll"),
        ("Orphan sweep", "orphan_sweep"),
    ):
        entry = activity.get(key) or {}
        stale = bool(entry.get("stale"))
        state = "stale" if stale else "fresh"
        cards.append(
            '<div class="card {state}">'
            '<div class="card-label">{label}</div>'
            '<div class="card-value">{when}</div>'
            '<div class="card-sub">{age}{suffix}</div>'
            "</div>".format(
                state=state,
                label=escape(label),
                when=escape(str(entry.get("at") or "never")),
                age=escape(str(entry.get("age") or "never")),
                suffix=" (stale)" if stale else "",
            )
        )
    return "".join(cards)


def render_counters(counters: dict) -> str:
    """The numeric counters."""
    items = (
        ("Linked task pairs", counters.get("linked_pairs")),
        ("Syncs (24h)", counters.get("syncs_24h")),
        ("Errors (24h)", counters.get("errors_24h")),
        ("Echoes suppressed (24h)", counters.get("echoes_suppressed_24h")),
        ("Queue depth", counters.get("queue_depth")),
    )
    cells = "".join(
        '<div class="stat"><div class="stat-value">{value}</div>'
        '<div class="stat-label">{label}</div></div>'.format(
            value=escape(str(value if value is not None else 0)),
            label=escape(str(label)),
        )
        for label, value in items
    )
    return cells


def render_kill_switches(kills: dict) -> str:
    """The operational switches, labelled by what they do."""
    rows = []
    for label, value in (
        ("Zoho deletion paths", kills.get("deletes")),
        ("Orphan sweep", "disarmed" if kills.get("orphan_sweep_disarmed") else "armed"),
        ("Trash delete", "disarmed" if kills.get("trash_delete_disarmed") else "armed"),
        ("Email notifications", kills.get("notifications")),
    ):
        warn = str(value) in ("armed", "partly armed", "muted")
        rows.append(
            '<div class="switch {cls}"><span class="switch-label">{label}</span>'
            '<span class="switch-value">{value}</span></div>'.format(
                cls="warn" if warn else "calm",
                label=escape(str(label)),
                value=escape(str(value)),
            )
        )
    return "".join(rows)


def render_last_sync(last_sync: dict | None) -> str:
    """When the last sync happened, and what triggered it."""
    if not last_sync:
        return '<div class="card"><div class="card-label">Last sync</div>' \
               '<div class="card-value">never</div></div>'
    return (
        '<div class="card"><div class="card-label">Last sync</div>'
        '<div class="card-value">{when}</div>'
        '<div class="card-sub">via {source}</div></div>'.format(
            when=escape(str(last_sync.get("at_display") or last_sync.get("at") or "")),
            source=escape(str(last_sync.get("source") or "")),
        )
    )


def render_feed(feed: list[dict]) -> str:
    """The recent-changes table. Ids, actions and reasons only — never subjects."""
    if not feed:
        return ""
    rows = []
    for entry in feed:
        rows.append(
            "<tr>"
            '<td class="at">{at}</td>'
            '<td><span class="action action-{action}">{action}</span></td>'
            "<td>{source}</td>"
            '<td class="id">{zid}</td>'
            "<td>{reason}</td>"
            "</tr>".format(
                at=escape(str(entry.get("at_display") or "")),
                action=escape(str(entry.get("action") or "")),
                source=escape(str(entry.get("source") or "")),
                zid=escape(str(entry.get("zoho_task_id") or "")),
                reason=escape(str(entry.get("reason") or "—")),
            )
        )
    return "".join(rows)


def render_page(snapshot: dict) -> str:
    """The full HTML page."""
    template = (TEMPLATE_DIR / "status.html").read_text(encoding="utf-8")
    html = snapshot.get("html", {})
    replacements = {
        "{{VERDICT}}": escape(str(snapshot.get("verdict", "UNKNOWN"))),
        "{{VERDICT_CLASS}}": escape(
            str(VERDICT_CLASS.get(snapshot.get("verdict", ""), "degraded"))
        ),
        "{{GENERATED_AT}}": escape(str(snapshot.get("generated_at_display", ""))),
        "{{CHECKS}}": html.get("checks", ""),
        "{{ACTIVITY}}": html.get("activity", ""),
        "{{COUNTERS}}": html.get("counters", ""),
        "{{KILLSWITCHES}}": html.get("killswitches", ""),
        "{{LAST_SYNC}}": html.get("last_sync", ""),
        "{{FEED}}": html.get("feed", ""),
        "{{FEED_EMPTY}}": html.get("feed_empty", ""),
        "{{FAILING}}": escape(str(snapshot.get("failing_summary", ""))),
    }
    for placeholder, value in replacements.items():
        template = template.replace(placeholder, value)
    return template
