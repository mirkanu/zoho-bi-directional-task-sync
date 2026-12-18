"""Health verdict, activity freshness and kill-switch readouts.

The verdict is a pure function of the checks handed to it, so it can be
tested without a database, a queue or a network.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from app.status.data import Activity

# How often each background activity is expected to run, in minutes.
# Mirrors app/worker/settings.py cron_jobs.
CADENCE_MINUTES = {
    "reconciler": 15,
    "nirvana_poll": 15,
    "orphan_sweep": 60,
}

# An activity is stale when it is older than twice its cadence: one missed
# run is tolerated, two are not.
STALE_FACTOR = 2

# The queue depth above which the worker is considered to be falling behind.
QUEUE_BACKLOG_THRESHOLD = 50

# Verdict values.
LIVE = "LIVE"
DEGRADED = "DEGRADED"
DOWN = "DOWN"


@dataclass(frozen=True)
class Check:
    """One health check and its outcome."""

    name: str
    ok: bool
    detail: str
    # A failed fatal check means the service cannot work at all (DOWN).
    fatal: bool = False


@dataclass(frozen=True)
class KillSwitchView:
    """The operational switches, labelled by what they actually do.

    `zts_disable_orphan_sweep = False` means the sweep is ARMED and can
    delete real Zoho records. The raw boolean next to the word "delete" is
    dangerously ambiguous, so the page states the effect instead.
    """

    orphan_sweep_disarmed: bool
    trash_delete_disarmed: bool
    notifications_disabled: bool

    @property
    def deletes_armed(self) -> bool:
        """True only when BOTH deletion paths are live."""
        return not self.orphan_sweep_disarmed and not self.trash_delete_disarmed

    @property
    def deletes_state(self) -> str:
        """armed / disarmed / partly armed.

        The two deletion paths are separate switches, so a combined label has
        to say "partly armed" when only one of them can delete — otherwise the
        page understates a live deletion path.
        """
        if self.deletes_armed:
            return "armed"
        if self.orphan_sweep_disarmed and self.trash_delete_disarmed:
            return "disarmed"
        return "partly armed"

    @property
    def deletes_label(self) -> str:
        return self.deletes_state

    @property
    def notifications_label(self) -> str:
        return "muted" if self.notifications_disabled else "on"

    def as_dict(self) -> dict:
        return {
            "deletes": self.deletes_label,
            "orphan_sweep_disarmed": self.orphan_sweep_disarmed,
            "trash_delete_disarmed": self.trash_delete_disarmed,
            "notifications": self.notifications_label,
            "notifications_disabled": self.notifications_disabled,
        }


def kill_switches_from_settings(settings) -> KillSwitchView:
    """Read the kill-switch state out of the app settings."""
    return KillSwitchView(
        orphan_sweep_disarmed=bool(settings.zts_disable_orphan_sweep),
        trash_delete_disarmed=bool(settings.zts_disable_trash_delete),
        notifications_disabled=bool(settings.zts_disable_notifications),
    )


def is_stale(last_run: datetime | None, cadence_minutes: int, now: datetime | None = None) -> bool:
    """True when an activity has not run within twice its cadence."""
    if last_run is None:
        return True
    reference = now or datetime.now(timezone.utc)
    if last_run.tzinfo is None:
        last_run = last_run.replace(tzinfo=timezone.utc)
    age = reference - last_run
    return age > timedelta(minutes=cadence_minutes * STALE_FACTOR)


def _age_text(last_run: datetime | None, now: datetime | None = None) -> str:
    if last_run is None:
        return "never"
    reference = now or datetime.now(timezone.utc)
    if last_run.tzinfo is None:
        last_run = last_run.replace(tzinfo=timezone.utc)
    seconds = int((reference - last_run).total_seconds())
    if seconds < 0:
        return "just now"
    if seconds < 60:
        return f"{seconds}s ago"
    if seconds < 3600:
        return f"{seconds // 60}m ago"
    if seconds < 86400:
        return f"{seconds // 3600}h ago"
    return f"{seconds // 86400}d ago"


# The single age helper, shared by the checks and the renderer.
age_text = _age_text


def error_detail(exc: BaseException) -> str:
    """A page-safe summary of an exception.

    The message of a database or HTTP exception carries the host, the port,
    the database name, the user name — and a provider error body can echo
    task content. The page shows the exception class only; the full text
    goes to the log.
    """
    return type(exc).__name__


def activity_checks(
    activity: Activity,
    now: datetime | None = None,
    provider: str | None = None,
) -> list[Check]:
    """One check per background activity, stale when it has not run recently.

    The Nirvana poll sweep only runs when Nirvana is the active provider —
    `nirvana_poll_sweep` returns before it stamps its last-run key — so the
    check is skipped for another provider instead of reporting a permanent
    false failure.
    """
    checks = []
    for name, cadence, last_run in (
        ("reconciler sweep", CADENCE_MINUTES["reconciler"], activity.reconciler_last_run),
        ("nirvana poll sweep", CADENCE_MINUTES["nirvana_poll"], activity.nirvana_poll_last_run),
        ("orphan sweep", CADENCE_MINUTES["orphan_sweep"], activity.orphan_sweep_last_run),
    ):
        if name == "nirvana poll sweep" and provider is not None and provider != "nirvana":
            continue
        stale = is_stale(last_run, cadence, now)
        checks.append(
            Check(
                name=name,
                ok=not stale,
                detail=(
                    f"stale — last ran {_age_text(last_run, now)}"
                    if stale
                    else f"ran {_age_text(last_run, now)}"
                ),
            )
        )
    return checks


def queue_check(depth: int) -> Check:
    """The arq queue must not be backing up."""
    ok = depth < QUEUE_BACKLOG_THRESHOLD
    return Check(
        name="queue",
        ok=ok,
        detail=(
            f"{depth} jobs queued"
            if ok
            else f"{depth} jobs queued — above the {QUEUE_BACKLOG_THRESHOLD} backlog threshold"
        ),
    )


def failures_check(
    failures: list,
    test_window: tuple | None = None,
) -> Check:
    """No *real* sync failure in the last hour.

    A test run drives failures on purpose. Those are excluded from the
    verdict — but they are still counted and named, so a test run never
    hides a real fault that happened next to it.
    """
    from app.status.testmarker import is_test_induced

    test_induced = [f for f in failures if is_test_induced(f, test_window)]
    real = [f for f in failures if not is_test_induced(f, test_window)]

    if not real:
        if test_induced:
            return Check(
                name="recent failures",
                ok=True,
                detail=(
                    f"no real failures in the last hour "
                    f"({len(test_induced)} from a test run)"
                ),
            )
        return Check(
            name="recent failures",
            ok=True,
            detail="no failures in the last hour",
        )

    detail = f"{len(real)} failed sync attempt(s) in the last hour"
    if test_induced:
        detail += f" ({len(test_induced)} more from a test run)"
    return Check(name="recent failures", ok=False, detail=detail)


def zoho_check(probe: str, detail: str = "") -> Check:
    """The live Zoho probe.

    probe is one of:
      "ok"      — Zoho answered a read-only request
      "failed"  — Zoho did not answer
      "unknown" — no access token was held, so the probe could not run
    """
    if probe == "ok":
        return Check(name="zoho api", ok=True, detail=detail or "reachable")
    if probe == "unknown":
        # Not a failure: the container holds no token right now, which is a
        # transient state of the token refresh loop, not an outage.
        return Check(name="zoho api", ok=True, detail=detail or "no access token held")
    return Check(name="zoho api", ok=False, detail=detail or "unreachable")


def verdict_for(checks: list[Check]) -> str:
    """Map the checks to one verdict.

    A failed fatal check (database or queue backend unreachable) is DOWN.
    Any other failure is DEGRADED.
    """
    if any(not check.ok and check.fatal for check in checks):
        return DOWN
    if any(not check.ok for check in checks):
        return DEGRADED
    return LIVE
