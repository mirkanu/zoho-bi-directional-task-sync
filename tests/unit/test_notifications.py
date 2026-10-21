"""Unit tests for app.core.notifications — sender externalisation (NOTIF-1, NOTIF-2)
and cycle-summary batching (10-04, SC-4)."""
import pytest
from unittest.mock import AsyncMock, MagicMock, patch


@pytest.fixture
def _clear_settings_cache():
    from app.core.config import get_settings
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_default_sender_is_resend_dev_placeholder(complete_env, _clear_settings_cache):
    from app.core.notifications import send_deletion_notification
    with patch("app.core.notifications.resend.Emails.send_async", new_callable=AsyncMock) as mock_send:
        await send_deletion_notification("subj", "<p>body</p>")
    mock_send.assert_awaited_once()
    sent_params = mock_send.await_args.args[0]
    assert sent_params["from"] == "sync-alerts@resend.dev"
    assert sent_params["to"] == ["manuelkuhs@gmail.com"]


@pytest.mark.asyncio
async def test_sender_overridden_by_env_var(complete_env, monkeypatch, _clear_settings_cache):
    monkeypatch.setenv("RESEND_SENDER_EMAIL", "sync-alerts@mail.gsdlabs.dev")
    from app.core.config import get_settings
    get_settings.cache_clear()  # force re-read of env after setenv
    from app.core.notifications import send_deletion_notification
    with patch("app.core.notifications.resend.Emails.send_async", new_callable=AsyncMock) as mock_send:
        await send_deletion_notification("subj", "<p>body</p>")
    sent_params = mock_send.await_args.args[0]
    assert sent_params["from"] == "sync-alerts@mail.gsdlabs.dev"


@pytest.mark.asyncio
async def test_send_failure_does_not_raise(complete_env, _clear_settings_cache):
    """EDGE-6: Resend exceptions must be swallowed."""
    from app.core.notifications import send_deletion_notification
    with patch(
        "app.core.notifications.resend.Emails.send_async",
        new_callable=AsyncMock,
        side_effect=RuntimeError("resend down"),
    ):
        # Must not raise
        await send_deletion_notification("subj", "<p>body</p>")


@pytest.mark.asyncio
async def test_cycle_summary_empty_lines_sends_nothing(complete_env, _clear_settings_cache, monkeypatch):
    """A clean cycle must stay silent — an empty summary every 15 minutes
    would be a new noise source. It still logs a heartbeat."""
    from app.core.notifications import send_cycle_summary

    mock_log = MagicMock()
    monkeypatch.setattr("app.core.notifications.log", mock_log)

    with patch("app.core.notifications.resend.Emails.send_async", new_callable=AsyncMock) as mock_send:
        await send_cycle_summary("orphan_sweep", [], "[zts] orphan_sweep: 0 events")

    mock_send.assert_not_awaited()
    logged = [c.args[0] for c in mock_log.info.call_args_list]
    assert "cycle_summary_empty" in logged
    assert "cycle_summary_sent" not in logged


@pytest.mark.asyncio
async def test_cycle_summary_populated_sends_exactly_one_email(complete_env, _clear_settings_cache):
    """The whole point: N events in, exactly ONE email out."""
    from app.core.notifications import send_cycle_summary

    rows = [f"deleted Zoho 1000{i} <- Nirvana N{i} moved to trash" for i in range(76)]

    with patch("app.core.notifications.resend.Emails.send_async", new_callable=AsyncMock) as mock_send:
        await send_cycle_summary("orphan_sweep", rows, "[zts] orphan_sweep: 76 events")

    mock_send.assert_awaited_once()
    params = mock_send.await_args.args[0]
    assert params["to"] == ["manuelkuhs@gmail.com"]
    assert params["subject"] == "[zts] orphan_sweep: 76 events"
    assert "orphan_sweep" in params["html"]


@pytest.mark.asyncio
async def test_cycle_summary_caps_rows_and_reports_overflow(complete_env, _clear_settings_cache):
    """76 rows in, 25 table rows out, plus an explicit '…and N more' row.
    Silent truncation would hide half the cycle from the operator."""
    from app.core.notifications import send_cycle_summary

    rows = [f"event number {i:02d}" for i in range(76)]
    with patch("app.core.notifications.resend.Emails.send_async", new_callable=AsyncMock) as mock_send:
        await send_cycle_summary("orphan_sweep", rows, "[zts] orphan_sweep: 76 events")

    html = mock_send.await_args.args[0]["html"]
    assert "event number 00" in html
    assert "event number 24" in html       # the 25th row, index 24
    assert "event number 25" not in html   # the 26th is dropped
    assert "…and 51 more" in html
    assert "76" in html                    # the true total is still stated


