"""Read-only data access for the status page.

Every function in this module reads. There is no INSERT, UPDATE or DELETE
anywhere in it — the status page must not be able to change a task, a sync
link, a sweep counter or a configuration value.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import re
from typing import Any

from sqlalchemy import func, select

from app.db.models import KVStore, SyncEvent, SyncState

# How many change records the feed shows.
FEED_LIMIT = 25

# The worker stamps its last run into kv_store under these keys. The values
# mirror app.worker.reconciler's KV_* constants — repeated here as plain
# strings so this module does not import the reconciler (which would trigger
# a settings validation error during test collection, the same reason
# app/health/router.py keeps its own copy).
KV_RECONCILER_LAST_RUN = "reconciler_last_run"
KV_ORPHAN_SWEEP_LAST_RUN = "orphan_sweep_last_run"
KV_NIRVANA_POLL_LAST_RUN = "nirvana_poll_sweep_last_run"

ACTIVITY_KEYS = (
    KV_RECONCILER_LAST_RUN,
    KV_ORPHAN_SWEEP_LAST_RUN,
    KV_NIRVANA_POLL_LAST_RUN,
)

# Sync events whose action marks a successful write. The worker writes
# action="sync" for a one-sided write and action="overwrite" when both
# sides diverged and Zoho won (app/worker/jobs.py). Both are syncs.
SYNC_ACTIONS = ("sync", "overwrite")

# Sync events whose action marks a failed attempt. The worker writes
# action="failed" (app/worker/jobs.py); app/health/router.py counts
# action="error", which the worker never writes — both are counted here so a
# failure is never invisible.
FAILURE_ACTIONS = ("failed", "error")

# How far back a failed attempt still counts against the verdict.
FAILURE_WINDOW_HOURS = 1


@dataclass(frozen=True)
class ChangeEntry:
    """One recorded change. Deliberately carries no task content."""

    action: str
    source: str
    zoho_task_id: str
    reason: str | None
    created_at: datetime


@dataclass(frozen=True)
class Counters:
    syncs_24h: int = 0
    errors_24h: int = 0
    echoes_suppressed_24h: int = 0
    linked_pairs: int = 0
    # Failures a test run caused on purpose — counted here, kept out of
    # errors_24h.
    test_errors_24h: int = 0


@dataclass(frozen=True)
class Activity:
    """When each background activity last ran, as recorded by the worker."""

    reconciler_last_run: datetime | None = None
    orphan_sweep_last_run: datetime | None = None
    nirvana_poll_last_run: datetime | None = None


def _parse_iso(value: str | None) -> datetime | None:
    """Parse a stored ISO timestamp. Returns None for missing/unparsable values."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _safe_error_summary(text: str) -> str:
    """Reduce an error string to a status-level summary.

    The failure detail recorded by the worker is an arbitrary exception
    string, and a Zoho error body can echo task content. The feed must not
    display task subjects, so only a status-code summary is kept:
    "204 Not Found" survives, everything else becomes "error".
    """
    first_line = text.strip().splitlines()[0] if text.strip() else ""
    head = first_line.split(" — ")[0].strip()
    if re.fullmatch(r"\d{3}\s+[A-Za-z][A-Za-z ]{0,40}", head):
        return head
    if re.fullmatch(r"\d{3}", head):
        return head
    return "error"


def _reason_from_detail(detail: Any) -> str | None:
    """Pull a short human reason out of a sync_events detail blob.

    The detail JSON holds ids, hashes and reasons — never task subjects.
    The one free-form field is the error string, which is reduced to a
    status summary for the same reason.
    """
    if not isinstance(detail, dict):
        return None
    reason = detail.get("reason")
    if isinstance(reason, str) and reason:
        return reason[:120]
    error = detail.get("error")
    if isinstance(error, str) and error:
        return _safe_error_summary(error)
    for key in ("direction", "new_hash"):
        value = detail.get(key)
        if isinstance(value, str) and value:
            return value[:120]
    return None


async def read_feed(session_factory, limit: int = FEED_LIMIT) -> list[ChangeEntry]:
    """The most recent recorded changes, newest first."""
    async with session_factory() as session:
        rows = (
            await session.execute(
                select(SyncEvent)
                .order_by(SyncEvent.created_at.desc())
                .limit(limit)
            )
        ).scalars().all()

    return [
        ChangeEntry(
            action=row.action,
            source=row.source,
            zoho_task_id=row.zoho_task_id,
            reason=_reason_from_detail(row.detail),
            created_at=row.created_at,
        )
        for row in rows
    ]


