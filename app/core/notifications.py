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

Resend only. There is deliberately no Telegram path: the worker runs in a
container with no route to the host-level dashboard on port 4820, and
Telegram delivery from `send_cycle_summary` was explicitly dropped on
2026-10-21 (RESEARCH.md BLOCKER-3).
"""
from __future__ import annotations

from html import escape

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
    """Render a cycle's events as a markdown table inside a minimal HTML email.

    A preformatted block rather than an HTML <table> on purpose: these are
    read on a phone, and a 76-row wave is unreadable as a wrapped HTML
    table but legible as monospaced rows. `rows` carry user-controlled Zoho
    Subject text, so everything interpolated here is html.escape'd.
    """
    shown = rows[:CYCLE_SUMMARY_MAX_ROWS]
    overflow = len(rows) - len(shown)

    md_lines = ["| # | Event |", "| --- | --- |"]
    for idx, row in enumerate(shown, start=1):
        md_lines.append(f"| {idx} | {row} |")
    if overflow > 0:
        md_lines.append(f"| … | …and {overflow} more |")

    table = "\n".join(md_lines)
    return (
        f"<p><strong>Channel:</strong> <code>{escape(channel)}</code></p>"
        f"<p><strong>Events:</strong> {len(rows)}</p>"
        f"<pre>{escape(table)}</pre>"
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
