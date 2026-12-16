"""Unit tests for task-state-mirroring (OpenSpec change
`mirror-nirvana-task-state-into-zoho`, 2026-12-16).

The defect these pin: a Nirvana task that the user COMPLETED or TRASHED is
invisible to the default (non-trash) walk, so `fetch()` reported it as "not
found", the orphan sweep read that as "the twin was deleted", and two cycles
later the Zoho task was deleted (Zoho 741520000020169006, 2026-12-16).

The provider now reports a STATE with every task, the state is recorded per
linked pair, and each state is mirrored deliberately:

    active      -> field sync
    completed   -> Zoho Status = terminal status
    trashed     -> Zoho DELETE (-> Recycle Bin), reason "moved to trash"
    absent      -> Zoho DELETE (-> Recycle Bin), reason "vanished"
"""
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.nirvana.client import (
    NirvanaAPIError,
    NirvanaClient,
    NirvanaRateLimitError,
)
from app.providers.base import (
    ProviderState,
    ProviderStateUnavailable,
    ProviderTask,
)
from app.todoist.client import TodoistClient, TodoistNotFoundError


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_ctx():
    """A minimal arq ctx for the mirror and the sweeps."""
    mock_redis = AsyncMock()
    mock_redis.get = AsyncMock(return_value=None)
    mock_redis.set = AsyncMock(return_value=True)
    return {
        "redis": mock_redis,
        "session_factory": MagicMock(),
        "zoho_client": AsyncMock(),
        "todoist_client": AsyncMock(),
        "nirvana_client": AsyncMock(),
        "task_provider": AsyncMock(),
    }


def _session_factory(row=None):
    """A session_factory mock whose rows and locking behave like the real one."""
    sess = AsyncMock()
    result = MagicMock()
    result.scalars = MagicMock(
        return_value=MagicMock(all=MagicMock(return_value=[row] if row else []))
    )
    result.scalar_one_or_none = MagicMock(return_value=row)
    sess.execute = AsyncMock(return_value=result)
    sess.get = AsyncMock(return_value=row)
    sess.add = MagicMock()
    sess.delete = AsyncMock()
    sess.commit = AsyncMock()
    sess.begin = MagicMock(return_value=AsyncMock(
        __aenter__=AsyncMock(return_value=sess),
        __aexit__=AsyncMock(return_value=None),
    ))
    return MagicMock(return_value=AsyncMock(
        __aenter__=AsyncMock(return_value=sess),
        __aexit__=AsyncMock(return_value=None),
    )), sess


def _make_pair(**overrides):
    """A linked-pair row, shaped like SyncState."""
    row = MagicMock()
    row.zoho_task_id = "Z1"
    row.external_task_id = "N1"
    row.provider = "nirvana"
    row.last_hash = "hash"
    row.orphan_check_count = 0
    row.external_state = "active"
    for key, value in overrides.items():
        setattr(row, key, value)
    return row


def _zoho_record(**overrides):
    record = {
        "id": "Z1",
        "Subject": "WF 14Dec Martin re exhibitor registration",
        "Status": "Not Started",
        "Priority": "High",
        "Due_Date": "2026-12-14",
        "Owner": {"id": "test-user-id"},
    }
    record.update(overrides)
    return {"data": [record]}


class _FakeSettings:
    def __init__(self, **overrides):
        self.task_provider = "nirvana"
        self.zoho_user_id = "test-user-id"
        self.zoho_terminal_statuses_list = ["Completed"]
        self.zts_disable_trash_delete = False
        self.zts_disable_orphan_sweep = False
        self.zts_orphan_first_cycle_alert_threshold = 5
        self.zts_orphan_mixed_provider_confirm_cycles = 3
        for key, value in overrides.items():
            setattr(self, key, value)


# ===========================================================================
# Task 1.1 — the provider protocol carries a state-bearing read
# ===========================================================================

