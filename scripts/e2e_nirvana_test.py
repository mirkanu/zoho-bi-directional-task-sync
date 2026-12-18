"""End-to-end live sync verification against the Nirvana provider.

Exercises all 8 sync directions (Zoho ↔ Nirvana, both directions, for
create/update/complete/delete). Uses a clearly-prefixed Subject so the
test task can be identified and cleaned up afterwards.

Test task prefix: `E2E-NV-{ts}` (e.g., E2E-NV-1760976233)

Required: live Nirvana PAT (NIRVANA_PAT env var) and Zoho refresh token.
Asserts only — does not write to disk. Cleans up via try/finally.

Usage:
    cd /home/services/hetzner-vps && \
      docker compose run --rm --no-deps -e PYTHONPATH=/app -v \
      /home/services/zoho-todoist-sync/scripts:/work zoho-sync-worker \
      python /work/e2e_nirvana_test.py
"""
from __future__ import annotations

import asyncio
import sys
import time
from datetime import datetime, timezone

import httpx
import resend
from arq import create_pool
from arq.connections import RedisSettings
from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.core.logging import configure_logging, get_logger
from app.db.models import SyncState
from app.nirvana.client import NirvanaClient
from app.providers.base import get_provider
from app.status.testmarker import KV_TEST_RUN_KEY, mark_test_run
from app.zoho.client import ZOHO_EU_BASE_URL
from app.zoho.state import zoho_field_cache
from app.zoho.token_manager import (
    KV_ACCESS_TOKEN_KEY, KV_EXPIRES_AT_KEY,
    load_token_from_kv, refresh_access_token, upsert_kv,
)
from app.zoho.writer import (
    _auth_headers, complete_zoho_task, delete_zoho_task,
)

log = get_logger(__name__)
POLL_INTERVAL_S = 5
POLL_TIMEOUT_S = 60

# ---------------------------------------------------------------------------
# Notification capture — the live E2E must never email the operator.
#
# This test drives REAL deletes against REAL Zoho and Nirvana records, so the
# production notification path fires for real. On 2026-11-05 two runs sent six
# emails that were indistinguishable from production incidents: three per run
# (the legacy per-deletion email from the direction-6 setup, the poll's
# "deleted Zoho ..." summary, and the orphan sweep's "deleted Nirvana ..."
# summary). An operator seeing those has no way to tell a test run from a
# real deletion — which is exactly the confusion this capture removes.
#
# Both notification paths funnel through resend.Emails.send_async, so patching
# that ONE entry point suppresses everything without touching production code.
# The emails are recorded rather than sent, and the summary at the end of the
# run lists what WOULD have gone out.
# ---------------------------------------------------------------------------
CAPTURED_EMAILS: list[dict] = []


async def _capture_email(params):
    """Stand-in for resend.Emails.send_async — record, never send."""
    CAPTURED_EMAILS.append(dict(params or {}))
    log.info("e2e_email_captured", subject=(params or {}).get("subject"))
    return {"id": "e2e-captured"}


resend.Emails.send_async = _capture_email

# Required keys in the ctx passed to nirvana_poll_sweep. Mirrors what
# app/worker/settings.py::on_startup builds at worker startup — minus the
# todoist_client / nirvana_client the poll never reads. A missing key
# makes the call die with a clear AssertionError; far better than a
# KeyError buried in the sweep's first row iteration.
POLL_CTX_KEYS = ("redis", "session_factory", "task_provider", "zoho_client")

# orphan_sweep additionally reads BOTH provider clients, because it sweeps
# every sync_state row regardless of which provider that row belongs to and
# selects the client per-row via _provider_client_for_row. Omitting them
# would KeyError on the first todoist row the sweep reaches.
ORPHAN_CTX_KEYS = POLL_CTX_KEYS + ("todoist_client", "nirvana_client")


async def poll_until(coro_factory, *, timeout_s: int = POLL_TIMEOUT_S,
                     interval_s: int = POLL_INTERVAL_S, error_msg: str = ""):
    deadline = time.monotonic() + timeout_s
    last = None
    while time.monotonic() < deadline:
        last = await coro_factory()
        if last:
            return last
        await asyncio.sleep(interval_s)
    raise AssertionError(f"{error_msg} (after {timeout_s}s, last_value={last!r})")


async def run_poll_once(ctx: dict, *, label: str = "") -> None:
    """Run the REAL production nirvana_poll_sweep in-process.

    Waiting for the 15-minute cron inside a 600s wrapper is not viable,
    and faking the trigger (enqueueing sync_task with a Nirvana UUID)
    is exactly the mistake this test used to make. Importing the
    production function and calling it with the same ctx the worker's
    on_startup builds exercises the real code path at full fidelity —
    same function, same ctx shape, same DB tables, same writer calls.
    """
    from app.worker.reconciler import nirvana_poll_sweep

    missing = [k for k in POLL_CTX_KEYS if k not in ctx]
    if missing:
        raise AssertionError(f"poll ctx is missing keys: {missing!r}")
    await nirvana_poll_sweep(ctx)
    if label:
        print(f"  ran nirvana_poll_sweep ({label})", flush=True)


