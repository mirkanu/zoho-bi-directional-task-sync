"""Unit tests for the status page data layer and health checks.

Covers: read-only queries, 24h counters, activity stamps, freshness
windows, the LIVE/DEGRADED/DOWN verdict, the Zoho probe classification,
and the kill-switch labels.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.status import data as status_data
from app.status.checks import (
    DOWN,
    DEGRADED,
    LIVE,
    Check,
    activity_checks,
    failures_check,
    is_stale,
    kill_switches_from_settings,
    queue_check,
    verdict_for,
    zoho_check,
)
from app.status.probe import PROBE_FAILED, PROBE_OK, PROBE_UNKNOWN, probe_zoho


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_session_factory(rows=None, scalars=None):
    """A session_factory whose execute() calls return queued results.

    Rows (a list) are returned by .scalars().all() and .all(); scalars are
    returned by .scalar_one(). Any call beyond the queue returns a default
    empty result.
    """
    sess = AsyncMock()
    queue = list(scalars or [])
    if rows is not None:
        queue.insert(0, rows)

    def _make_result(value):
        r = MagicMock()
        if isinstance(value, list):
            scalars_result = MagicMock()
            scalars_result.all = MagicMock(return_value=value)
            scalars_result.first = MagicMock(return_value=value[0] if value else None)
            r.scalars = MagicMock(return_value=scalars_result)
            r.all = MagicMock(return_value=value)
            r.first = MagicMock(return_value=value[0] if value else None)
            r.scalar_one = MagicMock(return_value=0)
            r.scalar_one_or_none = MagicMock(return_value=None)
        else:
            scalars_result = MagicMock()
            scalars_result.all = MagicMock(return_value=[])
            scalars_result.first = MagicMock(return_value=None)
            r.scalars = MagicMock(return_value=scalars_result)
            r.all = MagicMock(return_value=[])
            r.first = MagicMock(return_value=None)
            r.scalar_one = MagicMock(return_value=value)
            r.scalar_one_or_none = MagicMock(return_value=value)
        return r

    default = _make_result(0)

    async def _execute(*args, **kwargs):
        if queue:
            return _make_result(queue.pop(0))
        return default

    sess.execute = AsyncMock(side_effect=_execute)
    ctx = AsyncMock(
        __aenter__=AsyncMock(return_value=sess),
        __aexit__=AsyncMock(return_value=None),
    )
    return MagicMock(return_value=ctx)


def _make_redis_mock(depth: int = 0):
    mock = AsyncMock()
    mock.zcard = AsyncMock(return_value=depth)
    return mock


def _event(action="sync", source="worker", zid="741520000020169006", detail=None,
           created_at=None):
    row = MagicMock()
    row.action = action
    row.source = source
    row.zoho_task_id = zid
    row.detail = detail
    row.created_at = created_at or datetime.now(timezone.utc)
    return row


# ---------------------------------------------------------------------------
# 1.1 / 1.2 — read-only data access
# ---------------------------------------------------------------------------

class TestDataLayer:
    async def test_read_feed_returns_newest_first_with_reason(self):
        rows = [
            _event(action="sync", source="worker", detail={"direction": "zoho_to_external"}),
            _event(action="orphan", source="reconciler", detail={"reason": "vanished"}),
        ]
        factory = _make_session_factory(rows=rows)
        feed = await status_data.read_feed(factory)

        assert [e.action for e in feed] == ["sync", "orphan"]
        assert feed[0].reason == "zoho_to_external"
        assert feed[1].reason == "vanished"
        assert feed[0].zoho_task_id == "741520000020169006"

    async def test_read_feed_carries_no_task_subject(self):
        """The feed must not surface task content — only ids, actions, reasons."""
        row = _event(detail={"reason": "vanished", "external_task_id": "abc"})
        feed = await status_data.read_feed(_make_session_factory(rows=[row]))
        assert not hasattr(feed[0], "subject")
        assert not hasattr(feed[0], "description")
        assert feed[0].reason == "vanished"

    async def test_error_detail_is_reduced_to_a_status_summary(self):
        """A raw error string can echo task content — it must not be shown."""
        row = _event(
            action="failed",
            detail={"error": '400 — GET /Tasks/741520000020169006: {"Subject":"Call the bank"}'},
        )
        feed = await status_data.read_feed(_make_session_factory(rows=[row]))
        assert feed[0].reason == "400"
        assert "Call the bank" not in feed[0].reason

    async def test_error_detail_keeps_a_status_phrase(self):
        row = _event(action="failed", detail={"error": "204 Not Found — GET /Tasks/123"})
        feed = await status_data.read_feed(_make_session_factory(rows=[row]))
        assert feed[0].reason == "204 Not Found"

    async def test_arbitrary_error_text_becomes_generic(self):
        row = _event(action="failed", detail={"error": 'Subject "Call the bank" is invalid'})
        feed = await status_data.read_feed(_make_session_factory(rows=[row]))
        assert feed[0].reason == "error"
        assert "Call the bank" not in feed[0].reason

    async def test_read_counters_reads_four_values(self):
        now = datetime.now(timezone.utc)
        failures = [now - timedelta(minutes=5), now - timedelta(minutes=9)]
        factory = _make_session_factory(scalars=[10, failures, 3, 82])
        counters = await status_data.read_counters(factory)
        assert counters.syncs_24h == 10
        assert counters.errors_24h == 2
        assert counters.echoes_suppressed_24h == 3
        assert counters.linked_pairs == 82
        assert counters.test_errors_24h == 0

    async def test_test_driven_failures_are_not_counted_as_errors(self):
        """A test run's failures are counted apart, not as service errors."""
        now = datetime.now(timezone.utc)
        window = (now - timedelta(minutes=10), now - timedelta(minutes=5))
        failures = [now - timedelta(minutes=7), now - timedelta(minutes=1)]
        factory = _make_session_factory(scalars=[10, failures, 3, 82])
        counters = await status_data.read_counters(factory, window)
        assert counters.errors_24h == 1
        assert counters.test_errors_24h == 1

    async def test_read_activity_parses_stamps(self):
        stamp = datetime.now(timezone.utc).isoformat()
        factory = _make_session_factory(
            rows=[("reconciler_last_run", stamp), ("orphan_sweep_last_run", stamp)]
        )
        activity = await status_data.read_activity(factory)
        assert activity.reconciler_last_run is not None
        assert activity.orphan_sweep_last_run is not None
        assert activity.nirvana_poll_last_run is None

    async def test_read_activity_ignores_unparsable_stamp(self):
        factory = _make_session_factory(rows=[("reconciler_last_run", "not-a-date")])
        activity = await status_data.read_activity(factory)
        assert activity.reconciler_last_run is None

    async def test_read_queue_depth_uses_zcard(self):
        depth = await status_data.read_queue_depth(_make_redis_mock(7))
        assert depth == 7

    async def test_data_layer_issues_no_writes(self):
        """The whole data layer must be read-only."""
        from sqlalchemy.sql import Select

        factory = _make_session_factory(rows=[], scalars=[0, 0, 0, 0])
        sess = factory.return_value.__aenter__.return_value
        await status_data.read_feed(factory)
        await status_data.read_counters(factory)
        await status_data.read_activity(factory)
        await status_data.read_failures_last_hour(factory)
        await status_data.read_last_sync(factory)
        assert sess.execute.await_count >= 1
        for call in sess.execute.await_args_list:
            stmt = call.args[0]
            # Every statement must be a SELECT — not an insert, update or
            # delete. Asserting the type is exact; grepping the SQL text for
            # "update" would trip over a column named updated_at.
            assert isinstance(stmt, Select)

    async def test_read_last_sync_is_a_dedicated_query(self):
        """The last sync must not be inferred from the head of the feed."""
        row = _event(action="sync", source="worker")
        factory = _make_session_factory(rows=[row])
        entry = await status_data.read_last_sync(factory)
        assert entry is not None
        assert entry.action == "sync"
        assert entry.source == "worker"

    async def test_read_last_sync_returns_none_without_a_sync(self):
        factory = _make_session_factory(rows=[])
        assert await status_data.read_last_sync(factory) is None

    async def test_read_last_sync_counts_an_overwrite_as_a_sync(self):
        row = _event(action="overwrite", source="worker")
        factory = _make_session_factory(rows=[row])
        entry = await status_data.read_last_sync(factory)
        assert entry is not None
        assert entry.action == "overwrite"


