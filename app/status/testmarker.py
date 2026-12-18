"""Marker for a test run, so the status page can tell test noise from a fault.

The live E2E deliberately drives failures — a deleted Zoho task, a 404, a
trash cascade. Those land in `sync_events` like any other failure, and the
status page would report a DEGRADED service for an hour after every test
run. The E2E records the window it ran in, and the page excludes failures
inside that window from the verdict while still counting and showing them.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

# The kv_store key holding the JSON window of the last test run.
KV_TEST_RUN_KEY = "test_run_last_window"

# How far before the window starts and after it ends a failure is still
# attributed to the run. The worker picks up the test's queued jobs a little
# after the test finished.
WINDOW_BEFORE = timedelta(seconds=30)
WINDOW_AFTER = timedelta(seconds=120)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


async def mark_test_run(session_factory, started_at: str | None = None) -> None:
    """Record that a test run has started (or finished)."""
    from app.zoho.token_manager import upsert_kv

    window = {"started_at": started_at or _now_iso()}
    async with session_factory() as session:
        await upsert_kv(session, KV_TEST_RUN_KEY, json.dumps(window))
        await session.commit()


async def close_test_run(session_factory, started_at: str) -> None:
    """Record that the test run has finished."""
    from app.zoho.token_manager import upsert_kv

    window = {"started_at": started_at, "finished_at": _now_iso()}
    async with session_factory() as session:
        await upsert_kv(session, KV_TEST_RUN_KEY, json.dumps(window))
        await session.commit()


def parse_window(raw: str | None) -> tuple[datetime, datetime] | None:
    """Read the stored window. Returns None when there is no usable window."""
    if not raw:
        return None
    try:
        data: Any = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    try:
        started = datetime.fromisoformat(str(data.get("started_at")))
    except (TypeError, ValueError):
        return None
    if started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    finished_raw = data.get("finished_at")
    if finished_raw:
        try:
            finished = datetime.fromisoformat(str(finished_raw))
            if finished.tzinfo is None:
                finished = finished.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            finished = started
    else:
        # A run that has not finished yet: treat it as still open.
        finished = datetime.now(timezone.utc)
    return started, finished


def is_test_induced(
    moment: datetime,
    window: tuple[datetime, datetime] | None,
) -> bool:
    """True when a failure at `moment` was caused by a test run."""
    if window is None:
        return False
    started, finished = window
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return (started - WINDOW_BEFORE) <= moment <= (finished + WINDOW_AFTER)
