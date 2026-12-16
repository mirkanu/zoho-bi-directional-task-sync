"""Shared notification helpers.

Fire-and-forget email notifications via Resend (EDGE-6).
Centralised here so both todoist.writer and zoho.writer use the same
sender address and recipient without duplication.

Two notification shapes exist:
  * send_deletion_notification — one email per deleted row (legacy, used
    by the writer functions).
  * send_cycle_summary — ONE email per sweep cycle, carrying a table of
    every decision the cycle made. The batching half of Phase 10; added
    after the 2026-10-20 incident sent 76 individual deletion emails in
    five minutes.
  * notable_events — the severity filter applied to a cycle's lines BEFORE
    they reach send_cycle_summary. Only deletions, per-task errors and
    failed deletes are emailed; routine syncs (`updated`/`completed`) and
    first-cycle pre-alerts are log-only. This is what makes "any mail means
    something was deleted or broke" true — arming the 15-minute sweep
    crons on 2026-10-21 turned the unfiltered summary into ~48 emails/hour,
    which would have burned the Resend free daily quota.

Resend only. There is deliberately no Telegram path: the worker runs in a
container with no route to the host-level dashboard on port 4820, and
Telegram delivery from `send_cycle_summary` was explicitly dropped on
2026-10-21 (RESEARCH.md BLOCKER-3).
"""
from __future__ import annotations

from collections import Counter
from html import escape

import hashlib
import re

import httpx
import resend

from app.core.config import get_settings
from app.core.logging import get_logger

log = get_logger(__name__)

# Single recipient for every sync notification. Personal project, one
# human — a constant beats a second hardcoded literal in two functions.
NOTIFICATION_RECIPIENT = "manuelkuhs@gmail.com"

# A cycle summary is a digest, not a ledger. The 2026-10-20 incident
# produced 76 rows in one cycle; an unbounded table is its own hazard,
# and the full detail is in the logs and the sync_events table anyway.
CYCLE_SUMMARY_MAX_ROWS = 25

# Severity tiers for cycle-summary lines. A line reaches email only if it
# matches one of these prefixes; everything else stays in the structured
# log and the sync_events table. Added 2026-10-21 after arming the sweep
# crons turned the summary into a flood (~48 emails/hour) that would have
# burned the Resend free daily quota.
#
# Copy these strings VERBATIM from app/worker/reconciler.py — a typo here
# silently drops a deletion from the operator's inbox:
#   :508  ERROR on Nirvana [<Type>] "Title" (id)   (per-task poll failure)
#   :369  deleted Zoho ... moved to trash        (direction 6 trash walk)
#   :1074 deleted Nirvana ... missing           (orphan_sweep, Zoho gone)
#   :1102 deleted Zoho ... missing               (orphan_sweep, Nirvana gone)
#   :1087 FAILED to delete Nirvana ... [<Type>]  (delete attempt raised)
#   :1115 FAILED to delete Zoho ... [<Type>]     (delete attempt raised)
#
# Log-only tiers, deliberately excluded:
#   updated Zoho / completed Zoho  — routine sync
#   first-cycle candidate Zoho     — pre-alert; the two-cycle guarantee means
#                                      it either becomes a deletion (emailed)
#                                      or resets. Silence loses nothing.
#   unlinked Nirvana ... reassigned away — a reassignment drops the LINK and
#                                      keeps the user's task; nothing was lost,
#                                      so there is nothing to report.
#   sync_task action='failed' rows — out of scope; already in sync_events.
NOTABLE_EVENT_PREFIXES = (
    "deleted ",
    "ERROR on Nirvana ",
    "FAILED to delete ",
)

# Error lines are the only notable tier that can recur on their own: a task
# that fails in the poll walk fails again on the next cycle 15 minutes later,
# forever. Without suppression that is ~96 emails/day for one broken task.
ERROR_EVENT_PREFIXES = ("ERROR on Nirvana ", "FAILED to delete ")

