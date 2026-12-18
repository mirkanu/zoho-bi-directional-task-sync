"""Read-only data access for the status page.

Every function in this module reads. There is no INSERT, UPDATE or DELETE
anywhere in it — the status page must not be able to change a task, a sync
link, a sweep counter or a configuration value.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import re
from typing import Any, Sequence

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

# Sync events whose action marks a failed attempt. The worker writes
# action="failed" (app/worker/jobs.py); app/health/router.py counts
# action="error", which the worker never writes — both are counted here so a
# failure is never invisible.
FAILURE_ACTIONS = ("failed", "error")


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


@dataclass(frozen=True)
class Activity:
    """When each background activity last ran, as recorded by the worker."""

    reconciler_last_run: datetime | None = None
    orphan_sweep_last_run: datetime | None = None
    nirvana_poll_last_run: datetime | None = None


@dataclass(frozen=True)
class StatusData:
    counters: Counters = field(default_factory=Counters)
    activity: Activity = field(default_factory=Activity)
    feed: list[ChangeEntry] = field(default_factory=list)
    queue_depth: int = 0
    failures_last_hour: int = 0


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


async def read_counters(session_factory) -> Counters:
    """24-hour counters plus the number of linked task pairs."""
    cutoff = datetime.now(timezone.utc) - timedelta(hours=24)

    async with session_factory() as session:
        syncs_24h = (
            await session.execute(
                select(func.count())
                .select_from(SyncEvent)
                .where(SyncEvent.action == "sync", SyncEvent.created_at > cutoff)
            )
        ).scalar_one()

        errors_24h = (
            await session.execute(
                select(func.count())
                .select_from(SyncEvent)
                .where(
                    SyncEvent.action.in_(FAILURE_ACTIONS),
                    SyncEvent.created_at > cutoff,
                )
            )
        ).scalar_one()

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
    )


async def read_failures_last_hour(session_factory) -> int:
    """How many sync attempts failed in the last hour."""
    cutoff = datetime.now(timezone.utc) - timedelta(hours=1)
    async with session_factory() as session:
        return (
            await session.execute(
                select(func.count())
                .select_from(SyncEvent)
                .where(
                    SyncEvent.action.in_(FAILURE_ACTIONS),
                    SyncEvent.created_at > cutoff,
                )
            )
        ).scalar_one()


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


async def collect(session_factory, redis) -> StatusData:
    """Gather everything the page renders, from the database and the queue."""
    feed = await read_feed(session_factory)
    counters = await read_counters(session_factory)
    activity = await read_activity(session_factory)
    failures = await read_failures_last_hour(session_factory)
    queue_depth = await read_queue_depth(redis)

    return StatusData(
        counters=counters,
        activity=activity,
        feed=feed,
        queue_depth=queue_depth,
        failures_last_hour=failures,
    )


def latest_sync(feed: Sequence[ChangeEntry]) -> ChangeEntry | None:
    """The most recent successful sync in the feed, if there is one."""
    for entry in feed:
        if entry.action == "sync":
            return entry
    return None