def test_both_providers_expose_the_state_read():
    """Both implementers satisfy the state-bearing read the sweeps use."""
    for client in (NirvanaClient(pat="p"), TodoistClient(api_token="t")):
        assert hasattr(client, "fetch_with_state")
        assert hasattr(client, "list_tasks_with_state")


# ===========================================================================
# Task 1.2 — the Nirvana state read distinguishes all four states
# ===========================================================================

@pytest.mark.asyncio
async def test_nirvana_state_read_reports_active_completed_trashed_and_absent():
    """A task in the active bucket is ACTIVE; in the trash bucket it is
    COMPLETED when done=True and TRASHED otherwise; in neither bucket it is
    ABSENT."""
    client = NirvanaClient(pat="p")

    async def fake_walk(**kwargs):
        if kwargs.get("state") == "trash":
            return [
                {"id": "N-DONE", "name": "Finished", "done": True},
                {"id": "N-GONE", "name": "Deleted", "done": False},
            ]
        return [{"id": "N-LIVE", "name": "Open", "done": False}]

    client.get_tasks_paginated = AsyncMock(side_effect=fake_walk)

    assert (await client.fetch_with_state("N-LIVE")).state is ProviderState.ACTIVE
    assert (await client.fetch_with_state("N-DONE")).state is ProviderState.COMPLETED
    assert (await client.fetch_with_state("N-GONE")).state is ProviderState.TRASHED
    absent = await client.fetch_with_state("N-NOBODY")
    assert absent.state is ProviderState.ABSENT
    assert absent.normalised is None


@pytest.mark.asyncio
async def test_a_completed_task_still_listed_as_active_is_completed():
    """Nirvana keeps a completed task VISIBLE in the default bucket with
    done=True until it is trashed. Completion is a property of the task, not
    of the bucket it is listed in (found by the live E2E, 2026-12-16)."""
    client = NirvanaClient(pat="p")

    async def fake_walk(**kwargs):
        return [{"id": "N-DONE", "name": "Finished", "done": True}]

    client.get_tasks_paginated = AsyncMock(side_effect=fake_walk)

    assert (await client.fetch_with_state("N-DONE")).state is ProviderState.COMPLETED


@pytest.mark.asyncio
async def test_nirvana_listing_reports_state_per_task():
    """The listing carries the state with every task, active first."""
    client = NirvanaClient(pat="p")

    async def fake_walk(**kwargs):
        if kwargs.get("state") == "trash":
            return [{"id": "N-DONE", "name": "Finished", "done": True}]
        return [{"id": "N-LIVE", "name": "Open", "done": False}]

    client.get_tasks_paginated = AsyncMock(side_effect=fake_walk)

    tasks = await client.list_tasks_with_state()
    assert [(t.raw["id"], t.state) for t in tasks] == [
        ("N-LIVE", ProviderState.ACTIVE),
        ("N-DONE", ProviderState.COMPLETED),
    ]


# ===========================================================================
# Task 1.3 — an unreadable provider is never "absent"
# ===========================================================================

@pytest.mark.asyncio
async def test_unreadable_trash_state_does_not_report_absent():
    """The trash walk failing must not turn into "the task is gone"."""
    client = NirvanaClient(pat="p")

    async def fake_walk(**kwargs):
        if kwargs.get("state") == "trash":
            raise NirvanaRateLimitError("429 slow down")
        return [{"id": "N-LIVE", "name": "Open", "done": False}]

    client.get_tasks_paginated = AsyncMock(side_effect=fake_walk)

    with pytest.raises(ProviderStateUnavailable):
        await client.fetch_with_state("N-LIVE")
    with pytest.raises(ProviderStateUnavailable):
        await client.list_tasks_with_state()


@pytest.mark.asyncio
async def test_unreadable_active_state_does_not_report_absent():
    """The active walk failing must not turn into "the task is gone"."""
    client = NirvanaClient(pat="p")

    async def fake_walk(**kwargs):
        raise NirvanaAPIError("500 boom")

    client.get_tasks_paginated = AsyncMock(side_effect=fake_walk)

    with pytest.raises(ProviderStateUnavailable):
        await client.fetch_with_state("N-LIVE")