async def run_orphan_once(ctx: dict, *, label: str = "") -> None:
    """Run the REAL production orphan_sweep in-process.

    Same reasoning as run_poll_once: the two-cycle confirmation this
    exercises is the entire point of direction 7, and waiting out two
    hourly cron ticks is not viable inside a 600s wrapper.

    The sweep is the real one, over the real sync_state table, so it also
    walks every non-fixture row. That is intentional and is exactly what
    the top-of-the-hour cron does anyway — which is the point: once the
    kill-switch is lifted, this call is the same code that will run
    unattended. A regression that would mis-detect a live row shows up
    here rather than at 03:00.
    """
    from app.worker.reconciler import orphan_sweep

    missing = [k for k in ORPHAN_CTX_KEYS if k not in ctx]
    if missing:
        raise AssertionError(f"orphan ctx is missing keys: {missing!r}")
    await orphan_sweep(ctx)
    if label:
        print(f"  ran orphan_sweep ({label})", flush=True)


def _true_when_gone(client, external_id: str):
    """Return a coroutine resolving True once `client.fetch` 404s.

    Shaped for poll_until, which takes a zero-arg factory. A 204/None
    from NirvanaClient.fetch means "gone" — same signal the production
    poll and orphan_sweep read as NirvanaNotFoundError.
    """

    async def check() -> bool:
        try:
            await client.fetch(external_id)
        except Exception:
            return True
        return False

    return check()


async def make_zoho_origin_pair(s, redis, sf, zoho_token: str, subject: str) -> tuple[str, str]:
    """Create a Zoho task and wait for sync_task to link its Nirvana twin.

    Returns (zoho_id, nirvana_id). This is the ONLY shape the sync-origin
    policy allows to exist on both sides — directions 5, 6 and 7 all
    operate on pairs built this way (the D1 pair is reused as a fixture
    for the trash-vs-completion regression guard, but not as a basis for
    fresh sync assertions).

    Bypasses arq's 5-minute result-key TTL on the dedup key
    `arq:result:sync:{zoho_id}` after the pair is observed, so a
    subsequent poll run within the 600s wrapper can re-enqueue
    sync_task. In production the 15-minute cron cadence outpaces the
    300s TTL, so this only matters for the test where everything
    happens in seconds. Without this, every poll enqueue is
    sync_task_dedup_dropped and direction 5 never propagates.
    """
    zid = await create_zoho_task(s, zoho_token, subject)
    await redis.enqueue_job("sync_task", zid, _defer_by=2)
    nid = await poll_until(
        lambda: fetch_sync_state_nirvana_id(sf, zid),
        error_msg=f"Nirvana twin for zoho:{zid} never appeared in sync_state",
    )
    # Clear arq's dedup result key so the next enqueue_sync on the same
    # zoho_id is not dropped. This is test-env plumbing, not a weakening
    # of any assertion — production's 15-min poll cadence never sees
    # a 5-min TTL still warm.
    try:
        await redis.delete(f"arq:result:sync:{zid}")
    except Exception:
        pass
    return zid, nid


async def find_zoho_id_for_nirvana_id(sf, nirvana_id: str) -> str | None:
    """The Zoho id linked to this Nirvana id, or None if there is no link.

    Direction 4's core assertion: this must return None for a Nirvana
    task the user created by hand. A non-None return value IS the
    sync-origin policy violation we are guarding against.
    """
    async with sf() as session:
        result = await session.execute(
            select(SyncState.zoho_task_id).where(
                SyncState.external_task_id == str(nirvana_id),
                SyncState.provider == "nirvana",
            )
        )
        return result.scalar_one_or_none()


async def sync_state_rows_for(zoho_ids, nirvana_ids, sf) -> list[tuple]:
    """Every sync_state row this run is responsible for, as
    (zoho_task_id, external_task_id, provider).

    Used twice: in direction 4 to assert the isolation fixture produced
    no row at all, and in the finally block to verify the cleanup
    removed every row it should have. Empty input lists return [].
    """
    if not zoho_ids and not nirvana_ids:
        return []
    async with sf() as session:
        clauses = []
        if zoho_ids:
            clauses.append(SyncState.zoho_task_id.in_(zoho_ids))
        if nirvana_ids:
            clauses.append(
                SyncState.external_task_id.in_([str(i) for i in nirvana_ids])
            )
        result = await session.execute(
            select(SyncState).where(or_(*clauses))
        )
        return [
            (r.zoho_task_id, r.external_task_id, r.provider)
            for r in result.scalars().all()
        ]


def _poll_zoho_client(access_token: str):
    """The poll reads ctx['zoho_client'] for its terminal-status check and
    its best-effort Subject lookup. A real client is used so the token
    refresh path is exercised too — the live worker would never run the
    poll with a fake client, and the E2E should not either.
    """
    from app.zoho.client import ZohoClient
    return ZohoClient(access_token=access_token)