async def read_counters(session_factory, test_window=None) -> Counters:
    """24-hour counters plus the number of linked task pairs.

    Failures a test run caused on purpose are counted separately: they are
    real rows in the audit log, but they are not errors of the service, and
    a counter that says "5 errors" when the service is fine is exactly the
    kind of noise the page must not produce.
    """
    from app.status.testmarker import is_test_induced

    cutoff = datetime.now(timezone.utc) - timedelta(hours=24)

    async with session_factory() as session:
        syncs_24h = (
            await session.execute(
                select(func.count())
                .select_from(SyncEvent)
                .where(SyncEvent.action.in_(SYNC_ACTIONS), SyncEvent.created_at > cutoff)
            )
        ).scalar_one()

        failure_times = (
            await session.execute(
                select(SyncEvent.created_at)
                .where(
                    SyncEvent.action.in_(FAILURE_ACTIONS),
                    SyncEvent.created_at > cutoff,
                )
            )
        ).scalars().all()
        errors_24h = sum(1 for moment in failure_times if not is_test_induced(moment, test_window))

        echoes_24h = (
            await session.execute(
                select(func.count())
                .select_from(SyncEvent)
                .where(
                    SyncEvent.action == "echo_suppressed",
                    SyncEvent.created_at > cutoff,
                )
            )
        ).scalar_one()

        linked_pairs = (
            await session.execute(
                select(func.count()).select_from(SyncState)
            )
        ).scalar_one()

    return Counters(
        syncs_24h=syncs_24h,
        errors_24h=errors_24h,
        echoes_suppressed_24h=echoes_24h,
        linked_pairs=linked_pairs,
        test_errors_24h=len(failure_times) - errors_24h,
    )


async def read_failures_last_hour(session_factory) -> list[datetime]:
    """When each sync attempt failed in the last hour.

    The timestamps, not just a count: the page needs them to tell a real
    failure from one a test run caused on purpose.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(hours=FAILURE_WINDOW_HOURS)
    async with session_factory() as session:
        rows = (
            await session.execute(
                select(SyncEvent.created_at)
                .where(
                    SyncEvent.action.in_(FAILURE_ACTIONS),
                    SyncEvent.created_at > cutoff,
                )
                .order_by(SyncEvent.created_at.desc())
            )
        ).scalars().all()
    return list(rows)


async def read_test_window(session_factory) -> tuple[datetime, datetime] | None:
    """The window of the last test run, if one was recorded."""
    from app.status.testmarker import KV_TEST_RUN_KEY, parse_window

    async with session_factory() as session:
        raw = (
            await session.execute(
                select(KVStore.value).where(KVStore.key == KV_TEST_RUN_KEY)
            )
        ).scalar_one_or_none()
    return parse_window(raw)


async def read_last_sync(session_factory) -> ChangeEntry | None:
    """The most recent successful sync.

    A dedicated query, NOT the head of the change feed: an hour in which the
    orphan sweep emits a burst of rows can push every sync out of the feed's
    first 25 rows, and the page would then say "never" while syncs are
    happening.
    """
    async with session_factory() as session:
        row = (
            await session.execute(
                select(SyncEvent)
                .where(SyncEvent.action.in_(SYNC_ACTIONS))
                .order_by(SyncEvent.created_at.desc())
                .limit(1)
            )
        ).scalars().first()

    if row is None:
        return None
    return ChangeEntry(
        action=row.action,
        source=row.source,
        zoho_task_id=row.zoho_task_id,
        reason=_reason_from_detail(row.detail),
        created_at=row.created_at,
    )


async def read_activity(session_factory) -> Activity:
    """When each background activity last ran, from the worker's kv_store stamps."""
    async with session_factory() as session:
        rows = (
            await session.execute(
                select(KVStore.key, KVStore.value).where(KVStore.key.in_(ACTIVITY_KEYS))
            )
        ).all()

    values = {key: value for key, value in rows}
    return Activity(
        reconciler_last_run=_parse_iso(values.get(KV_RECONCILER_LAST_RUN)),
        orphan_sweep_last_run=_parse_iso(values.get(KV_ORPHAN_SWEEP_LAST_RUN)),
        nirvana_poll_last_run=_parse_iso(values.get(KV_NIRVANA_POLL_LAST_RUN)),
    )


async def read_queue_depth(redis) -> int:
    """The arq queue depth. O(1) — never iterates the result keys."""
    from arq.constants import default_queue_name

    return int(await redis.zcard(default_queue_name))
