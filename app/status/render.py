"""Server-side rendering for the status page.

One renderer, used for both the HTML page and the JSON payload, so the
first paint and the auto-refresh always agree. Every value that reaches the
browser is escaped here.
"""
from __future__ import annotations

import re
from html import escape
from pathlib import Path

TEMPLATE_DIR = Path(__file__).parent / "templates"
TEMPLATE_PATH = TEMPLATE_DIR / "status.html"

VERDICT_CLASS = {"LIVE": "live", "DEGRADED": "degraded", "DOWN": "down"}

# A placeholder is {{NAME}}. The substitution is a single pass, so a value
# that happens to contain "{{ACTIVITY}}" can never be substituted a second
# time.
PLACEHOLDER_RE = re.compile(r"\{\{([A-Z_]+)\}\}")


def _template() -> str:
    """The page template, read once and cached."""
    global _TEMPLATE_CACHE
    if _TEMPLATE_CACHE is None:
        _TEMPLATE_CACHE = TEMPLATE_PATH.read_text(encoding="utf-8")
    return _TEMPLATE_CACHE


_TEMPLATE_CACHE: str | None = None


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


def _time_tag(iso: str | None, fallback: str = "", short: bool = False) -> str:
    """A <time> element carrying the instant, for the browser to localise."""
    if not iso:
        return f'<span class="when">{escape(fallback or "never")}</span>'
    fmt = ' data-fmt="short"' if short else ""
    return (
        f'<time datetime="{escape(iso)}" data-ts="{escape(iso)}"{fmt}>'
        f"{escape(fallback or iso)}</time>"
    )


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
                when=_time_tag(entry.get("at"), entry.get("at_display") or "never"),
                age=escape(str(entry.get("age") or "never")),
                suffix=" (stale)" if stale else "",
            )
        )
    return "".join(cards)


def render_counters(counters: dict) -> str:
    """The numeric counters.

    The error counter shows the failures of the service itself. Failures a
    test run caused on purpose are shown separately, so the number never
    reads as a fault that is not there.
    """
    excluded = counters.get("test_errors_24h") or 0
    error_note = (
        f'<div class="stat-note">{excluded} from test runs</div>' if excluded else ""
    )
    items = (
        ("Linked task pairs", counters.get("linked_pairs"), ""),
        ("Syncs (24h)", counters.get("syncs_24h"), ""),
        ("Errors (24h)", counters.get("errors_24h"), error_note),
        ("Echoes suppressed (24h)", counters.get("echoes_suppressed_24h"), ""),
        ("Queue depth", counters.get("queue_depth"), ""),
    )
    cells = "".join(
        '<div class="stat"><div class="stat-value">{value}</div>'
        '<div class="stat-label">{label}</div>{note}</div>'.format(
            value=escape(str(value if value is not None else 0)),
            label=escape(str(label)),
            note=note,
        )
        for label, value, note in items
    )
    return cells


def render_kill_switches(kills: dict) -> str:
    """The operational switches, labelled by what they do.

    These are states, not alarms: "armed" is the normal state of a live
    deletion path, so it is rendered in the ordinary text colour. A switch
    that is off is quieter, not louder.
    """
    rows = []
    for label, value, tone in (
        ("Zoho deletion paths", kills.get("deletes"), "calm"),
        ("Orphan sweep", "disarmed" if kills.get("orphan_sweep_disarmed") else "armed",
         "quiet" if kills.get("orphan_sweep_disarmed") else "calm"),
        ("Trash delete", "disarmed" if kills.get("trash_delete_disarmed") else "armed",
         "quiet" if kills.get("trash_delete_disarmed") else "calm"),
        ("Email notifications", kills.get("notifications"),
         "quiet" if kills.get("notifications") == "muted" else "calm"),
    ):
        rows.append(
            '<div class="switch {cls}"><span class="switch-label">{label}</span>'
            '<span class="switch-value">{value}</span></div>'.format(
                cls=tone,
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
            when=_time_tag(last_sync.get("at"), last_sync.get("at_display") or ""),
            source=escape(str(last_sync.get("source") or "")),
        )
    )


def render_feed(feed: list[dict]) -> str:
    """The recent-changes table. Ids, actions and reasons only — never subjects.

    The empty-feed message is part of this fragment, not a separate element:
    the refresh script swaps the whole table body, so a message living
    outside it would vanish on the first refresh.
    """
    if not feed:
        return '<tr><td colspan="5" class="empty">No changes recorded yet.</td></tr>'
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
                at=_time_tag(entry.get("at"), entry.get("at_display") or "", short=True),
                action=escape(str(entry.get("action") or "")),
                source=escape(str(entry.get("source") or "")),
                zid=escape(str(entry.get("zoho_task_id") or "")),
                reason=escape(str(entry.get("reason") or "—")),
            )
        )
    return "".join(rows)


def render_page(snapshot: dict) -> str:
    """The full HTML page."""
    html = snapshot.get("html", {})
    values = {
        "VERDICT": escape(str(snapshot.get("verdict", "UNKNOWN"))),
        "VERDICT_CLASS": escape(str(VERDICT_CLASS.get(snapshot.get("verdict", ""), "degraded"))),
        "GENERATED_AT": escape(str(snapshot.get("generated_at_display", ""))),
        "GENERATED_AT_ISO": escape(str(snapshot.get("generated_at", ""))),
        "FAILING": escape(str(snapshot.get("failing_summary", ""))),
        # The fragments below are already escaped where they were built.
        "CHECKS": html.get("checks", ""),
        "ACTIVITY": html.get("activity", ""),
        "COUNTERS": html.get("counters", ""),
        "KILLSWITCHES": html.get("killswitches", ""),
        "LAST_SYNC": html.get("last_sync", ""),
        "FEED": html.get("feed", ""),
    }

    def _replace(match: "re.Match[str]") -> str:
        return values.get(match.group(1), "")

    return PLACEHOLDER_RE.sub(_replace, _template())