async def create_zoho_task(s, zoho_token: str, subject: str) -> str:
    """POST a real Zoho task; return new Zoho ID."""
    payload = {
        "Subject": subject,
        "Owner": {"id": s.zoho_user_id},
    }
    async with httpx.AsyncClient(timeout=30) as http:
        r = await http.post(
            f"{ZOHO_EU_BASE_URL}/Tasks",
            headers=_auth_headers(zoho_token),
            json={"data": [payload]},
        )
    r.raise_for_status()
    body = r.json()
    data = body.get("data") or []
    if data and data[0].get("status") == "success":
        return data[0]["details"]["id"]
    raise RuntimeError(f"Zoho POST non-success: {body}")


async def edit_zoho_task(zoho_token: str, zoho_id: str, payload: dict) -> None:
    async with httpx.AsyncClient(timeout=30) as http:
        r = await http.put(
            f"{ZOHO_EU_BASE_URL}/Tasks/{zoho_id}",
            headers=_auth_headers(zoho_token),
            json={"data": [payload]},
        )
    r.raise_for_status()


async def fetch_sync_state_nirvana_id(session_factory, zoho_id: str) -> str | None:
    async with session_factory() as session:
        result = await session.execute(
            select(SyncState.external_task_id).where(
                SyncState.zoho_task_id == zoho_id,
                SyncState.provider == "nirvana",
            )
        )
        return result.scalar_one_or_none()


async def sync_state_external_state(session_factory, zoho_id: str) -> str | None:
    """The provider state recorded for a linked pair, or None if there is no row."""
    async with session_factory() as session:
        result = await session.execute(
            select(SyncState.external_state).where(
                SyncState.zoho_task_id == zoho_id,
            )
        )
        return result.scalar_one_or_none()


def _deletion_report(zoho_task_id: str) -> str | None:
    """The captured email text that reports a deletion of this Zoho task.

    The report is a cycle summary: ONE email per cycle, one block per
    deleted task (task-state-mirroring). The search is for the task's id
    anywhere in the body, so it finds the block regardless of where in the
    cycle summary it landed.
    """
    for params in CAPTURED_EMAILS:
        body = str(params.get("html") or "")
        if zoho_task_id in body:
            return body
    return None


async def nirvana_fetch_title(nirvana: NirvanaClient, nid: str, expected: str | None = None) -> str | None:
    """Return Nirvana task title. If `expected` is set, return None until equal."""
    try:
        task = await nirvana.fetch(nid)
    except Exception:
        return None
    if expected is not None and task.title != expected:
        return None
    return task.title


async def _walk_tasks(nirvana: NirvanaClient, base_args: dict) -> dict[str, dict]:
    """Walk every page of `get_tasks` with the given base args and return id → task.

    `base_args` must contain at least `limit`. Cursor is managed independently
    for each call sequence (different filters do not share cursors).
    """
    found: dict[str, dict] = {}
    cursor: str | None = None
    while True:
        args = dict(base_args)
        if cursor:
            args["cursor"] = cursor
        try:
            result = await nirvana.call_tool("get_tasks", args)
        except Exception:
            return found
        if not isinstance(result, dict):
            break
        for grp in result.get("groups", []) or []:
            for t in grp.get("tasks", []) or []:
                tid = str(t.get("id"))
                if tid:
                    found[tid] = t
        if not result.get("has_more"):
            break
        cursor = result.get("next_cursor")
        if not cursor:
            break
    return found


async def nirvana_get_raw(nirvana: NirvanaClient, nid: str) -> dict | None:
    """Direct hit on Nirvana, walking BOTH the default state and `state='trash'`.

    Nirvana moves completed tasks to the trash state, so a fresh `get_tasks`
    (default state) cannot see them. We walk both states with independent
    cursors and merge results.
    """
    default_walk = await _walk_tasks(nirvana, {"limit": 500})
    if str(nid) in default_walk:
        return default_walk[str(nid)]
    trash_walk = await _walk_tasks(nirvana, {"limit": 500, "state": "trash"})
    return trash_walk.get(str(nid))


async def nirvana_fetch_completed(nirvana: NirvanaClient, nid: str) -> bool | None:
    """Return True once Nirvana task is marked completed, None otherwise.

    Uses nirvana_get_raw to bypass NirvanaClient.fetch()'s tags=["Zoho"] filter
    which silently drops completed tasks from the result. Nirvana's true
    completion indicator is the `done` field — `completed` stays None even
    when a task has been marked done (live probe 2026-10-21).
    """
    task = await nirvana_get_raw(nirvana, nid)
    if task is None:
        return None
    return True if task.get("done") is True else None


