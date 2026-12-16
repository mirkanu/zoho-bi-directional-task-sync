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


# ---------------------------------------------------------------------------
# Notification quality (2026-10-22): readable titles, triageable subject,
# Zoho deep links, and a never-blank error line.
# ---------------------------------------------------------------------------


def test_summarise_events_pluralises_and_counts_by_category(_clear_settings_cache):
    from app.core.notifications import summarise_events
    assert summarise_events("orphan_sweep", ["deleted Zoho 1 (a) <- Nirvana N"]) == (
        "[zts] orphan_sweep: 1 deletion"
    )
    assert summarise_events(
        "orphan_sweep",
        ["deleted Zoho 1 (a) <- Nirvana N", "deleted Zoho 2 (b) <- Nirvana N"],
    ) == "[zts] orphan_sweep: 2 deletions"
    assert summarise_events(
        "nirvana_poll_sweep",
        ["deleted Zoho 1 (a) <- Nirvana N", "ERROR on Nirvana \"t\" (N): boom"],
    ) == "[zts] nirvana_poll_sweep: 1 deletion, 1 error"
    assert summarise_events("nirvana_poll_sweep", []) == (
        "[zts] nirvana_poll_sweep: no notable events"
    )


def test_zoho_task_url_uses_org_id(complete_env, _clear_settings_cache, monkeypatch):
    from app.core import notifications
    monkeypatch.setattr(
        notifications, "get_settings",
        lambda: MagicMock(zoho_org_id="60012345678"),
    )
    assert notifications.zoho_task_url("741520000018448001") == (
        "https://crm.zoho.eu/crm/60012345678/tab/Tasks/741520000018448001"
    )


def test_zoho_task_url_is_none_without_org_id(complete_env, _clear_settings_cache, monkeypatch):
    from app.core import notifications
    monkeypatch.setattr(
        notifications, "get_settings",
        lambda: MagicMock(zoho_org_id=""),
    )
    assert notifications.zoho_task_url("741520000018448001") is None


@pytest.mark.asyncio
async def test_cycle_summary_body_links_to_zoho_task(complete_env, _clear_settings_cache, monkeypatch):
    from app.core import notifications
    monkeypatch.setattr(
        notifications, "get_settings",
        lambda: MagicMock(zoho_org_id="60012345678"),
    )
    body = notifications._render_cycle_summary_body(
        "orphan_sweep",
        ["deleted Zoho 741520000018448001 (Review contract) <- Nirvana N1 missing"],
    )
    assert "https://crm.zoho.eu/crm/60012345678/tab/Tasks/741520000018448001" in body
    assert "Open in Zoho" in body


@pytest.mark.asyncio
async def test_cycle_summary_body_omits_link_for_nirvana_only_line(complete_env, _clear_settings_cache):
    from app.core import notifications
    body = notifications._render_cycle_summary_body(
        "nirvana_poll_sweep",
        ['ERROR on Nirvana "<b>bold</b>" (01a1-22): boom'],
    )
    # No Zoho id in the line, so no deep link...
    assert "Open in Zoho" not in body
    # ...and the user-controlled title is escaped, not emitted raw.
    assert "<b>bold</b>" not in body
    assert "&lt;b&gt;bold&lt;/b&gt;" in body


@pytest.mark.asyncio
async def test_cycle_summary_body_escapes_user_text_still(complete_env, _clear_settings_cache, monkeypatch):
    """The renderer moved from a <pre> block to an <ol> list; the XSS guard
    must survive that change."""
    from app.core import notifications
    monkeypatch.setattr(
        notifications, "get_settings",
        lambda: MagicMock(zoho_org_id="60012345678"),
    )
    body = notifications._render_cycle_summary_body(
        "orphan_sweep",
        ['deleted Zoho 741520000018448001 (<script>alert(1)</script>) <- Nirvana N missing'],
    )
    assert "<script>" not in body
    assert "&lt;script&gt;" in body