# ---------------------------------------------------------------------------
# 2.1 — verdict
# ---------------------------------------------------------------------------

class TestVerdict:
    def test_all_checks_pass_is_live(self):
        checks = [Check("a", True, "ok"), Check("b", True, "ok")]
        assert verdict_for(checks) == LIVE

    def test_one_failing_check_is_degraded(self):
        checks = [Check("a", True, "ok"), Check("b", False, "nope")]
        assert verdict_for(checks) == DEGRADED

    def test_fatal_failure_is_down(self):
        checks = [Check("database", False, "unreachable", fatal=True)]
        assert verdict_for(checks) == DOWN

    def test_queue_check_flags_a_backlog(self):
        assert queue_check(0).ok is True
        assert queue_check(51).ok is False
        assert "backlog" in queue_check(51).detail

    def test_failures_check_flags_recent_failures(self):
        now = datetime.now(timezone.utc)
        failures = [now - timedelta(minutes=5), now - timedelta(minutes=9)]
        check = failures_check(failures)
        assert check.ok is False
        assert "2 failed" in check.detail

    def test_failures_check_passes_when_there_are_none(self):
        assert failures_check([]).ok is True

    def test_failures_inside_a_test_window_do_not_degrade_the_service(self):
        """The live E2E drives failures on purpose — they are not a fault."""
        from app.status.testmarker import mark_test_run

        now = datetime.now(timezone.utc)
        window = (now - timedelta(minutes=5), now - timedelta(minutes=1))
        failures = [now - timedelta(minutes=3)]
        check = failures_check(failures, window)
        assert check.ok is True
        assert "test run" in check.detail

    def test_a_real_failure_next_to_a_test_run_still_degrades(self):
        now = datetime.now(timezone.utc)
        window = (now - timedelta(minutes=5), now - timedelta(minutes=1))
        failures = [now - timedelta(minutes=3), now - timedelta(minutes=30)]
        check = failures_check(failures, window)
        assert check.ok is False
        assert "1 failed" in check.detail
        assert "test run" in check.detail