async def get_zoho_status(zoho_token: str, zoho_id: str) -> dict | None:
    """Fetch Zoho task — return None if 404 (deleted) or {} on error."""
    async with httpx.AsyncClient(timeout=30) as http:
        r = await http.get(
            f"{ZOHO_EU_BASE_URL}/Tasks/{zoho_id}",
            headers=_auth_headers(zoho_token),
        )
    if r.status_code == 204:
        return None  # Zoho returns 204 for unknown IDs in the GET endpoint
    if r.status_code != 200:
        return None
    body = r.json()
    data = (body.get("data") or [])
    if not data:
        return None
    return data[0]


async def _zoho_status_of(zoho_token: str, zoho_id: str) -> str | None:
    """Current Zoho Status, or None when the task is gone / unreadable.

    Distinct from get_zoho_status, which returns the whole record: this one
    exists so poll_until's truthiness test means "Status has a value", which
    is what direction 5 is waiting for after the poll routes a done Nirvana
    task to complete_zoho_task.
    """
    data = await get_zoho_status(zoho_token, zoho_id)
    return (data or {}).get("Status")


async def find_zoho_id_by_title(zoho_token: str, subject_prefix: str) -> str | None:
    """Search for a Zoho task by subject prefix (utility, used in cleanup)."""
    async with httpx.AsyncClient(timeout=30) as http:
        r = await http.get(
            f"{ZOHO_EU_BASE_URL}/Tasks/search",
            headers=_auth_headers(zoho_token),
            params={"criteria": f"(Subject:starts_with:{subject_prefix})"},
        )
    if r.status_code != 200:
        return None
    body = r.json()
    data = body.get("data") or []
    for d in data:
        sub = (d.get("Subject") or "")
        if sub.startswith(subject_prefix):
            return str(d.get("id"))
    return None


def step(msg: str) -> None:
    print(f"\n=== {msg}", flush=True)