# The exception class is carried in a bracketed slot at a FIXED position right
# after the known prefix, so it can be recovered without parsing the rest of
# the line. That matters because the rest of the line carries user-controlled
# Zoho Subject text, which may contain colons, brackets and parentheses —
# anything that made the type position ambiguous would break classification.
_ERROR_TYPE_RE = re.compile(
    r"^(?:ERROR on Nirvana |FAILED to delete \S+ \S+ )\[([^\]]+)\]"
)

# Transport-level failures (timeouts, connection resets) are transient: the
# poll skips that task and retries it on the next cycle, with no data loss and
# nothing for the operator to do. They were 16 of the 18 error emails in the
# 30 days to 2026-11-05 — pure noise.
#
# Derived from httpx itself rather than hand-listed, so it cannot drift from
# the library's taxonomy as httpx is upgraded.
TRANSIENT_ERROR_TYPES = frozenset(
    name
    for name in dir(httpx)
    if isinstance(getattr(httpx, name), type)
    and issubclass(getattr(httpx, name), httpx.TransportError)
)

# One transient failure is a blip and stays log-only. Several in the SAME cycle
# means Nirvana was unreachable, which IS worth an email — as a single
# aggregate line, never one line per task.
TRANSIENT_ERROR_EMAIL_THRESHOLD = 3

ERR_DEDUP_KEY_PREFIX = "zts:errdedup:"
# Suppression window for a recurring error, and the rolling cadence at which
# an ongoing failure resurfaces. The window is REFRESHED on each repeat hit,
# so a failure that keeps happening reports once per 24 hours rather than
# once per 15-minute cycle — and rather than never again.
ERR_DEDUP_TTL_SECONDS = 86400


def error_type(line: str) -> str | None:
    """The exception class named in an error line, or None if it has none."""
    match = _ERROR_TYPE_RE.match(line)
    return match.group(1) if match else None


def is_transient_error(line: str) -> bool:
    """True when the line reports a transport-level failure."""
    return error_type(line) in TRANSIENT_ERROR_TYPES


def error_signature(line: str) -> str:
    """The grouping key for deduplication.

    For a per-task error this is the exception CLASS, not the whole line:
    a timeout that hits twelve different tasks is one problem, not twelve, and
    keying on the class collapses them into a single notification. The
    suppressed COUNT carries the volume that the grouping throws away.

    For a failed delete it is the provider+id+class, because two different
    tasks failing to delete are two different problems.
    """
    etype = error_type(line)
    if etype is None:
        # No parseable class in the line. Fall back to the whole line so
        # distinct failures stay distinct instead of all collapsing into a
        # single bucket that would hide them.
        return line
    if line.startswith("FAILED to delete "):
        head, _, _msg = line.partition(": ")
        return f"{head}|{etype}"
    return etype


async def dedupe_recurring_errors(
    redis: "redis.asyncio.Redis",  # noqa: F821 - type only, not imported at runtime
    lines: list[str],
    ttl_seconds: int = ERR_DEDUP_TTL_SECONDS,
) -> tuple[list[str], int]:
    """Split `lines` into (report-now, suppressed-count).

    Error lines whose signature you have already been emailed about are held
    back; deletions and every other line pass through untouched — suppressing
    a deletion would hide real data loss.

    Uses SET NX EX so two cycles racing the same signature cannot both report
    it. On a repeat hit the window is refreshed, which makes the cadence
    "once per 24 hours" rather than "once, ever".
    """
    keep: list[str] = []
    suppressed = 0
    for line in lines:
        if not line.startswith(ERROR_EVENT_PREFIXES):
            keep.append(line)
            continue
        digest = hashlib.sha256(
            error_signature(line).encode("utf-8")
        ).hexdigest()[:16]
        key = f"{ERR_DEDUP_KEY_PREFIX}{digest}"
        # Returns True when the key did NOT exist — i.e. this is a new error.
        is_new = await redis.set(key, "1", nx=True, ex=ttl_seconds)
        if is_new:
            keep.append(line)
        else:
            suppressed += 1
            # Rolling window: an ongoing failure resurfaces once the window
            # has been silent for a full TTL.
            try:
                await redis.expire(key, ttl_seconds)
            except Exception:  # noqa: BLE001 - refresh is best-effort
                log.warning("err_dedup_refresh_failed", key=key)
    return keep, suppressed


