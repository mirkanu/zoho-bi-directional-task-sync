"""Status page routes — GET /status (HTML) and GET /status.json.

Read-only. Nothing here writes to the database, to Redis, or to any
provider. The routes are mounted on the existing web container, which
already holds the database session factory and the arq Redis pool.

The page is served on its own hostname behind Cloudflare Access. The
container is also the origin of the public webhook hostname, so the routes
refuse any request whose Host is neither the status hostname nor a loopback
address — otherwise the page would be readable without authentication on
`zoho.gsdlabs.dev`.
"""
from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from app.core.logging import get_logger
from app.status import data as status_data
from app.status.checks import (
    Check,
    activity_checks,
    age_text,
    error_detail,
    failures_check,
    kill_switches_from_settings,
    queue_check,
    verdict_for,
    zoho_check,
)
from app.status.probe import probe_zoho
from app.status.render import (
    render_activity,
    render_checks,
    render_counters,
    render_feed,
    render_kill_switches,
    render_last_sync,
    render_page,
)
from app.status.testmarker import is_test_induced

log = get_logger(__name__)
router = APIRouter()

# A request for these hosts is a local check from the box the service runs
# on. The port is bound to 127.0.0.1, so they cannot come from the internet.
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _request_host(request: Request) -> str:
    host = (request.headers.get("host") or "").split(":")[0].strip().lower()
    return host


def _host_allowed(request: Request) -> bool:
    """Only the status hostname (or a loopback address) may see the page."""
    from app.core.config import get_settings

    host = _request_host(request)
    if not host:
        return False
    if host in LOOPBACK_HOSTS:
        return True
    return host == get_settings().status_page_hostname.lower()


def _display_time(value: datetime | None) -> str:
    if value is None:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


async def build_snapshot(request: Request) -> dict:
    """Collect everything the page shows.

    A database or Redis failure does not raise out of here: the page still
    renders and reports the unreachable dependency as DOWN.
    """
    from app.core.config import get_settings

    settings = get_settings()
    now = datetime.now(timezone.utc)
    redis = request.app.state.redis
    session_factory = request.app.state.session_factory

    feed: list = []
    counters = status_data.Counters()
    activity = status_data.Activity()
    failures: list = []
    test_window = None
    db_error = None
    try:
        test_window = await status_data.read_test_window(session_factory)
        feed = await status_data.read_feed(session_factory)
        counters = await status_data.read_counters(session_factory, test_window)
        activity = await status_data.read_activity(session_factory)
        failures = await status_data.read_failures_last_hour(session_factory)
    except Exception as exc:
        db_error = error_detail(exc)
        log.warning("status_database_unreachable", error=str(exc))

    queue_depth = 0
    redis_error = None
    try:
        queue_depth = await status_data.read_queue_depth(redis)
    except Exception as exc:
        redis_error = error_detail(exc)
        log.warning("status_redis_unreachable", error=str(exc))

    last_sync_entry = None
    try:
        last_sync_entry = await status_data.read_last_sync(session_factory)
    except Exception as exc:
        log.warning("status_last_sync_unreadable", error=str(exc))

    probe = await probe_zoho(session_factory)

    checks = [
        Check(
            name="database",
            ok=db_error is None,
            detail="reachable" if db_error is None else db_error,
            fatal=True,
        ),
        Check(
            name="queue backend",
            ok=redis_error is None,
            detail="reachable" if redis_error is None else redis_error,
            fatal=True,
        ),
    ]
    checks.extend(activity_checks(activity, now, provider=settings.task_provider))
    checks.append(queue_check(queue_depth))
    checks.append(failures_check(failures, test_window))
    checks.append(zoho_check(probe.state, probe.detail))

    verdict = verdict_for(checks)
    failing = [check.name for check in checks if not check.ok]
    checks_view = [
        {"name": check.name, "ok": check.ok, "detail": check.detail}
        for check in checks
    ]

    last_sync = None
    if last_sync_entry is not None:
        last_sync = {
            "at": last_sync_entry.created_at.isoformat(),
            "at_display": _display_time(last_sync_entry.created_at),
            "source": last_sync_entry.source,
        }

    activity_view = {}
    for key, last_run in (
        ("reconciler", activity.reconciler_last_run),
        ("nirvana_poll", activity.nirvana_poll_last_run),
        ("orphan_sweep", activity.orphan_sweep_last_run),
    ):
        activity_view[key] = {
            "at": last_run.isoformat() if last_run else None,
            "at_display": _display_time(last_run),
            "age": age_text(last_run, now),
            "stale": _is_stale_for(key, last_run, now),
        }

    counters_view = {
        "linked_pairs": counters.linked_pairs,
        "syncs_24h": counters.syncs_24h,
        "errors_24h": counters.errors_24h,
        "echoes_suppressed_24h": counters.echoes_suppressed_24h,
        "queue_depth": queue_depth,
        "test_errors_24h": counters.test_errors_24h,
    }

    kills = kill_switches_from_settings(settings).as_dict()

    feed_view = []
    for entry in feed:
        reason = entry.reason
        if entry.action in status_data.FAILURE_ACTIONS and is_test_induced(
            entry.created_at, test_window
        ):
            # A failure the live E2E drove on purpose — say so, so the feed
            # explains itself.
            reason = f"{reason or 'failed'} (test run)"
        feed_view.append(
            {
                "action": entry.action,
                "source": entry.source,
                "zoho_task_id": entry.zoho_task_id,
                "reason": reason,
                "at": entry.created_at.isoformat(),
                "at_display": _display_time(entry.created_at),
            }
        )

    html = {
        "checks": render_checks(checks_view),
        "activity": render_activity(activity_view),
        "counters": render_counters(counters_view),
        "killswitches": render_kill_switches(kills),
        "last_sync": render_last_sync(last_sync),
        "feed": render_feed(feed_view),
    }

    return {
        "verdict": verdict,
        "failing": failing,
        "failing_summary": ", ".join(failing),
        "generated_at": now.isoformat(),
        "generated_at_display": _display_time(now),
        "checks": checks_view,
        "counters": counters_view,
        "activity": activity_view,
        "last_sync": last_sync,
        "kill_switches": kills,
        "feed": feed_view,
        "html": html,
    }