@pytest.mark.asyncio
async def test_empty_exception_message_never_reaches_email(complete_env, _clear_settings_cache):
    """str(exc) is empty for exceptions raised without args. The line must
    still name the task and something about the failure."""
    from app.worker.reconciler import _process_one

    ctx = {"session_factory": None}
    with patch(
        "app.worker.reconciler._process_nirvana_task",
        new_callable=AsyncMock,
        side_effect=ValueError(),
    ):
        from app.providers.base import ProviderState, ProviderTask
        from app.nirvana.normalise import nirvana_task_to_normalised

        raw = {"id": "N1", "name": "Some task", "due": None, "done": False}
        events = await _process_one(
            ProviderTask(
                ProviderState.ACTIVE, nirvana_task_to_normalised(raw), raw
            ),
            ctx,
        )
    assert len(events) == 1
    assert events[0].startswith('ERROR on Nirvana [ValueError] "Some task" (N1)')
    assert "ValueError" in events[0]


# ---------------------------------------------------------------------------
# Recurring-error dedup (2026-10-22): one broken task must not email every
# 15 minutes forever.
# ---------------------------------------------------------------------------


class _FakeRedis:
    """Minimal stand-in for the NX/EX semantics of redis.set."""

    def __init__(self):
        self.store: dict[str, int] = {}
        self.calls: list[tuple[str, bool, int]] = []
        self.expired: list[str] = []

    async def set(self, key, value, nx=False, ex=None):
        self.calls.append((key, nx, ex))
        if nx and key in self.store:
            return None
        self.store[key] = ex or 0
        return True

    async def expire(self, key, ttl):
        self.expired.append(key)
        return True


@pytest.mark.asyncio
async def test_dedupe_reports_a_new_error_once(complete_env, _clear_settings_cache):
    from app.core.notifications import dedupe_recurring_errors
    redis = _FakeRedis()
    line = 'ERROR on Nirvana [ValueError] "Broken" (N1)'

    first, suppressed = await dedupe_recurring_errors(redis, [line])
    assert first == [line] and suppressed == 0

    # Same failure next cycle: held back.
    second, suppressed = await dedupe_recurring_errors(redis, [line])
    assert second == [] and suppressed == 1


@pytest.mark.asyncio
async def test_dedupe_refreshes_the_window_so_a_recurring_error_resurfaces(
    complete_env, _clear_settings_cache
):
    """The cadence is 'once per 24h', not 'once, ever': a failure that keeps
    happening must resurface, just not every 15 minutes."""
    from app.core.notifications import dedupe_recurring_errors
    redis = _FakeRedis()
    line = 'ERROR on Nirvana [ValueError] "Broken" (N1)'

    await dedupe_recurring_errors(redis, [line])
    await dedupe_recurring_errors(redis, [line])
    assert redis.expired, "a repeat hit must refresh the suppression window"
    assert redis.expired[0] == redis.calls[0][0]


@pytest.mark.asyncio
async def test_dedupe_lets_a_changed_error_through(complete_env, _clear_settings_cache):
    """A task that starts failing with a DIFFERENT exception class must be
    reported, not swallowed as a repeat of its old bug."""
    from app.core.notifications import dedupe_recurring_errors
    redis = _FakeRedis()
    old = 'ERROR on Nirvana [ValueError] "Task" (N1)'
    new = 'ERROR on Nirvana [TypeError] "Task" (N1)'

    await dedupe_recurring_errors(redis, [old])
    kept, suppressed = await dedupe_recurring_errors(redis, [new])
    assert kept == [new] and suppressed == 0


@pytest.mark.asyncio
async def test_dedupe_groups_the_same_class_across_different_tasks(complete_env, _clear_settings_cache):
    """The grouping key is the exception CLASS, not the whole line: a timeout
    that hits twelve different tasks is one problem, not twelve."""
    from app.core.notifications import dedupe_recurring_errors
    redis = _FakeRedis()
    lines = [
        f'ERROR on Nirvana [ConnectTimeout] "Task {i}" (N{i})'
        for i in range(12)
    ]

    kept, suppressed = await dedupe_recurring_errors(redis, lines)
    assert len(kept) == 1, "twelve timeouts must collapse into one notification"
    assert suppressed == 11