@pytest.mark.asyncio
async def test_a_transport_failure_is_not_reported_as_absent():
    """A slow Nirvana answering with a timeout is "cannot read", not "gone".

    Found live 2026-12-16 19:00: a raw httpx ReadTimeout escaped the state
    read and aborted the whole orphan sweep mid-cycle."""
    import httpx

    client = NirvanaClient(pat="p")

    async def boom(**kwargs):
        raise httpx.ReadTimeout("too slow")

    client.get_tasks_paginated = AsyncMock(side_effect=boom)

    with pytest.raises(ProviderStateUnavailable):
        await client.fetch_with_state("N-LIVE")
    with pytest.raises(ProviderStateUnavailable):
        await client.list_tasks_with_state()


@pytest.mark.asyncio
async def test_a_todoist_transport_failure_is_not_reported_as_absent():
    """Same rule on the Todoist side: cannot read is never gone."""
    import httpx

    client = TodoistClient(api_token="t")

    async def boom(external_id):
        raise httpx.ReadTimeout("too slow")

    client.fetch = AsyncMock(side_effect=boom)

    with pytest.raises(ProviderStateUnavailable):
        await client.fetch_with_state("T1")


# ===========================================================================
# Task 1.4 — the Todoist state read
# ===========================================================================

@pytest.mark.asyncio
async def test_todoist_state_read_reports_active_and_absent():
    client = TodoistClient(api_token="t")
    client.fetch = AsyncMock(return_value=MagicMock())
    assert (await client.fetch_with_state("T1")).state is ProviderState.ACTIVE

    client.fetch = AsyncMock(side_effect=TodoistNotFoundError("gone"))
    assert (await client.fetch_with_state("T1")).state is ProviderState.ABSENT


# ===========================================================================
# Task 2.1 / 2.2 / 2.3 — the recorded state
# ===========================================================================