# ---------------------------------------------------------------------------
# 2.3 — freshness
# ---------------------------------------------------------------------------

class TestFreshness:
    def test_fresh_stamp_is_not_stale(self):
        now = datetime.now(timezone.utc)
        assert is_stale(now, 15, now) is False

    def test_one_missed_run_is_tolerated(self):
        now = datetime.now(timezone.utc)
        assert is_stale(now - timedelta(minutes=25), 15, now) is False

    def test_two_missed_runs_are_stale(self):
        now = datetime.now(timezone.utc)
        assert is_stale(now - timedelta(minutes=40), 15, now) is True

    def test_missing_stamp_is_stale(self):
        assert is_stale(None, 15) is True

    def test_activity_checks_use_each_cadence(self):
        now = datetime.now(timezone.utc)
        activity = status_data.Activity(
            reconciler_last_run=now - timedelta(minutes=5),
            nirvana_poll_last_run=now - timedelta(minutes=5),
            orphan_sweep_last_run=now - timedelta(minutes=150),
        )
        checks = activity_checks(activity, now)
        by_name = {c.name: c for c in checks}
        assert by_name["reconciler sweep"].ok is True
        assert by_name["nirvana poll sweep"].ok is True
        # The orphan sweep runs hourly, so 150 minutes is past twice its cadence.
        assert by_name["orphan sweep"].ok is False
        assert "stale" in by_name["orphan sweep"].detail


# ---------------------------------------------------------------------------
# 2.2 — the Zoho probe
# ---------------------------------------------------------------------------