def transient_summary(lines: list[str]) -> list[str]:
    """Collapse transient per-task failures into one aggregate line.

    Returns an empty list below TRANSIENT_ERROR_EMAIL_THRESHOLD — a single
    blip is log-only. Above it, one line reports how many tasks were
    unreachable and with what error, instead of one email per task.
    """
    transient = [l for l in lines if is_transient_error(l)]
    if len(transient) < TRANSIENT_ERROR_EMAIL_THRESHOLD:
        return []
    counts: Counter[str] = Counter(
        error_type(line) or "unknown" for line in transient
    )
    breakdown = ", ".join(
        f"{n}x {etype}" for etype, n in counts.most_common()
    )
    return [
        f"ERROR on Nirvana [transient] {len(transient)} task(s) unreachable "
        f"this cycle ({breakdown}) — retried automatically next cycle"
    ]


async def dedupe_recurring_errors_safe(
    redis: "redis.asyncio.Redis | None",  # noqa: F821 - type only
    lines: list[str],
    ttl_seconds: int = ERR_DEDUP_TTL_SECONDS,
) -> tuple[list[str], int]:
    """`dedupe_recurring_errors` that cannot raise.

    EDGE-6: a notification must never be the thing that breaks a sweep. The
    dedup call sits outside `send_cycle_summary`'s own try/except, so a
    Redis outage would otherwise raise inside the sweep's `finally` block.
    On failure this fails OPEN — every line is reported, exactly as it would
    have been before dedup existed. Failing closed would hide a deletion.
    """
    try:
        return await dedupe_recurring_errors(redis, lines, ttl_seconds)
    except Exception as exc:  # noqa: BLE001 - fail open by design
        log.warning("err_dedup_failed", error=str(exc))
        return list(lines), 0


def recurring_note(suppressed: int) -> str:
    """The line appended when a cycle reports new work but also has known
    failures it deliberately did not re-send."""
    if suppressed <= 0:
        return ""
    plural = "" if suppressed == 1 else "s"
    return (
        f"({suppressed} already-known error{plural} suppressed — "
        f"unchanged from a previous notification)"
    )


def notable_events(events: list[str]) -> list[str]:
    """Return the subset of `events` worth emailing, preserving order.

    Pure and side-effect free by design: the severity policy lives in one
    named place, `send_cycle_summary` stays dumb (it receives a list and
    applies only its empty/mute guards), and the call sites keep the FULL
    list for their structured logs.
    """
    return [e for e in events if e.startswith(NOTABLE_EVENT_PREFIXES)]


# Zoho task ids are 18-digit numerics and always appear in an event line
# immediately after the word "Zoho ". Extracted defensively: a line that does
# not match renders as plain text rather than raising, because a notification
# must never be the thing that breaks a sweep (EDGE-6).
_ZOHO_ID_RE = re.compile(r"\bZoho (\d{6,})")


def zoho_task_url(zoho_task_id: str) -> str | None:
    """Deep link to a Zoho CRM task, or None when the org id is unset.

    Reuses the same base as app/nirvana/description.py so a link in an email
    lands on exactly the URL the task's own description field carries.
    """
    settings = get_settings()
    if not settings.zoho_org_id or not zoho_task_id:
        return None
    return (
        f"https://crm.zoho.eu/crm/{settings.zoho_org_id}"
        f"/tab/Tasks/{zoho_task_id}"
    )


def summarise_events(channel: str, lines: list[str]) -> str:
    """Build an email subject a human can triage from the inbox list alone.

    Counting by category rather than lumping everything into "N event(s)" is
    the whole point: a subject reading "2 deletions, 1 error" tells you
    whether to worry before you open it.
    """
    deletions = sum(1 for e in lines if e.startswith("deleted "))
    errors = sum(
        1
        for e in lines
        if e.startswith(("ERROR on Nirvana ", "FAILED to delete "))
    )
    parts = []
    if deletions:
        parts.append(f"{deletions} deletion{'' if deletions == 1 else 's'}")
    if errors:
        parts.append(f"{errors} error{'' if errors == 1 else 's'}")
    if not parts:
        parts.append("no notable events")
    return f"[zts] {channel}: {', '.join(parts)}"