@pytest.mark.asyncio
async def test_dedupe_never_suppresses_deletions(complete_env, _clear_settings_cache):
    """A deletion is a one-shot event; suppressing it would hide real data loss."""
    from app.core.notifications import dedupe_recurring_errors
    redis = _FakeRedis()
    deletion = "deleted Zoho 741520000018448001 (Acme) <- Nirvana N1 missing"

    first, _ = await dedupe_recurring_errors(redis, [deletion])
    second, suppressed = await dedupe_recurring_errors(redis, [deletion])
    assert first == [deletion]
    assert second == [deletion], "a deletion must be emailed even if the line repeats"
    assert suppressed == 0


@pytest.mark.asyncio
async def test_dedupe_sets_a_ttl_so_stale_failures_resurface(complete_env, _clear_settings_cache):
    """A permanently-broken task resurfaces once per day rather than being
    suppressed forever — silence would be worse than repetition."""
    from app.core import notifications
    redis = _FakeRedis()
    await notifications.dedupe_recurring_errors(redis, ["ERROR on Nirvana N1: boom"])
    key, nx, ex = redis.calls[0]
    assert key.startswith(notifications.ERR_DEDUP_KEY_PREFIX)
    assert nx is True
    assert ex == notifications.ERR_DEDUP_TTL_SECONDS == 86400


def test_recurring_note_pluralises(complete_env, _clear_settings_cache):
    from app.core.notifications import recurring_note
    assert recurring_note(0) == ""
    assert "1 already-known error " in recurring_note(1)
    assert "2 already-known errors " in recurring_note(2)


# ---------------------------------------------------------------------------
# Transient-vs-durable severity (2026-11-05).
#
# In the 30 days to 2026-11-05, 16 of the 18 error emails were httpx
# transport failures (ConnectTimeout/ConnectError) on tasks that were simply
# skipped and retried 15 minutes later. Those are noise: nothing was lost and
# there is nothing for the operator to do.
# ---------------------------------------------------------------------------


def test_transient_types_are_derived_from_httpx_not_hand_listed():
    """The set must track httpx's own taxonomy, so it cannot drift when the
    library is upgraded."""
    import httpx
    from app.core.notifications import TRANSIENT_ERROR_TYPES

    assert "ConnectTimeout" in TRANSIENT_ERROR_TYPES
    assert "ConnectError" in TRANSIENT_ERROR_TYPES
    assert "ReadTimeout" in TRANSIENT_ERROR_TYPES
    # An application-level error is NOT transient.
    assert "ValueError" not in TRANSIENT_ERROR_TYPES
    # Every member must genuinely be a transport error.
    for name in TRANSIENT_ERROR_TYPES:
        assert issubclass(getattr(httpx, name), httpx.TransportError), name


def test_is_transient_error_reads_the_bracketed_class():
    from app.core.notifications import is_transient_error

    assert is_transient_error('ERROR on Nirvana [ConnectTimeout] "T" (N1)')
    assert not is_transient_error('ERROR on Nirvana [ValueError] "T" (N1)')


def test_error_type_survives_a_title_full_of_punctuation():
    """The class sits in a fixed slot, so a Zoho Subject containing colons,
    brackets or parentheses cannot be mistaken for it."""
    from app.core.notifications import error_type

    line = 'ERROR on Nirvana [ConnectTimeout] "Ticket (urgent): R&D [Q3] — wait" (N1)'
    assert error_type(line) == "ConnectTimeout"


def test_transient_summary_is_empty_below_the_threshold():
    """One blip must not email — it is retried automatically."""
    from app.core.notifications import transient_summary

    lines = [
        'ERROR on Nirvana [ConnectTimeout] "A" (N1)',
        'ERROR on Nirvana [ConnectTimeout] "B" (N2)',
    ]
    assert transient_summary(lines) == []