class TestProbe:
    @pytest.fixture(autouse=True)
    def _clear_probe_cache(self):
        import app.status.probe as probe_module

        probe_module._cache = None
        yield
        probe_module._cache = None

    async def test_probe_ok_when_zoho_answers(self, monkeypatch):
        from app.zoho import state

        monkeypatch.setitem(state.token_state, "access_token", "tok")
        monkeypatch.setattr(
            "app.status.probe.ZohoClient.fetch_task_sample",
            AsyncMock(return_value=[{"id": "1"}]),
        )
        result = await probe_zoho()
        assert result.state == PROBE_OK
        assert result.ok is True

    async def test_probe_failed_when_zoho_errors(self, monkeypatch):
        from app.zoho import state

        monkeypatch.setitem(state.token_state, "access_token", "tok")

        async def _boom(self, limit=1):
            raise RuntimeError("boom")

        monkeypatch.setattr("app.status.probe.ZohoClient.fetch_task_sample", _boom)
        result = await probe_zoho()
        assert result.state == PROBE_FAILED
        assert result.ok is False

    async def test_probe_detail_carries_no_error_text(self, monkeypatch):
        """A Zoho error body can echo task content — only the class shows."""
        from app.zoho import state

        monkeypatch.setitem(state.token_state, "access_token", "tok")

        async def _boom(self, limit=1):
            raise RuntimeError('Subject "Call the bank" is invalid')

        monkeypatch.setattr("app.status.probe.ZohoClient.fetch_task_sample", _boom)
        result = await probe_zoho()
        assert result.detail == "RuntimeError"
        assert "Call the bank" not in result.detail

    async def test_probe_result_is_cached_briefly(self, monkeypatch):
        """An open tab polls every 30s — the probe must not hit Zoho each time."""
        from app.zoho import state

        monkeypatch.setitem(state.token_state, "access_token", "tok")
        calls = []

        async def _counting(self, limit=1):
            calls.append(1)
            return [{"id": "1"}]

        monkeypatch.setattr("app.status.probe.ZohoClient.fetch_task_sample", _counting)
        await probe_zoho()
        await probe_zoho()
        assert len(calls) == 1

    async def test_probe_uses_the_shared_token_when_one_is_available(self, monkeypatch):
        """The probe must ask with the token the sync actually uses."""
        from app.zoho import state

        state.token_state.clear()
        monkeypatch.setattr(
            "app.zoho.token_manager.load_shared_token",
            AsyncMock(return_value="shared-token"),
        )
        captured = {}

        async def _capture(self, limit=1):
            captured["token"] = self.access_token
            return [{"id": "1"}]

        monkeypatch.setattr("app.status.probe.ZohoClient.fetch_task_sample", _capture)
        result = await probe_zoho(session_factory=MagicMock())
        assert result.state == PROBE_OK
        assert captured["token"] == "shared-token"

    async def test_probe_unknown_without_a_token(self, monkeypatch):
        from app.zoho import state

        state.token_state.clear()
        result = await probe_zoho()
        assert result.state == PROBE_UNKNOWN
        # Unknown is not a failure — a token blip is not an outage.
        assert result.ok is True

    def test_zoho_check_maps_states(self):
        assert zoho_check(PROBE_OK).ok is True
        assert zoho_check(PROBE_UNKNOWN).ok is True
        assert zoho_check(PROBE_FAILED).ok is False


# ---------------------------------------------------------------------------
# 2.4 — kill switches
# ---------------------------------------------------------------------------

class TestKillSwitches:
    def test_armed_switches_read_as_armed(self):
        settings = MagicMock(
            zts_disable_orphan_sweep=False,
            zts_disable_trash_delete=False,
            zts_disable_notifications=False,
        )
        view = kill_switches_from_settings(settings)
        assert view.deletes_armed is True
        assert view.deletes_label == "armed"
        assert view.notifications_label == "on"

    def test_disarmed_switches_read_as_disarmed(self):
        settings = MagicMock(
            zts_disable_orphan_sweep=True,
            zts_disable_trash_delete=True,
            zts_disable_notifications=True,
        )
        view = kill_switches_from_settings(settings)
        assert view.deletes_armed is False
        assert view.deletes_label == "disarmed"
        assert view.notifications_label == "muted"

    def test_one_armed_deletion_path_reads_as_partly_armed(self):
        """The orphan sweep and the trash delete are separate switches."""
        settings = MagicMock(
            zts_disable_orphan_sweep=False,
            zts_disable_trash_delete=True,
            zts_disable_notifications=False,
        )
        view = kill_switches_from_settings(settings)
        assert view.deletes_armed is False
        assert view.deletes_label == "partly armed"

    def test_view_serialises_for_the_page(self):
        settings = MagicMock(
            zts_disable_orphan_sweep=False,
            zts_disable_trash_delete=False,
            zts_disable_notifications=False,
        )
        as_dict = kill_switches_from_settings(settings).as_dict()
        assert as_dict["deletes"] == "armed"
        assert as_dict["notifications"] == "on"