async def send_deletion_notification(subject: str, html: str) -> None:
    """Fire-and-forget Resend email. EDGE-6: failure logged, NOT re-raised."""
    try:
        settings = get_settings()
        if settings.zts_disable_notifications:
            log.info("notification_muted", fn="send_deletion_notification")
            return
        params: resend.Emails.SendParams = {
            "from": settings.resend_sender_email,
            "to": [NOTIFICATION_RECIPIENT],
            "subject": subject,
            "html": html,
        }
        await resend.Emails.send_async(params)
    except Exception as exc:
        log.error("resend_email_failed", error=str(exc))
        # Do NOT re-raise — EDGE-6.


def _render_cycle_summary_body(channel: str, rows: list[str]) -> str:
    """Render a cycle's events as a readable list with Zoho deep links.

    `rows` carry user-controlled Zoho Subject text, so the event text is
    html.escape'd BEFORE any link is appended — the link is built from the
    captured numeric id only, never from the surrounding user text. A row
    whose id does not parse renders as plain escaped text.

    A deletion renders as its own BLOCK: the operator reads these as the
    record of what was removed, so the line keeps its full detail (subject,
    due date, priority, status, both ids and the reason) and is set apart
    from the routine lines around it.
    """
    shown = rows[:CYCLE_SUMMARY_MAX_ROWS]
    overflow = len(rows) - len(shown)

    items: list[str] = []
    for row in shown:
        safe = escape(row)
        match = _ZOHO_ID_RE.search(row)
        if match:
            url = zoho_task_url(match.group(1))
            if url:
                safe += (
                    f' &nbsp;<a href="{escape(url)}" '
                    f'style="color:#2b6cb0">Open in Zoho &rarr;</a>'
                )
        if row.startswith("deleted "):
            items.append(
                '<li style="margin-bottom:10px;padding:8px 10px;'
                'background:#fff5f5;border-left:3px solid #c53030">'
                "<strong>Zoho task deleted</strong><br>"
                f"{safe}</li>"
            )
        else:
            items.append(f"<li>{safe}</li>")

    body = "\n".join(items)
    if overflow > 0:
        body += f"\n<li>…and {overflow} more</li>"

    return (
        f"<p><strong>Channel:</strong> <code>{escape(channel)}</code></p>"
        f"<p><strong>Events:</strong> {len(rows)}</p>"
        f"<ol>{body}</ol>"
    )


async def send_cycle_summary(channel: str, lines: list[str], subject: str) -> None:
    """ONE Resend email summarising an entire sweep cycle. EDGE-6: never raises.

    `channel` identifies the producing sweep ("orphan_sweep",
    "nirvana_poll_sweep"); it appears in the body and in the logs.
    `lines` is the caller's accumulated event list — passed in, never
    accumulated internally, because module-level mutable state breaks under
    arq's concurrent job model.

    An empty `lines` sends NOTHING: a clean cycle must stay silent, or the
    batching fix becomes its own noise source (an empty summary every 15
    minutes times two sweeps). It still emits one INFO log so the operator
    has a heartbeat that the cycle ran and had nothing to report.
    """
    try:
        if not lines:
            log.info("cycle_summary_empty", channel=channel)
            return

        settings = get_settings()
        if settings.zts_disable_notifications:
            log.info(
                "notification_muted",
                channel=channel,
                count=len(lines),
            )
            return
        params: resend.Emails.SendParams = {
            "from": settings.resend_sender_email,
            "to": [NOTIFICATION_RECIPIENT],
            "subject": subject,
            "html": _render_cycle_summary_body(channel, lines),
        }
        await resend.Emails.send_async(params)
        log.info("cycle_summary_sent", channel=channel, count=len(lines))
    except Exception as exc:
        log.error("cycle_summary_send_failed", channel=channel, error=str(exc))
        # Do NOT re-raise — EDGE-6. A failed summary must never abort a
        # sweep mid-cycle; the work is already done at this point.