def test_transient_summary_collapses_an_outage_into_one_line():
    """Many unreachable tasks = one line and one email, not one per task."""
    from app.core.notifications import (
        TRANSIENT_ERROR_EMAIL_THRESHOLD,
        transient_summary,
    )

    lines = [
        'ERROR on Nirvana [ConnectTimeout] "A" (N1)',
        'ERROR on Nirvana [ConnectTimeout] "B" (N2)',
        'ERROR on Nirvana [ConnectTimeout] "C" (N3)',
        'ERROR on Nirvana [ConnectError] "D" (N4)',
    ]
    summary = transient_summary(lines)
    assert len(summary) == 1
    assert "4 task(s) unreachable" in summary[0]
    assert "3x ConnectTimeout" in summary[0]
    assert "1x ConnectError" in summary[0]
    assert len(lines) >= TRANSIENT_ERROR_EMAIL_THRESHOLD


def test_error_signature_separates_two_failed_deletes():
    """Two different tasks failing to delete are two different problems."""
    from app.core.notifications import error_signature

    a = "FAILED to delete Nirvana N1 [ValueError]: boom"
    b = "FAILED to delete Nirvana N2 [ValueError]: boom"
    assert error_signature(a) != error_signature(b)


def test_error_signature_falls_back_to_the_whole_line_when_unparseable():
    """An unparseable line must not collapse every other unparseable line
    into one bucket — that would hide distinct failures."""
    from app.core.notifications import error_signature

    assert error_signature("ERROR on Nirvana weird A") != error_signature(
        "ERROR on Nirvana weird B"
    )


@pytest.mark.asyncio
async def test_dedupe_fails_open_when_redis_is_broken(complete_env, _clear_settings_cache):
    """EDGE-6: a notification must never be the thing that breaks a sweep.
    The dedup call sits outside send_cycle_summary's own try/except, so a
    Redis outage must not raise. Failing open reports everything, exactly as
    it would have before dedup existed — failing closed would hide a
    deletion."""
    from app.core.notifications import dedupe_recurring_errors_safe

    class BrokenRedis:
        async def set(self, *a, **kw):
            raise RuntimeError("redis down")

        async def expire(self, *a, **kw):
            raise RuntimeError("redis down")

    lines = [
        "deleted Nirvana N1 <- Zoho Z1 missing",
        'ERROR on Nirvana [ValueError] "T" (N2)',
    ]
    kept, suppressed = await dedupe_recurring_errors_safe(BrokenRedis(), lines)
    assert kept == lines
    assert suppressed == 0


@pytest.mark.asyncio
async def test_dedupe_safe_handles_a_missing_redis(complete_env, _clear_settings_cache):
    from app.core.notifications import dedupe_recurring_errors_safe

    lines = ["deleted Nirvana N1 <- Zoho Z1 missing"]
    kept, suppressed = await dedupe_recurring_errors_safe(None, lines)
    assert kept == lines and suppressed == 0


def test_error_type_is_read_from_a_failed_delete_line():
    """A failed-delete line puts the id BEFORE the bracketed class, so the
    parser has to skip both the provider and the id."""
    from app.core.notifications import error_type

    assert error_type("FAILED to delete Nirvana 01a1 [ValueError]: boom") == "ValueError"
    assert error_type("FAILED to delete Zoho 741520000018665005 [TimeoutError]: boom") == (
        "TimeoutError"
    )


def test_failed_delete_signature_keeps_the_id_but_drops_the_message():
    """The same task failing the same way twice is one problem; the same task
    failing differently is a new problem worth reporting."""
    from app.core.notifications import error_signature

    a = "FAILED to delete Nirvana 01a1 [ValueError]: boom"
    b = "FAILED to delete Nirvana 01a1 [ValueError]: boom again"
    c = "FAILED to delete Nirvana 01a1 [TimeoutError]: boom"

    assert error_signature(a) == error_signature(b), "same id, same class → one group"
    assert error_signature(a) != error_signature(c), "same id, different class → new group"