@pytest.mark.asyncio
async def test_cycle_summary_failure_is_swallowed(complete_env, _clear_settings_cache, monkeypatch):
    """EDGE-6: a Resend outage must not propagate — the sweep already did
    its work by the time this runs, and an exception would abort the cycle."""
    from app.core.notifications import send_cycle_summary

    mock_log = MagicMock()
    monkeypatch.setattr("app.core.notifications.log", mock_log)

    with patch(
        "app.core.notifications.resend.Emails.send_async",
        new_callable=AsyncMock,
        side_effect=RuntimeError("resend down"),
    ):
        # Must not raise.
        await send_cycle_summary("nirvana_poll_sweep", ["updated Zoho Z1"], "[zts] poll: 1 event")

    logged_errors = [c.args[0] for c in mock_log.error.call_args_list]
    assert "cycle_summary_send_failed" in logged_errors


@pytest.mark.asyncio
async def test_cycle_summary_escapes_row_content(complete_env, _clear_settings_cache):
    """Rows carry Zoho Subject text, which is user-controlled. Unescaped,
    a task literally named '<b>x</b> & <script>' corrupts the email body
    (and, in any future template context, opens an injection hole)."""
    from app.core.notifications import send_cycle_summary

    rows = ["deleted Zoho 1 <- Nirvana N1 <b>bold</b> & <script>alert(1)</script>"]
    with patch("app.core.notifications.resend.Emails.send_async", new_callable=AsyncMock) as mock_send:
        await send_cycle_summary("orphan_sweep", rows, "[zts] orphan_sweep: 1 event")

    html = mock_send.await_args.args[0]["html"]
    assert "<script>" not in html
    assert "&lt;script&gt;" in html
    assert "&amp;" in html


# ===========================================================================
# Quick task 261021-np0 — SEVERITY FILTER (the flood fix)
# ===========================================================================
#
# Arming the sweep crons on 2026-10-21 turned send_cycle_summary into a
# flood: it fires on ANY event line and both sweeps run every 15 minutes,
# so a cycle that synced one title produced an email (~48/hour, burning
# the Resend free daily quota). notable_events() decides which lines are
# worth emailing. These are pure-function tests — no async, no fixtures.
#
# The literals below are copied VERBATIM from app/worker/reconciler.py. A
# prefix typo in NOTABLE_EVENT_PREFIXES silently drops a real deletion from
# the operator's inbox, which is the whole failure mode this plan guards
# against, so the strings must match production exactly.


def test_notable_events_keeps_all_deletion_shapes():
    """All three deletion shapes reach email. Literals from reconciler.py:345
    (trash walk), :952 (orphan_sweep, Nirvana side missing) and :973
    (orphan_sweep, Zoho side missing)."""
    from app.core.notifications import notable_events

    events = [
        "deleted Zoho Z1 <- Nirvana N1 moved to trash",
        "deleted Nirvana N1 <- Zoho Z1 missing/reassigned",
        "deleted Zoho Z1 <- Nirvana N1 missing",
    ]
    assert notable_events(events) == events


def test_notable_events_keeps_both_error_shapes():
    """A per-task poll failure and both failed-delete shapes reach email —
    one bad task must never hide behind a silent cycle. Literals from
    reconciler.py:460, :961 and :982."""
    from app.core.notifications import notable_events

    events = [
        "ERROR on Nirvana N1: boom",
        "FAILED to delete Nirvana N1: boom",
        "FAILED to delete Zoho Z1: boom",
    ]
    assert notable_events(events) == events


def test_notable_events_drops_routine_and_prealert_lines():
    """Routine syncs and the first-cycle pre-alert are log-only.

    `first-cycle candidate` is deliberately silenced: the two-cycle guarantee
    means it either becomes a deletion (which IS emailed) or resets, so
    nothing is lost — and it was a large share of the flood."""
    from app.core.notifications import notable_events

    events = [
        "updated Zoho Z1 <- Nirvana N1",
        "completed Zoho Z1 <- Nirvana N1",
        "first-cycle candidate Zoho Z1 (provider=nirvana, required_cycles=2)",
    ]
    assert notable_events(events) == []


def test_notable_events_empty_input():
    """An empty cycle stays empty — send_cycle_summary's cycle_summary_empty
    heartbeat guard is what fires, not a mute."""
    from app.core.notifications import notable_events

    assert notable_events([]) == []


def test_notable_events_mixed_list_preserves_order():
    """A mixed cycle keeps its notable lines VERBATIM and in their original
    relative order — the email body must read as a chronological account of
    what the cycle deleted or broke."""
    from app.core.notifications import notable_events

    events = [
        "updated Zoho Z1 <- Nirvana N1",
        "first-cycle candidate Zoho Z2 (provider=nirvana, required_cycles=2)",
        "deleted Zoho Z3 <- Nirvana N3 moved to trash",
        "completed Zoho Z4 <- Nirvana N4",
        "ERROR on Nirvana N5: boom",
        "FAILED to delete Zoho Z6: boom",
    ]
    assert notable_events(events) == [
        "deleted Zoho Z3 <- Nirvana N3 moved to trash",
        "ERROR on Nirvana N5: boom",
        "FAILED to delete Zoho Z6: boom",
    ]