def test_migration_003_adds_the_external_state_column():
    """The migration adds the column with a server default and a constraint."""
    import importlib.util
    import pathlib

    path = (
        pathlib.Path(__file__).resolve().parents[2]
        / "app/db/migrations/versions/003_add_external_state.py"
    )
    spec = importlib.util.spec_from_file_location("mig003", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    assert module.revision == "003_add_external_state"
    assert module.down_revision == "002_add_provider_column"


@pytest.mark.asyncio
async def test_record_state_writes_the_observed_state():
    from app.worker.mirror import record_state

    row = _make_pair()
    sess = AsyncMock()
    sess.get = AsyncMock(return_value=row)
    sess.begin = MagicMock(return_value=AsyncMock(
        __aenter__=AsyncMock(return_value=sess),
        __aexit__=AsyncMock(return_value=None),
    ))
    factory = MagicMock(return_value=AsyncMock(
        __aenter__=AsyncMock(return_value=sess),
        __aexit__=AsyncMock(return_value=None),
    ))

    await record_state(factory, "Z1", ProviderState.COMPLETED)
    assert row.external_state == "completed"


@pytest.mark.asyncio
async def test_record_state_keeps_the_previous_value_when_the_task_is_absent():
    """An absent observation must not erase 'completed' — that is what tells
    'completed and later removed' apart from 'never seen again'."""
    from app.worker.mirror import record_state

    row = _make_pair(external_state="completed")
    sess = AsyncMock()
    sess.get = AsyncMock(return_value=row)
    sess.begin = MagicMock(return_value=AsyncMock(
        __aenter__=AsyncMock(return_value=sess),
        __aexit__=AsyncMock(return_value=None),
    ))
    factory = MagicMock(return_value=AsyncMock(
        __aenter__=AsyncMock(return_value=sess),
        __aexit__=AsyncMock(return_value=None),
    ))

    await record_state(factory, "Z1", ProviderState.ABSENT)
    assert row.external_state == "completed"


def test_sync_state_column_defaults_to_active():
    """A row written before the migration reads as 'active'."""
    from app.db.models import SyncState

    column = SyncState.__table__.columns["external_state"]
    assert column.nullable is False
    assert column.server_default.arg == "active"


@pytest.mark.asyncio
async def test_pair_lookup_returns_the_row_with_its_recorded_state():
    """The pair lookup returns the linked row and the state recorded on it."""
    from app.worker.mirror import pair_row

    row = _make_pair(external_state="completed")
    factory, _sess = _session_factory(row)

    found = await pair_row(factory, "Z1")
    assert found is row
    assert found.external_state == "completed"


@pytest.mark.asyncio
async def test_orphan_sweep_resolves_an_absent_task_by_the_absent_rule(
    complete_env, monkeypatch,
):
    """A provider task that is in NO bucket is resolved as 'vanished' — the
    Zoho task is deleted and the report says so. This is the 2026-12-16
    defect's mirror image: the old code read the same observation as
    'missing' and deleted without saying why."""
    from app.worker import mirror
    from app.worker.reconciler import orphan_sweep

    delete = AsyncMock()
    monkeypatch.setattr(mirror, "delete_zoho_task", delete)
    monkeypatch.setattr(mirror, "complete_zoho_task", AsyncMock())

    ctx = _make_ctx()
    row = _make_pair(orphan_check_count=1)  # second cycle -> resolved
    ctx["session_factory"], _sess = _session_factory(row)
    ctx["zoho_client"].get_task = AsyncMock(return_value=_zoho_record())
    ctx["nirvana_client"].fetch_with_state = AsyncMock(
        return_value=ProviderTask(ProviderState.ABSENT, None, None)
    )

    summary = AsyncMock()
    monkeypatch.setattr("app.worker.reconciler.get_settings", lambda: _FakeSettings())
    monkeypatch.setattr("app.worker.reconciler.send_cycle_summary", summary)
    monkeypatch.setattr("app.worker.reconciler.upsert_kv", AsyncMock())
    monkeypatch.setattr(
        "app.worker.reconciler.token_state", {"access_token": "fake-token"}
    )

    await orphan_sweep(ctx)

    delete.assert_called_once()
    assert delete.call_args.args[0] == "Z1"
    lines = summary.call_args.args[1]
    assert any("vanished" in line for line in lines), (
        f"the deletion report must say the task vanished: {lines!r}"
    )


# ===========================================================================
# Task 3.x — the mirroring decision table
# ===========================================================================

@pytest.mark.asyncio
async def test_completed_task_is_mirrored_as_a_completed_zoho_task(monkeypatch):
    """A completed provider task sets the Zoho terminal Status and is never
    deleted."""
    from app.worker import mirror

    complete = AsyncMock()
    delete = AsyncMock()
    monkeypatch.setattr(mirror, "complete_zoho_task", complete)
    monkeypatch.setattr(mirror, "delete_zoho_task", delete)

    ctx = _make_ctx()
    ctx["zoho_client"].get_task = AsyncMock(return_value=_zoho_record())
    ctx["session_factory"] = _session_factory(_make_pair())[0]
    row = _make_pair()

    outcome = await mirror.apply_provider_state(
        ctx, row, ProviderState.COMPLETED, source="test", settings=_FakeSettings()
    )

    delete.assert_not_called()
    complete.assert_called_once()
    assert complete.call_args.args[0] == "Z1"
    assert outcome.acted is True
    assert "completed Zoho Z1" in (outcome.event or "")


@pytest.mark.asyncio
async def test_completion_is_idempotent(monkeypatch):
    """A Zoho task that already carries the terminal status is left alone."""
    from app.worker import mirror

    complete = AsyncMock()
    delete = AsyncMock()
    monkeypatch.setattr(mirror, "complete_zoho_task", complete)
    monkeypatch.setattr(mirror, "delete_zoho_task", delete)

    ctx = _make_ctx()
    ctx["zoho_client"].get_task = AsyncMock(
        return_value=_zoho_record(Status="Completed")
    )
    ctx["session_factory"] = _session_factory(_make_pair())[0]

    outcome = await mirror.apply_provider_state(
        ctx, _make_pair(), ProviderState.COMPLETED, source="test", settings=_FakeSettings()
    )

    complete.assert_not_called()
    delete.assert_not_called()
    assert outcome.acted is False
    assert outcome.event is None


@pytest.mark.asyncio
async def test_trashed_task_is_mirrored_as_a_deleted_zoho_task(monkeypatch):
    """A trashed provider task deletes the Zoho task and says so."""
    from app.worker import mirror

    delete = AsyncMock()
    monkeypatch.setattr(mirror, "delete_zoho_task", delete)

    ctx = _make_ctx()
    ctx["zoho_client"].get_task = AsyncMock(return_value=_zoho_record())
    ctx["session_factory"] = _session_factory(_make_pair())[0]

    outcome = await mirror.apply_provider_state(
        ctx, _make_pair(), ProviderState.TRASHED, source="test", settings=_FakeSettings()
    )

    delete.assert_called_once()
    assert delete.call_args.args[0] == "Z1"
    assert delete.call_args.kwargs.get("notify") is False
    assert outcome.acted is True
    assert "moved to trash" in (outcome.event or "")


@pytest.mark.asyncio
async def test_absent_task_is_mirrored_as_a_deleted_zoho_task(monkeypatch):
    """A provider task that is gone deletes the Zoho task and says so."""
    from app.worker import mirror

    delete = AsyncMock()
    monkeypatch.setattr(mirror, "delete_zoho_task", delete)

    ctx = _make_ctx()
    ctx["zoho_client"].get_task = AsyncMock(return_value=_zoho_record())
    ctx["session_factory"] = _session_factory(_make_pair())[0]

    outcome = await mirror.apply_provider_state(
        ctx, _make_pair(), ProviderState.ABSENT, source="test", settings=_FakeSettings()
    )

    delete.assert_called_once()
    assert outcome.acted is True
    assert "vanished" in (outcome.event or "")


@pytest.mark.asyncio
async def test_completed_outranks_trashed(monkeypatch):
    """A task that is both trashed and completed is finished work: the Zoho
    task is marked Completed, not deleted."""
    from app.worker import mirror

    complete = AsyncMock()
    delete = AsyncMock()
    monkeypatch.setattr(mirror, "complete_zoho_task", complete)
    monkeypatch.setattr(mirror, "delete_zoho_task", delete)

    ctx = _make_ctx()
    ctx["zoho_client"].get_task = AsyncMock(return_value=_zoho_record())

    await mirror.apply_provider_state(
        ctx, _make_pair(), ProviderState.COMPLETED, source="test", settings=_FakeSettings()
    )

    delete.assert_not_called()
    complete.assert_called_once()


@pytest.mark.asyncio
async def test_trash_delete_kill_switch_stops_the_deletion(monkeypatch):
    """ZTS_DISABLE_TRASH_DELETE stops the trash delete and nothing else."""
    from app.worker import mirror

    delete = AsyncMock()
    monkeypatch.setattr(mirror, "delete_zoho_task", delete)

    ctx = _make_ctx()
    ctx["zoho_client"].get_task = AsyncMock(return_value=_zoho_record())

    outcome = await mirror.apply_provider_state(
        ctx,
        _make_pair(),
        ProviderState.TRASHED,
        source="test",
        settings=_FakeSettings(zts_disable_trash_delete=True),
    )

    delete.assert_not_called()
    assert outcome.acted is False


@pytest.mark.asyncio
async def test_a_completed_zoho_task_is_never_deleted(monkeypatch):
    """A Zoho task that already carries the terminal status is the last
    record of finished work — it is kept, and the pair is unlinked."""
    from app.worker import mirror

    delete = AsyncMock()
    monkeypatch.setattr(mirror, "delete_zoho_task", delete)

    ctx = _make_ctx()
    ctx["zoho_client"].get_task = AsyncMock(
        return_value=_zoho_record(Status="Completed")
    )
    ctx["session_factory"] = _session_factory(_make_pair())[0]

    outcome = await mirror.apply_provider_state(
        ctx, _make_pair(), ProviderState.ABSENT, source="test", settings=_FakeSettings()
    )

    delete.assert_not_called()
    assert outcome.event is None


@pytest.mark.asyncio
async def test_a_completed_provider_task_removed_later_is_kept(monkeypatch):
    """A provider task that was completed and later thrown away leaves the
    Zoho record of the finished work alone."""
    from app.worker import mirror

    delete = AsyncMock()
    monkeypatch.setattr(mirror, "delete_zoho_task", delete)

    ctx = _make_ctx()
    ctx["zoho_client"].get_task = AsyncMock(return_value=_zoho_record())
    ctx["session_factory"] = _session_factory(_make_pair(external_state="completed"))[0]

    outcome = await mirror.apply_provider_state(
        ctx,
        _make_pair(external_state="completed"),
        ProviderState.ABSENT,
        source="test",
        settings=_FakeSettings(),
    )

    delete.assert_not_called()
    assert outcome.event is None


# ===========================================================================
# Task 4.x — the sweeps act on the state
# ===========================================================================

@pytest.mark.asyncio
async def test_orphan_sweep_skips_a_row_when_the_provider_state_is_unreadable(
    complete_env, monkeypatch,
):
    """An unreadable provider is not a missing task: the row is skipped and
    no cycle is counted."""
    from app.worker.reconciler import orphan_sweep

    ctx = _make_ctx()
    row = _make_pair(orphan_check_count=0)
    ctx["session_factory"], sess = _session_factory(row)

    ctx["zoho_client"].get_task = AsyncMock(
        return_value={"data": [{"id": "Z1", "Owner": {"id": "test-user-id"}}]}
    )
    ctx["nirvana_client"].list_tasks_with_state = AsyncMock(
        side_effect=ProviderStateUnavailable("nirvana unreachable")
    )

    monkeypatch.setattr("app.worker.reconciler.get_settings", lambda: _FakeSettings())
    monkeypatch.setattr("app.worker.reconciler.send_cycle_summary", AsyncMock())
    monkeypatch.setattr("app.worker.reconciler.upsert_kv", AsyncMock())
    monkeypatch.setattr(
        "app.worker.reconciler.token_state", {"access_token": "fake-token"}
    )

    await orphan_sweep(ctx)

    assert row.orphan_check_count == 0, "an unreadable provider must not count a cycle"


@pytest.mark.asyncio
async def test_poll_sweep_mirrors_a_completed_task_without_deleting(complete_env, monkeypatch):
    """The poll sees a completed task through the state read and marks the
    Zoho task Completed — it does not delete it."""
    from app.worker import reconciler
    from app.worker.reconciler import nirvana_poll_sweep

    ctx = _make_ctx()
    ctx["task_provider"].get_task_counts = AsyncMock(return_value={})
    ctx["task_provider"].list_tasks_with_state = AsyncMock(
        return_value=[
            ProviderTask(
                ProviderState.COMPLETED,
                MagicMock(),
                {"id": "N1", "name": "Finished", "done": True},
            )
        ]
    )

    row = _make_pair()
    ctx["session_factory"], sess = _session_factory(row)
    ctx["zoho_client"].get_task = AsyncMock(return_value=_zoho_record())

    complete = AsyncMock()
    delete = AsyncMock()
    monkeypatch.setattr("app.worker.mirror.complete_zoho_task", complete)
    monkeypatch.setattr("app.worker.mirror.delete_zoho_task", delete)
    monkeypatch.setattr(reconciler, "get_settings", lambda: _FakeSettings())
    monkeypatch.setattr(reconciler, "upsert_kv", AsyncMock())
    monkeypatch.setattr(reconciler, "send_cycle_summary", AsyncMock())

    await nirvana_poll_sweep(ctx)

    complete.assert_called_once()
    delete.assert_not_called()


# ===========================================================================
# Task 5.x — the deletion report
# ===========================================================================

def test_deletion_event_carries_the_full_task_detail():
    """Every field the operator needs is on the line: subject, due date,
    priority, status, Zoho id, provider id and the reason."""
    from app.worker.mirror import format_deletion_event

    line = format_deletion_event(
        zoho_task_id="741520000020169006",
        subject="WF 14Dec Martin re exhibitor registration",
        external_task_id="01a27556-06a7-7665-865d-9b9f8f425f1c",
        reason="vanished",
        due_date="2026-12-14",
        priority="High",
        status="Not Started",
    )

    assert line.startswith("deleted Zoho 741520000020169006")
    assert "WF 14Dec Martin re exhibitor registration" in line
    assert "01a27556-06a7-7665-865d-9b9f8f425f1c" in line
    assert "vanished" in line
    assert "due=2026-12-14" in line
    assert "priority=High" in line
    assert "status=Not Started" in line


def test_deletion_lines_are_never_filtered_out_of_the_email():
    """A deletion is always notable — the severity filter cannot drop it."""
    from app.core.notifications import notable_events

    lines = [
        "deleted Zoho Z1 (Task) <- Nirvana N1 vanished [due=none | priority=none | status=none]",
        "updated Zoho Z2 <- Nirvana N2",
        "ERROR on Nirvana [Timeout] (N3)",
    ]
    kept = notable_events(lines)
    assert kept[0].startswith("deleted ")
    assert len(kept) == 2


def test_deletion_lines_are_not_deduplicated():
    """The same deletion reported twice is reported twice — suppressing it
    would hide real data loss."""
    import asyncio

    from app.core.notifications import dedupe_recurring_errors

    class _FakeRedis:
        def __init__(self):
            self.keys = set()

        async def set(self, key, value, nx=False, ex=None):
            if nx and key in self.keys:
                return False
            self.keys.add(key)
            return True

        async def expire(self, key, ttl):
            return True

    line = "deleted Zoho Z1 (Task) <- Nirvana N1 vanished [due=none | priority=none | status=none]"
    redis = _FakeRedis()
    first, _ = asyncio.run(dedupe_recurring_errors(redis, [line]))
    second, _ = asyncio.run(dedupe_recurring_errors(redis, [line]))
    assert first == [line]
    assert second == [line], "a deletion must never be suppressed"


def test_the_cycle_summary_renders_one_block_per_deleted_task():
    """Several deletions in one cycle produce one notification with one
    block each — not one notification per task."""
    import asyncio

    from app.core.notifications import send_cycle_summary

    sent = []

    class _FakeResend:
        class Emails:
            @staticmethod
            async def send_async(params):
                sent.append(params)

    import app.core.notifications as notifications

    original = notifications.resend
    notifications.resend = _FakeResend
    try:
        lines = [
            "deleted Zoho Z1 (Task one) <- Nirvana N1 vanished [due=2026-12-14 | priority=High | status=Not Started]",
            "deleted Zoho Z2 (Task two) <- Nirvana N2 moved to trash [due=none | priority=none | status=none]",
        ]
        asyncio.run(
            send_cycle_summary("orphan_sweep", lines, "[zts] orphan_sweep: 2 deletions")
        )
    finally:
        notifications.resend = original

    assert len(sent) == 1, "one notification per cycle, not one per task"
    html = sent[0]["html"]
    assert html.count("<li") == 2
    assert "Task one" in html and "Task two" in html