async def run_e2e() -> int:
    s = get_settings()
    configure_logging(s.log_level)

    engine = create_async_engine(s.database_url, pool_pre_ping=True)
    sf = async_sessionmaker(engine, expire_on_commit=False)

    # Record the window this run occupies. The test deliberately drives
    # failures (a deleted task, a 404, a trash cascade); the status page
    # excludes failures inside this window from its verdict, so a test run
    # does not read as a broken service.
    test_started_at = datetime.now(timezone.utc).isoformat()
    try:
        await mark_test_run(sf, test_started_at)
    except Exception as exc:
        print(f"  could not record the test window: {exc}")
    async with sf() as session:
        stored, exp = await load_token_from_kv(session)
    now = datetime.now(timezone.utc)
    if not stored or exp is None or exp <= now:
        zoho_token, new_exp = await refresh_access_token(s)
        async with sf() as session:
            await upsert_kv(session, KV_ACCESS_TOKEN_KEY, zoho_token)
            await upsert_kv(session, KV_EXPIRES_AT_KEY, new_exp.isoformat())
            await session.commit()
    else:
        zoho_token = stored

    task_provider = get_provider(s)
    nirvana = NirvanaClient(pat=s.nirvana_pat)
    redis = await create_pool(RedisSettings.from_dsn(s.redis_url))

    # TASK_PROVIDER preflight — refuse to run directions 4-7 against any
    # config that would silently no-op them. nirvana_poll_sweep() returns
    # immediately when settings.task_provider != "nirvana", and the entire
    # point of those directions is to exercise the active-poll path.
    if s.task_provider != "nirvana":
        print(
            f"[E2E] REFUSING TO RUN — TASK_PROVIDER={s.task_provider!r}, "
            "directions 4-7 require TASK_PROVIDER=nirvana.",
            file=sys.stderr,
        )
        return 1

    # token_state mirrors what settings.py::on_startup populates before
    # any reconciliation cron runs. The poll reads it on its terminal-check
    # and Subject-lookup paths (reconciler.py).
    from app.zoho.state import token_state
    token_state["access_token"] = zoho_token

    poll_ctx = {
        "redis": redis,
        "session_factory": sf,
        "task_provider": task_provider,
        "zoho_client": _poll_zoho_client(zoho_token),
    }

    # orphan_sweep reads the client for EVERY row's own `provider` column,
    # so it needs both provider clients, not just the active one. The todoist
    # client is only ever used to check the 58 legacy todoist rows exist —
    # read-only unless one of them turns out to be an orphan.
    from app.todoist.client import TodoistClient

    orphan_ctx = {
        **poll_ctx,
        "todoist_client": TodoistClient(api_token=s.todoist_api_token),
        "nirvana_client": nirvana,
    }

    # Every id this run creates — used by the finally block to clean up
    # both the external tasks AND every sync_state row this run wrote.
    # Leaving sync_state residue behind is the direct path to a repeat of
    # the 2026-10-20 incident the moment Plan 10-08 lifts the kill-switch.
    created_zoho_ids: list[str] = []
    created_nirvana_ids: list[str] = []

    prefix = f"E2E-NV-{int(time.time())}"
    zoho_id: str | None = None
    nirvana_id: str | None = None

    try:
        # =====================================================================
        # DIRECTION 1: Zoho CREATE → Nirvana CREATE
        # =====================================================================
        step(f"DIRECTION 1 (Zoho → Nirvana CREATE): creating Zoho task with prefix {prefix!r}")
        zoho_id = await create_zoho_task(s, zoho_token, prefix)
        created_zoho_ids.append(zoho_id)
        print(f"  Zoho task created: {zoho_id}")

        step("  enqueuing sync_task...")
        await redis.enqueue_job("sync_task", zoho_id, _defer_by=2)
        print("  waiting up to 60s for Nirvana counterpart to appear in sync_state...")
        nirvana_id = await poll_until(
            lambda: fetch_sync_state_nirvana_id(sf, zoho_id),
            error_msg=f"Nirvana task for zoho:{zoho_id} never appeared in sync_state",
        )
        print(f"  sync_state linked Zoho {zoho_id} → Nirvana {nirvana_id}")

        step("  verifying Nirvana task content (should mirror Zoho Subject)...")
        title = await poll_until(
            lambda: nirvana_fetch_title(nirvana, nirvana_id, expected=prefix),
            error_msg=f"Nirvana task {nirvana_id} never became fetchable or never matched {prefix!r}",
        )
        assert title == prefix, f"Nirvana title mismatch: got {title!r}"
        print(f"  OK — Nirvana title: {title!r}")
        created_nirvana_ids.append(nirvana_id)

        # =====================================================================
        # DIRECTION 2: Zoho UPDATE (subject) → Nirvana UPDATE
        # =====================================================================
        step("DIRECTION 2 (Zoho → Nirvana UPDATE subject)")
        new_subject = f"{prefix}-edited"
        await edit_zoho_task(zoho_token, zoho_id, {"Subject": new_subject})
        await redis.enqueue_job("sync_task", zoho_id, _defer_by=2)
        title2 = await poll_until(
            lambda: nirvana_fetch_title(nirvana, nirvana_id, expected=new_subject),
            timeout_s=60,
            error_msg=f"Nirvana title never updated to {new_subject!r}",
        )
        assert title2 == new_subject, f"Nirvana title not updated: got {title2!r}"
        print(f"  OK — Nirvana title now: {title2!r}")

        # =====================================================================
        # DIRECTION 3: Zoho COMPLETE → Nirvana COMPLETE
        # =====================================================================
        step("DIRECTION 3 (Zoho → Nirvana COMPLETE)")
        # First unmark complete so we can test propagation cleanly — actually
        # just go complete from current state.
        await complete_zoho_task(zoho_id, zoho_token)
        await redis.enqueue_job("sync_task", zoho_id, _defer_by=2)
        completed = await poll_until(
            lambda: nirvana_fetch_completed(nirvana, nirvana_id),
            error_msg="Nirvana task never marked completed",
            timeout_s=60,
        )
        assert completed is True, f"Nirvana did not show completed=True: {completed}"
        print("  OK — Nirvana task is_completed=True")

        # =====================================================================
        # DIRECTION 4 (NEGATIVE): a Nirvana-only task stays isolated.
        #
        # Sync-origin policy, 2026-10-21 (CLAUDE.md top blockquote): only
        # Zoho-created tasks propagate to Nirvana. A task created by hand in
        # Nirvana must NEVER create a Zoho counterpart and must never appear in
        # sync_state.
        #
        # The fixture MUST be created through the raw client (create_tasks) and
        # NOT through task_provider.create() — the latter applies BASE_TAGS
        # ("Expo", "Zoho"), which would tag the fixture and make this test
        # pass while the policy was actually broken. That false green is the
        # same class of bug as the 2026-10-20 incident.
        # =====================================================================
        step("DIRECTION 4 (Nirvana-only task stays isolated — negative test)")
        iso_subject = f"{prefix}-nirvana-only"
        created = await nirvana.create_tasks([{
            "name": iso_subject,
            "state": "inbox",
            "starred": False,
        }])
        from app.nirvana.writer import _extract_created_items
        iso_items = _extract_created_items(created)
        assert iso_items, f"create_tasks returned nothing parseable: {created!r}"
        iso_nirvana_id = str(iso_items[0]["id"])
        created_nirvana_ids.append(iso_nirvana_id)
        print(f"  created untagged Nirvana task (no Zoho tag): {iso_nirvana_id}")

        step("  running the real nirvana_poll_sweep against it ...")
        await run_poll_once(poll_ctx, label="direction 4")

        leaked_zoho_id = await find_zoho_id_for_nirvana_id(sf, iso_nirvana_id)
        assert leaked_zoho_id is None, (
            f"POLICY VIOLATION: Nirvana-only task {iso_nirvana_id} produced Zoho "
            f"counterpart {leaked_zoho_id}. Only Zoho-origin tasks may propagate."
        )
        print(f"  OK — no Zoho counterpart created for {iso_nirvana_id}")

        # Stronger assertion: nothing the poll did could have linked it either.
        leftovers = await sync_state_rows_for([], [iso_nirvana_id], sf)
        assert leftovers == [], f"unexpected sync_state rows for the isolated task: {leftovers!r}"
        print("  OK — sync_state unchanged for the Nirvana-only task")

        # =====================================================================
        # DIRECTION 5: Nirvana COMPLETE -> Zoho terminal Status, via the poll.
        #
        # A fresh Zoho-origin pair. The D1 pair is already completed on the Zoho
        # side, so it cannot demonstrate a fresh terminal-status write.
        # =====================================================================
        step("DIRECTION 5 (Nirvana → Zoho COMPLETE, via the real poll)")
        d5_zoho_id, d5_nirvana_id = await make_zoho_origin_pair(
            s, redis, sf, zoho_token, f"{prefix}-d5"
        )
        created_zoho_ids.append(d5_zoho_id)
        created_nirvana_ids.append(d5_nirvana_id)
        print(f"  Zoho {d5_zoho_id} <-> Nirvana {d5_nirvana_id}")

        await task_provider.complete(str(d5_nirvana_id))
        await run_poll_once(poll_ctx, label="direction 5")

        terminal = s.zoho_terminal_statuses_list[0]
        status_in_zoho = await poll_until(
            lambda: _zoho_status_of(zoho_token, d5_zoho_id),
            timeout_s=60,
            error_msg=f"Zoho {d5_zoho_id} never reached a terminal Status after Nirvana completion",
        )
        assert status_in_zoho == terminal, (
            f"Zoho Status mismatch: got {status_in_zoho!r}, expected {terminal!r}"
        )
        print(f"  OK — Zoho Status = {status_in_zoho!r} (from ZOHO_TERMINAL_STATUSES)")

        # The state the provider reported is recorded on the pair
        # (task-state-mirroring). A completed Nirvana task must be recorded
        # as 'completed' — that record is what tells a later sweep that this
        # task was finished, rather than never seen again.
        recorded = await sync_state_external_state(sf, d5_zoho_id)
        assert recorded == "completed", (
            f"sync_state.external_state for {d5_zoho_id} is {recorded!r}, expected "
            "'completed' — the poll must record the provider state it observed"
        )
        print("  OK — sync_state.external_state = 'completed'")

        # Regression guard for the "trash must not delete completed work" rule:
        # the D1 pair's Nirvana task is done AND trashed by now, so every poll
        # run sees it. If the trash branch regressed to an unconditional delete,
        # Zoho {zoho_id} from direction 1 would be gone by now.
        still_there = await get_zoho_status(zoho_token, zoho_id)
        assert still_there is not None, (
            f"REGRESSION: the D1 Zoho task {zoho_id} was deleted. A task that is "
            "done=True AND trashed must route to a terminal Status, not a delete."
        )
        print(f"  OK — the completed D1 pair's Zoho task {zoho_id} survived the poll")

        # =====================================================================
        # DIRECTION 6: Nirvana TRASH -> Zoho DELETE, via the poll.
        #
        # Own fresh pair, NOT the D5 pair: D5 leaves the Nirvana task
        # `done=True`, and the trash branch (Plan 10-03) routes done+trashed
        # to a terminal Zoho Status — never a deletion. Reusing d5_*
        # would either assert the wrong thing (delete, which the router
        # intentionally refuses) or hide a real bug (a regression to
        # unconditional deletes would silently destroy completed work).
        # A separate, non-completed pair exercises the realistic trash
        # edge the production path actually deletes on.
        #
        # The trash delete is currently behind a Plan 10-03 kill-switch
        # (ZTS_DISABLE_TRASH_DELETE). The production code IS exercised
        # by the poll — the kill-switch branch logs nirvana_trash_delete_disabled
        # and returns None, leaving the row intact. The test asserts the
        # row's actual post-poll state, which equals "preserved by the
        # kill-switch" today and will switch to "deleted" when Plan 10-08
        # lifts the switch. Same fixture, same fixture numbers — only the
        # assertion is conditional on the switch's live value.
        # =====================================================================
        step("DIRECTION 6 (Nirvana → Zoho DELETE, via the real poll)")
        d6_zoho_id, d6_nirvana_id = await make_zoho_origin_pair(
            s, redis, sf, zoho_token, f"{prefix}-d6"
        )
        created_zoho_ids.append(d6_zoho_id)
        created_nirvana_ids.append(d6_nirvana_id)
        await task_provider.delete(str(d6_nirvana_id))
        await run_poll_once(poll_ctx, label="direction 6")

        if s.zts_disable_trash_delete:
            still_there = await get_zoho_status(zoho_token, d6_zoho_id)
            assert still_there is not None, (
                f"REGRESSION: trash-delete kill-switch is ON yet Zoho {d6_zoho_id} "
                "was deleted anyway. The switch protects against a 76-row repeat "
                "of the 2026-10-20 incident; it must hold until Plan 10-08 lifts it."
            )
            print(
                f"  OK — Zoho {d6_zoho_id} preserved "
                "(ZTS_DISABLE_TRASH_DELETE=true; trash-delete branch is a no-op, plan 10-08 lifts it)"
            )
        else:
            deadline = time.monotonic() + 60
            last = "sentinel"
            while time.monotonic() < deadline:
                last = await get_zoho_status(zoho_token, d6_zoho_id)
                if last is None:
                    break
                await asyncio.sleep(2)
            assert last is None, f"Zoho {d6_zoho_id} still present after Nirvana was trashed"
            print(f"  OK — Zoho {d6_zoho_id} deleted after Nirvana {d6_nirvana_id} was trashed")

            # The deletion report must name the task in full: one block per
            # deleted task, carrying the Zoho id, the Nirvana id, the reason
            # and the task's own fields. The operator reads this email to
            # decide whether a deletion was right (task-state-mirroring).
            report = _deletion_report(d6_zoho_id)
            assert report is not None, (
                f"no deletion report named Zoho {d6_zoho_id}. Captured emails: "
                f"{[e.get('subject') for e in CAPTURED_EMAILS]!r}"
            )
            assert d6_nirvana_id in report, (
                f"the deletion report must name the Nirvana id: {report!r}"
            )
            assert "moved to trash" in report, (
                f"the deletion report must state the reason: {report!r}"
            )
            assert "due=" in report and "priority=" in report and "status=" in report, (
                f"the deletion report must carry the full task detail: {report!r}"
            )
            print("  OK — the deletion report names the task in full")

        # =====================================================================
        # DIRECTION 7: Zoho DELETE -> Nirvana DELETE.
        #
        # Uses its own fresh pair. Reusing the D1 pair would make the assertion
        # pass for the wrong reason: its Nirvana task is already trashed, so
        # NirvanaClient.fetch() raises regardless of what the sync did.
        #
        # The Nirvana-side delete is driven by orphan_sweep's two-cycle
        # confirmation (after sync_task observes the Zoho 404). With
        # ZTS_DISABLE_ORPHAN_SWEEP=true (Phase 6's kill-switch, alive since
        # the 2026-10-20 incident), orphan_sweep short-circuits and the
        # Nirvana twin is preserved — the test asserts that preserved state.
        # Plan 10-08 lifts the switch; this direction then drives BOTH
        # confirmation cycles in-process (run_orphan_once) instead of waiting
        # out two hourly cron ticks, so the real delete path is verified
        # either way rather than timing out against a cron that will not fire
        # inside the 600s wrapper.
        # =====================================================================
        step("DIRECTION 7 (Zoho → Nirvana DELETE)")
        d7_zoho_id, d7_nirvana_id = await make_zoho_origin_pair(
            s, redis, sf, zoho_token, f"{prefix}-d7"
        )
        created_zoho_ids.append(d7_zoho_id)
        created_nirvana_ids.append(d7_nirvana_id)

        await delete_zoho_task(d7_zoho_id, zoho_token, notify=False)
        await redis.enqueue_job("sync_task", d7_zoho_id, _defer_by=2)

        # sync_task short-circuits on Zoho 404 (sync_task_zoho_not_found);
        # the Nirvana-side delete is orphan_sweep's job, and with the
        # switch on it never fires. We assert what is actually true under
        # the current switch state.
        await asyncio.sleep(3)  # let the worker dequeue + log sync_task_zoho_not_found
        if s.zts_disable_orphan_sweep:
            # orphan_sweep short-circuited. The sync_state row remains; the
            # Nirvana task is preserved because the kill-switch blocks the
            # only path that would delete it.
            still_fetchable = True
            try:
                await nirvana.fetch(d7_nirvana_id)
            except Exception:
                still_fetchable = False
            assert still_fetchable, (
                f"Nirvana {d7_nirvana_id} is gone even though ZTS_DISABLE_ORPHAN_SWEEP=true; "
                "Zoho delete must NOT propagate to Nirvana while the kill-switch is on."
            )
            print(
                f"  OK — Nirvana {d7_nirvana_id} preserved "
                "(ZTS_DISABLE_ORPHAN_SWEEP=true; orphan-sweep is a no-op, plan 10-08 lifts it)"
            )
        else:
            # The kill-switch is OFF, so orphan_sweep is armed. Its
            # two-cycle confirmation is the ONLY path that deletes the
            # Nirvana twin (sync_task just logs `sync_task_zoho_not_found`
            # and returns), and on cron that is two hours away. Drive both
            # cycles in-process — the same way run_poll_once drives the
            # poll — so this direction verifies the real delete rather than
            # timing out waiting for a cron that will not tick in time.
            #
            # Cycle 1 increments orphan_check_count and logs
            # `orphan_first_cycle`; cycle 2 confirms and calls
            # _handle_orphan, which deletes the Nirvana twin and drops the
            # sync_state row. Asserting the twin is gone AFTER cycle 2 (not
            # between them) is the actual assertion: a regression that
            # deletes on the first miss would still pass, which is why the
            # intermediate fetch below is a hard assert.
            async def d7_nirvana_present():
                try:
                    await nirvana.fetch(d7_nirvana_id)
                    return True
                except Exception:
                    return False

            await run_orphan_once(orphan_ctx, label="direction 7 cycle 1")
            assert await d7_nirvana_present() is True, (
                f"Nirvana {d7_nirvana_id} was deleted on the FIRST missing cycle; "
                "the two-cycle confirmation is the only thing that makes the "
                "lifted orphan_sweep survivable and it must not be skipped."
            )
            await run_orphan_once(orphan_ctx, label="direction 7 cycle 2")

            gone = await poll_until(
                lambda: _true_when_gone(nirvana, d7_nirvana_id),
                timeout_s=30,
                error_msg=f"Nirvana task {d7_nirvana_id} still exists after two orphan cycles",
            )
            assert gone is True
            print(f"  OK — Nirvana {d7_nirvana_id} gone after Zoho {d7_zoho_id} delete")

        # Notification summary. Nothing was sent — the capture above swallows
        # every send — but the delete directions MUST still have produced
        # notifications, otherwise the test has stopped covering the very
        # thing the operator is emailed about.
        print("\n=== NOTIFICATIONS ===")
        print(f"  {len(CAPTURED_EMAILS)} captured, 0 sent")
        for params in CAPTURED_EMAILS:
            print(f"    would have sent: {params.get('subject')}")
        if not s.zts_disable_notifications:
            assert CAPTURED_EMAILS, (
                "REGRESSION: no notification was captured. Either the Resend "
                "capture is not installed — in which case this run emailed the "
                "operator — or the delete directions stopped notifying."
            )

        print("\n=== ALL 7 DIRECTION TESTS PASSED ===")
        return 0

    except AssertionError as e:
        print(f"\n[E2E] FAIL — {e}", file=sys.stderr)
        return 1
    except Exception as e:
        import traceback
        traceback.print_exc()
        print(f"\n[E2E] ERROR — {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    finally:
        print("\n=== CLEANUP ===")

        # 0. Close the test window FIRST, so a failure the worker records
        #    while the cleanup deletes the test's tasks is still attributed
        #    to this run rather than to the service.
        try:
            await close_test_run(sf, test_started_at)
        except Exception as exc:
            print(f"  could not close the test window: {exc}")

        # 1. External tasks first — a live counterpart with no sync_state row
        #    is exactly the shape orphan_sweep looks for.
        for nid in created_nirvana_ids:
            try:
                await task_provider.delete(nid, notify=False)
                print(f"  cleaned Nirvana {nid}")
            except Exception as e:
                print(f"  could not clean Nirvana {nid}: {e}")

        for zid in created_zoho_ids:
            try:
                await delete_zoho_task(zid, zoho_token, notify=False)
                print(f"  cleaned Zoho {zid}")
            except Exception:
                pass

        # 2. sync_state rows LAST, and always. Leaving them behind is the
        #    dangerous part: each run would strand a row whose Zoho task is now
        #    gone, and the instant ZTS_DISABLE_ORPHAN_SWEEP is lifted those rows
        #    become deletion candidates. On 2026-10-20 that path deleted 76 real
        #    tasks. A test must never leave that state behind for the next run.
        try:
            async with sf() as session:
                async with session.begin():
                    removed = 0
                    if created_zoho_ids:
                        res = await session.execute(
                            delete(SyncState).where(
                                SyncState.zoho_task_id.in_(created_zoho_ids)
                            )
                        )
                        removed += res.rowcount or 0
                    if created_nirvana_ids:
                        res = await session.execute(
                            delete(SyncState).where(
                                SyncState.external_task_id.in_(
                                    [str(n) for n in created_nirvana_ids]
                                )
                            )
                        )
                        removed += res.rowcount or 0
            print(f"  cleaned {removed} sync_state row(s) created by this run")
        except Exception as e:
            print(f"  WARNING: could not clean sync_state rows: {e}")

        # 3. Prove the cleanup worked, so a partial failure is visible rather
        #    than silent. A non-empty result here is the exact state that turns
        #    into a deletion storm once the kill-switch is lifted.
        try:
            leftovers = await sync_state_rows_for(created_zoho_ids, created_nirvana_ids, sf)
            if leftovers:
                print(f"  WARNING: sync_state rows still present after cleanup: {leftovers!r}")
        except Exception as e:
            print(f"  (could not verify sync_state cleanup: {e})")

        # 4. How many notifications this run WOULD have sent. Printed on every
        #    path, including a failed one, so a future reader can tell at a
        #    glance whether the run produced operator email.
        print(f"  notifications: {len(CAPTURED_EMAILS)} captured, 0 sent")

        await nirvana.close()
        await task_provider.close()
        await redis.aclose()
        await engine.dispose()


if __name__ == "__main__":
    sys.exit(asyncio.run(run_e2e()))