def _is_stale_for(key: str, last_run, now) -> bool:
    from app.status.checks import CADENCE_MINUTES, is_stale

    cadence = CADENCE_MINUTES.get(key)
    if cadence is None:
        return False
    return is_stale(last_run, cadence, now)


@router.get("/", include_in_schema=False)
async def status_root(request: Request) -> RedirectResponse:
    """Send the bare hostname to the page.

    The status hostname exists only for this page, so its root redirects to
    the page itself rather than answering FastAPI's JSON "Not Found".
    """
    if not _host_allowed(request):
        # Not the status hostname: this container also serves the public
        # webhook hostname, and the page must not be readable there.
        return HTMLResponse(status_code=404, content="Not Found")
    return RedirectResponse(url="/status", status_code=302)


@router.get("/status", response_class=HTMLResponse)
async def status_page(request: Request) -> HTMLResponse:
    """The read-only status page."""
    if not _host_allowed(request):
        # Not the status hostname: this container also serves the public
        # webhook hostname, and the page must not be readable there.
        log.warning("status_page_wrong_host", host=_request_host(request))
        return HTMLResponse(status_code=404, content="Not Found")

    snapshot = await build_snapshot(request)
    log.info(
        "status_page_rendered",
        verdict=snapshot["verdict"],
        failing=snapshot["failing"],
    )
    return HTMLResponse(render_page(snapshot))


@router.get("/status.json")
async def status_json(request: Request) -> JSONResponse:
    """The same data as JSON, for the page's auto-refresh."""
    if not _host_allowed(request):
        log.warning("status_json_wrong_host", host=_request_host(request))
        return JSONResponse(status_code=404, content={"detail": "Not Found"})

    snapshot = await build_snapshot(request)
    return JSONResponse(content=snapshot)
