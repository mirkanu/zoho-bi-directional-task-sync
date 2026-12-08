"""Periodic reconciliation cron jobs. SEED-5, SEED-6, SEED-7."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select

from app.core.config import get_settings
from app.core.hash import canonical_hash
from app.core.logging import get_logger
from app.core.notifications import (
    dedupe_recurring_errors_safe,
    is_transient_error,
    notable_events,
    recurring_note,
    send_cycle_summary,
    summarise_events,
    transient_summary,
)
from app.db.models import SyncEvent, SyncState
from app.nirvana.client import NirvanaAPIError, NirvanaNotFoundError, NirvanaRateLimitError
from app.nirvana.normalise import nirvana_task_to_normalised
from app.todoist.client import TodoistAPIError, TodoistNotFoundError, TodoistRateLimitError
from app.todoist.sync_manager import load_sync_token, save_sync_token
from app.worker.enqueue import enqueue_sync
from app.zoho.client import ZohoAPIError, ZohoAuthError, ZohoNotFoundError, ZohoRateLimitError
from app.zoho.normalise import zoho_record_to_normalised
from app.zoho.state import token_state
from app.zoho.token_manager import upsert_kv
from app.zoho.writer import delete_zoho_task

import httpx

log = get_logger(__name__)

KV_RECONCILER_LAST_RUN = "reconciler_last_run"
KV_ORPHAN_SWEEP_LAST_RUN = "orphan_sweep_last_run"
RECONCILE_LOOKBACK_MINUTES = 20

_ZOHO_WEBHOOK_URL = "https://zoho.gsdlabs.dev/webhooks/zoho"
_ZOHO_CHANNEL_ID = "1"


async def renew_zoho_webhook(ctx: dict) -> None:
    """Re-register the Zoho notification channel every 45 min.

    Zoho caps channel_expiry to ~2 hours (bound by the OAuth access token TTL).
    Re-posting with the same channel_id extends the expiry.

    A refused registration is logged and swallowed: the webhook is a
    NOTIFICATION channel, and the sync is carried by the poll sweeps
    (reconcile_sweep and nirvana_poll_sweep, both every 15 minutes) which
    read Zoho and the external provider directly. The 2026-12-05 scope
    reduction makes Zoho refuse this endpoint with
    401 OAUTH_SCOPE_MISMATCH, and failing the renewal would have turned a
    degraded-but-syncing service into a dead one — the same outage the
    metadata path already suffered.
    """
    settings = get_settings()
    access_token = token_state["access_token"]
    payload = {
        "watch": [{
            "channel_id": _ZOHO_CHANNEL_ID,
            "events": ["Tasks.create", "Tasks.edit", "Tasks.delete"],
            "token": "zoho-sync-webhook-token",
            "notify_url": _ZOHO_WEBHOOK_URL,
            "channel_expiry": (
                datetime.now(timezone.utc) + timedelta(hours=2)
            ).strftime("%Y-%m-%dT%H:%M:%S+00:00"),
        }]
    }
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.post(
                "https://www.zohoapis.eu/crm/v6/actions/watch",
                headers={"Authorization": f"Zoho-oauthtoken {access_token}"},
                json=payload,
            )
    except Exception as exc:
        log.warning("zoho_webhook_renewal_failed", error=str(exc))
        return

    try:
        result = resp.json()
    except Exception:
        result = {}

    if resp.status_code >= 400:
        log.warning(
            "zoho_webhook_renewal_failed",
            status_code=resp.status_code,
            response=result,
            hint=(
                "Zoho refused the notification channel. The sync continues on "
                "the 15-minute poll sweeps. A 401 OAUTH_SCOPE_MISMATCH means "
                "the OAuth client's scope no longer covers "
                "ZohoCRM.notifications.CREATE (or .ALL)."
            ),
        )
        return

    if not isinstance(result, dict):
        # A 2xx with an unexpected body shape is still not worth a crash —
        # the webhook is optional. Log it and move on.
        log.warning(
            "zoho_webhook_renewal_failed",
            status_code=resp.status_code,
            response=result,
            hint="Unexpected response shape from the notification channel registration.",
        )
        return

    status = (result.get("watch") or [{}])[0].get("code", "UNKNOWN")
    if status == "SUCCESS":
        log.info("zoho_webhook_renewed")
    else:
        log.warning("zoho_webhook_renewal_failed", response=result)


async def reconcile_sweep(ctx: dict) -> None:
    """Periodic sweep: fetch Zoho modified-since tasks and Todoist incremental delta,
    enqueue sync_task for any task with a hash mismatch. SEED-5, SEED-7.

    Does NOT swallow exceptions — arq cron timeout/retry will handle them.
    """
    redis = ctx["redis"]
    session_factory = ctx["session_factory"]
    zoho_client = ctx["zoho_client"]
    todoist_client = ctx["todoist_client"]

    settings = get_settings()
    since = datetime.now(timezone.utc) - timedelta(minutes=RECONCILE_LOOKBACK_MINUTES)

    log.info("reconcile_sweep_start", since=since.isoformat())

    # Sync client token from global state (proactive_refresh_loop updates token_state only).
    zoho_client.access_token = token_state["access_token"]

    # ------------------------------------------------------------------
    # Zoho side: fetch modified tasks, enqueue on hash mismatch
    # ------------------------------------------------------------------
    zoho_records = await zoho_client.fetch_tasks_modified_since(since, settings.zoho_user_id)

    for record in zoho_records:
        zoho_task_id = str(record.get("id"))
        zoho_norm = zoho_record_to_normalised(record, settings.zoho_terminal_statuses_list)
        zoho_hash = canonical_hash(zoho_norm)

        async with session_factory() as session:
            result = await session.execute(
                select(SyncState).where(SyncState.zoho_task_id == zoho_task_id)
            )
            state = result.scalar_one_or_none()

        if state is None or state.last_hash != zoho_hash:
            log.info("reconcile_zoho_enqueued", zoho_task_id=zoho_task_id)
            await enqueue_sync(redis, zoho_task_id, defer_secs=0, source="reconciler")

    # ------------------------------------------------------------------
    # Todoist side: incremental delta via sync_token
    # ------------------------------------------------------------------
    async with session_factory() as session:
        stored_token = await load_sync_token(session)

    items, new_token = await todoist_client.fetch_sync_delta(
        sync_token=stored_token,
        project_id=settings.todoist_project_id,
    )

    # SEED-7: persist token BEFORE processing items (crash-safe)
    async with session_factory() as session:
        await save_sync_token(session, new_token)

    for item in items:
        if item.get("is_deleted"):
            log.info("reconcile_todoist_deleted_skipped", todoist_id=item.get("id"))
            continue
        todoist_id = str(item.get("id", ""))
        async with session_factory() as session:
            result = await session.execute(
                select(SyncState.zoho_task_id).where(
                    SyncState.external_task_id == todoist_id
                )
            )
            zoho_id = result.scalar_one_or_none()
        if zoho_id is None:
            log.debug("reconcile_todoist_not_in_sync_state", todoist_id=todoist_id)
            continue
        await enqueue_sync(redis, zoho_id, defer_secs=0, source="reconciler")

    # ------------------------------------------------------------------
    # Persist last-run timestamp
    # ------------------------------------------------------------------
    async with session_factory() as session:
        await upsert_kv(session, KV_RECONCILER_LAST_RUN, datetime.now(timezone.utc).isoformat())
        await session.commit()

    log.info(
        "reconcile_sweep_complete",
        zoho_count=len(zoho_records),
        todoist_count=len(items),
    )


KV_NIRVANA_POLL_LAST_RUN = "nirvana_poll_sweep_last_run"
NIRVANA_POLL_PAGE_SIZE = 200  # get_tasks() per-page size (D-04)
NIRVANA_POLL_MAX_PAGES = 25  # safety cap: 5000 Zoho-tagged tasks, defensive only

# ----------------------------------------------------------------------
# Ordering guard between nirvana_poll_sweep (every 15 min) and
# orphan_sweep (hourly). Both fire at :00 and arq runs up to 10 jobs
# concurrently, so without this the same sync_state row can be acted on
# twice in the same cycle. 30 minutes comfortably covers the collision
# window while expiring well before the next hourly orphan_sweep, so this
# is a same-cycle de-dup and NOT a permanent block.
# ----------------------------------------------------------------------
ORPHAN_PROCESSED_KEY_PREFIX = "zts:processed:"
ORPHAN_PROCESSED_KEY_TTL_SECONDS = 1800
TRASH_SOURCE = "nirvana_trash"


def _processed_key(provider: str, external_task_id: str) -> str:
    """Redis key naming one sync_state row as 'handled by the poll this cycle'."""
    return f"{ORPHAN_PROCESSED_KEY_PREFIX}{provider}:{external_task_id}"


async def _mark_poll_processed(ctx: dict, provider: str, external_task_id: str) -> None:
    """Stamp the row so orphan_sweep's _handle_orphan stands down for this
    cycle. Best-effort: a Redis failure must never block the actual sync —
    the guard is a de-dup optimisation, not a correctness dependency."""
    try:
        await ctx["redis"].set(
            _processed_key(provider, external_task_id), "1",
            ex=ORPHAN_PROCESSED_KEY_TTL_SECONDS,
        )
    except Exception as exc:
        log.warning("orphan_processed_stamp_failed", error=str(exc))


async def _fetch_zoho_subject(ctx: dict, zoho_task_id: str) -> str | None:
    """Best-effort Subject lookup, used only to give the deletion email a
    human-readable name. Returns None on any failure — the delete itself
    must not depend on it."""
    try:
        ctx["zoho_client"].access_token = token_state["access_token"]
        response = await ctx["zoho_client"].get_task(zoho_task_id)
        return ((response.get("data") or [{}])[0] or {}).get("Subject")
    except (ZohoAuthError, ZohoNotFoundError, ZohoRateLimitError, ZohoAPIError) as exc:
        log.warning(
            "orphan_subject_lookup_failed", zoho_task_id=zoho_task_id, error=str(exc)
        )
        return None
    except Exception as exc:  # missing ctx key, unexpected shape
        log.warning(
            "orphan_subject_lookup_failed", zoho_task_id=zoho_task_id, error=str(exc)
        )
        return None


async def _process_nirvana_task(
    raw_task: dict,
    *,
    ctx: dict,
    is_trashed: bool,
) -> str | None:
    """Diff one raw Nirvana task against sync_state; enqueue a sync when the
    canonical hash moved. Returns an event string on enqueue, else None.

    `is_trashed=True` marks a task that came from the SECOND walk
    (get_tasks(tags=["Zoho"], state="trash")). Nirvana moves completed tasks
    into trash, so this walk is the only way the poll can see a completion
    (RESEARCH.md BLOCKER-3 — `state` is a QUERY FILTER, never a response
    field, so `task.get("state")` would read None forever).

    Sync-origin policy (2026-10-21): an unlinked task is skipped, never
    created in Zoho. See the comment at the `state is None` branch below
    and Plan 10-01.

    DIRECTION 6 (authoritative trash walk): a task that came from the
    SECOND walk and is NOT done is a deliberate Nirvana delete — its linked
    Zoho task is deleted and the sync_state row removed here, in ONE pass.
    This branch replaces the implicit "trashed -> NirvanaNotFoundError ->
    orphan_sweep's two-cycle missing detector -> deletion" edge, which was
    the same shape as the 2026-07-28 and 2026-10-20 deletion incidents.
    Trash must never be left to the orphan path.
    """
    settings = get_settings()
    redis = ctx["redis"]
    session_factory = ctx["session_factory"]

    nirvana_id = str(raw_task.get("id"))
    norm = nirvana_task_to_normalised(raw_task)

    async with session_factory() as session:
        result = await session.execute(
            select(SyncState).where(
                SyncState.external_task_id == nirvana_id,
                SyncState.provider == "nirvana",
            )
        )
        state = result.scalar_one_or_none()

    if state is None:
        # SYNC ORIGIN POLICY (user-stated 2026-10-21, see CLAUDE.md):
        # a Nirvana task with no sync_state row is NOT ours. It was created in
        # Nirvana, it has no Zoho twin, and it must stay that way — returning
        # here is what stops the poll from ever auto-creating a Zoho task.
        # Together with the tags=["Zoho"] filter above, this is the whole
        # enforcement surface. Do NOT widen the poll scope and do NOT add a
        # Nirvana->Zoho CREATE branch; Plan 10-01 exists to lock this shut and
        # tests/unit/test_reconciler.py holds three negative tests that fail if
        # either guard is removed.
        log.debug("nirvana_poll_sweep_unmatched_task", nirvana_id=nirvana_id)
        return None

    # ------------------------------------------------------------------
    # DIRECTION 6 — authoritative trash walk.
    #
    # `state` is a QUERY FILTER, not a response field (RESEARCH.md
    # BLOCKER-3), so a task is only ever seen as trashed because it came
    # back from the second walk. That makes presence here a positive
    # signal of a deliberate Nirvana delete — never an inference from
    # "the other walk didn't return it". This branch REPLACES the implicit
    # edge (trashed -> NirvanaNotFoundError -> orphan_sweep's two-cycle
    # "missing" detector -> deletion), so a trashed row is normally handled
    # here and not again by orphan_sweep. It is not an absolute exclusivity:
    # if THIS walk errors on a row, orphan_sweep's two-cycle detector remains a
    # live fallback. That is deliberate fail-safe behaviour — a transient
    # failure must not permanently strand a trashed task. What must never
    # happen is both paths racing to delete the same row in the same cycle;
    # the ORPHAN_PROCESSED_KEY_PREFIX stamp is what prevents that.
    # This is the same shape as the 2026-07-28 (64 tasks) and 2026-10-20
    # (76 tasks) incidents: a detection failure converted into a deletion by
    # the two-cycle confirmation.
    #
    # EXCEPTION — done AND trashed. Completing a Nirvana task moves it
    # into trash, so trash alone does not distinguish "deleted" from
    # "finished". A finished task gets a terminal Status in Zoho
    # (direction 5); only a trashed-but-not-done task gets deleted.
    # Deleting on completion would destroy real completed work.
    # ------------------------------------------------------------------
    if is_trashed:
        if norm.is_completed:
            # Direction 5 owns this row. Stamp it so orphan_sweep stands
            # down for the rest of the cycle, then fall through to the
            # normal enqueue path below.
            await _mark_poll_processed(ctx, state.provider, state.external_task_id)
            log.info(
                "nirvana_trash_completed_routed_to_status",
                zoho_task_id=state.zoho_task_id,
                nirvana_id=nirvana_id,
                hint="Nirvana moves completed tasks into trash; routed to direction 5, not deleted.",
            )
        else:
            # Kill-switch for the delete path ITSELF. ZTS_DISABLE_ORPHAN_SWEEP
            # guards only orphan_sweep() — it does NOT reach this branch — so
            # without this switch the trash walk would be a live, armed
            # DELETE against real Zoho CRM records with no env switch able to
            # stop it. Default is DISABLED (safe); Plan 10-08 lifts it under
            # the dry-run gate.
            if settings.zts_disable_trash_delete:
                # Leave the row completely untouched — no stamp, no delete —
                # so orphan_sweep's behaviour is unchanged while the switch
                # is on, and lifting it makes the next poll tick delete.
                log.warning(
                    "nirvana_trash_delete_disabled",
                    zoho_task_id=state.zoho_task_id,
                    nirvana_id=nirvana_id,
                    hint="ZTS_DISABLE_TRASH_DELETE is set; the linked Zoho task was NOT deleted.",
                )
                return None

            await _mark_poll_processed(ctx, state.provider, state.external_task_id)
            access_token = token_state["access_token"]
            zoho_subject = (await _fetch_zoho_subject(ctx, state.zoho_task_id)) or ""
            # notify=False: the per-row email is suppressed and the decision
            # travels back as the returned event string, which lands in
            # nirvana_poll_sweep's `events` accumulator for ONE cycle summary.
            # notify=True here would re-introduce the per-row flood that
            # Plan 10-05 removed from orphan_sweep.
            # delete_zoho_task is idempotent on 404: a twin already gone
            # (the 2026-10-20 residue rows) is a no-op, not an error.
            await delete_zoho_task(
                state.zoho_task_id, access_token,
                task_name=zoho_subject or None, notify=False,
            )

            async with session_factory() as session:
                async with session.begin():
                    row = await session.get(SyncState, state.zoho_task_id)
                    if row is not None:
                        await session.delete(row)
                    session.add(SyncEvent(
                        zoho_task_id=state.zoho_task_id,
                        action="trash",
                        source=TRASH_SOURCE,
                        detail={
                            "external_task_id": nirvana_id,
                            "provider": state.provider,
                            "direction": "nirvana_to_zoho_trash",
                        },
                    ))

            log.info(
                "nirvana_to_zoho_trash",
                zoho_task_id=state.zoho_task_id,
                nirvana_id=nirvana_id,
            )
            return (
                f"deleted Zoho {state.zoho_task_id} "
                f"({zoho_subject or 'untitled'}) <- Nirvana {nirvana_id} "
                f"moved to trash"
            )

    # Quick path: hash matches WITHOUT priority neutralisation. Most cycles
    # this is the convergent case (Nirvana data unchanged AND Zoho priority is
    # the default 1, which matches Nirvana's placeholder). Avoids the Zoho
    # fetch on the happy path.
    raw_hash = canonical_hash(norm)
    if state.last_hash == raw_hash:
        return None

    # Hash diverged. Could be a real Nirvana-side change (title/due/
    # completion drift) OR just a priority-only mismatch — sync_task always
    # stores last_hash with zoho's priority neutralised, so a row whose Zoho
    # priority differs from Nirvana's placeholder 1 will diverge here every
    # cycle even when Nirvana itself hasn't changed. Fetch Zoho's priority to
    # neutralise and recheck. Spotted during Plan 10-02 deploy observation:
    # post-deploy enqueue=27 held steady across cycles instead of converging.
    try:
        ctx["zoho_client"].access_token = token_state["access_token"]
        zoho_resp = await ctx["zoho_client"].get_task(state.zoho_task_id)
        zoho_record = (zoho_resp.get("data") or [{}])[0]
        zoho_norm_for_priority = zoho_record_to_normalised(
            zoho_record, settings.zoho_terminal_statuses_list
        )
        zoho_priority = zoho_norm_for_priority.priority
    except ZohoNotFoundError:
        # The Zoho counterpart is GONE (the API answers 204 for a deleted
        # record). There is nothing to sync into, and this row is not the
        # poll's to resolve: direction 7 — Zoho deleted → Nirvana twin
        # deleted — belongs to orphan_sweep's two-cycle detector.
        #
        # Standing down matters for the ORDERING GUARD too. The stamp at
        # the bottom of this function (30-minute TTL) tells orphan_sweep to
        # stand down for the same row, and the poll would REFRESH that stamp
        # every 15 minutes: last_hash can never converge while the Zoho task
        # is missing, so every cycle takes this same path. The row would be
        # stranded forever and the Nirvana twin would never be cleaned up.
        # (Found by the live E2E: the production poll's 16:45 tick stamped
        # the E2E's own row and blocked its second orphan cycle.)
        log.info(
            "nirvana_poll_sweep_zoho_missing_stand_down",
            zoho_task_id=state.zoho_task_id,
            nirvana_id=nirvana_id,
            hint="Zoho task is gone; orphan_sweep owns the two-cycle cleanup.",
        )
        return None
    except (ZohoAuthError, ZohoRateLimitError, ZohoAPIError) as exc:
        # Fetch failed — fall through with Nirvana's placeholder and enqueue
        # rather than silently drop the row. Sync_task will resolve.
        log.warning(
            "nirvana_poll_sweep_zoho_priority_fetch_failed",
            zoho_task_id=state.zoho_task_id,
            error=str(exc),
        )
        zoho_priority = norm.priority

    current_hash = canonical_hash(replace(norm, priority=zoho_priority))
    if state.last_hash == current_hash:
        # Divergence was priority-only; Nirvana itself didn't drift.
        log.debug(
            "nirvana_poll_sweep_priority_only_match",
            zoho_task_id=state.zoho_task_id,
            nirvana_id=nirvana_id,
        )
        return None

    # ---- IDEMPOTENCE GUARD (direction 5) --------------------------
    # Only consulted when Nirvana says the task is done. If Zoho already
    # carries a terminal Status AND nothing else drifted, there is nothing
    # to write — rewriting would burn a Zoho API call and generate a
    # misleading SyncEvent every cycle.
    #
    # Priority MUST be neutralised to Zoho's before comparing: Nirvana has
    # no priority mapping (2026-07-28 decision), so nirvana_task_to_normalised
    # returns a placeholder that would differ from Zoho's real priority on
    # every single comparison and make this guard permanently dead code.
    # This mirrors app.worker.jobs._execute_sync lines 200-201 exactly.
    if norm.is_completed:
        try:
            ctx["zoho_client"].access_token = token_state["access_token"]
            response = await ctx["zoho_client"].get_task(state.zoho_task_id)
            zoho_norm = zoho_record_to_normalised(
                (response.get("data") or [{}])[0], settings.zoho_terminal_statuses_list
            )
        except ZohoNotFoundError:
            # Same rule as the priority fetch above: a missing Zoho task is
            # not a transient failure, it is the end of the pair. Stand down
            # and leave the row to orphan_sweep — and, crucially, do NOT
            # stamp it as poll-processed.
            log.info(
                "nirvana_poll_sweep_zoho_missing_stand_down",
                zoho_task_id=state.zoho_task_id,
                nirvana_id=nirvana_id,
                hint="Zoho task is gone; orphan_sweep owns the two-cycle cleanup.",
            )
            return None
        except (ZohoAuthError, ZohoRateLimitError, ZohoAPIError) as exc:
            # Never let a failed guard swallow a real divergence — fall
            # through and enqueue. The kill-switch on orphan_sweep is the
            # backstop, not this guard.
            log.warning(
                "nirvana_poll_sweep_terminal_check_failed",
                zoho_task_id=state.zoho_task_id,
                error=str(exc),
            )
        else:
            if zoho_norm.is_completed:
                mirror = replace(norm, is_completed=False, priority=zoho_norm.priority)
                other = replace(zoho_norm, is_completed=False, priority=zoho_norm.priority)
                if canonical_hash(mirror) == canonical_hash(other):
                    log.info(
                        "nirvana_poll_sweep_completion_noop",
                        zoho_task_id=state.zoho_task_id,
                        nirvana_id=nirvana_id,
                    )
                    return None

    log.info(
        "nirvana_poll_sweep_enqueued",
        zoho_task_id=state.zoho_task_id,
        nirvana_id=nirvana_id,
        is_completed=norm.is_completed,
        is_trashed=is_trashed,
    )
    await enqueue_sync(redis, state.zoho_task_id, defer_secs=0, source="nirvana_poll")
    await _mark_poll_processed(ctx, state.provider, state.external_task_id)
    return (
        f"completed Zoho {state.zoho_task_id} <- Nirvana {nirvana_id}"
        if norm.is_completed
        else f"updated Zoho {state.zoho_task_id} <- Nirvana {nirvana_id}"
    )


async def _process_one(
    raw_task: dict,
    ctx: dict,
    *,
    is_trashed: bool,
) -> list[str]:
    """Run _process_nirvana_task for one task, converting any exception into
    an event line. One bad task must never abort the remaining tasks in a
    200-row walk — the sweep would then look clean while silently having
    done nothing."""
    nirvana_id = str(raw_task.get("id"))
    # Nirvana carries the title as "name" (app/nirvana/normalise.py:39). It is
    # here so an error email names the task instead of only a UUID.
    title = (raw_task.get("name") or "").strip()
    try:
        event = await _process_nirvana_task(raw_task, ctx=ctx, is_trashed=is_trashed)
    except Exception as exc:
        # The exception CLASS goes in a bracketed slot at a fixed position
        # right after the prefix. The rest of the line carries user-controlled
        # Zoho Subject text, which may contain colons, brackets and
        # parentheses — so the class has to be recoverable without parsing
        # the rest, and the notification layer classifies on it (transient
        # transport failure vs. a real error; dedup grouping key).
        etype = type(exc).__name__
        msg = str(exc).strip()
        if msg == etype:
            # httpx exceptions stringify to their own class name; repeating it
            # in the message slot adds nothing.
            msg = ""
        detail = f": {msg}" if msg else ""
        log.error(
            "nirvana_poll_sweep_task_failed",
            nirvana_id=nirvana_id,
            error=f"{etype}: {msg}" if msg else etype,
        )
        label = f'"{title}" ' if title else ""
        return [f'ERROR on Nirvana [{etype}] {label}({nirvana_id}){detail}']
    return [event] if event is not None else []


async def nirvana_poll_sweep(ctx: dict) -> None:
    """Nirvana has no webhook equivalent (D-09) — this cron is the ONLY signal for
    Nirvana-side changes. Always registered (Plan 07); no-ops when TASK_PROVIDER
    is not 'nirvana', mirroring the D-13 pattern used for the Todoist webhook route
    so switching providers never requires touching cron registration.

    Poll + diff against sync_state, mirroring reconcile_sweep's Zoho-side diff
    loop. Scoped to tags=["Zoho"] (every sync-managed task carries this tag,
    see app.nirvana.writer.BASE_TAGS) rather than the whole account, and
    paginated via NirvanaClient.get_tasks_paginated — confirmed live
    2026-07-28 that a raw unfiltered single-page scan silently missed tasks
    once the account grew past 200 total items (551 total vs. ~270 active at
    time of writing); the original 200-item "hard cap" assumption from
    RESEARCH.md Pitfall 4 was wrong, offset/has_more pagination is real and
    supported.

    Scope is a policy boundary, not just a performance one: only Zoho-origin
    tasks sync. See the SYNC ORIGIN POLICY comment at the tags filter below
    and the `state is None` branch. Do not widen either.

    A second paginated walk with state="trash" is required, not optional:
    Nirvana moves completed tasks out of the default state, and `state` is a
    query filter rather than a response field (RESEARCH.md BLOCKER-3).

    Tasks found by the trash walk are AUTHORITATIVE deletes, not "missing"
    observations — see the DIRECTION 6 branch in _process_nirvana_task. The
    one exception is a task that is BOTH trashed and done (Nirvana auto-trashes
    on completion): those route to a terminal Zoho Status, never a deletion.

    Notifications: the POLL'S OWN decisions only — enqueues, trash deletes
    and per-task errors — accumulated into `events` and emitted as ONE
    send_cycle_summary per cycle. Writes that sync_task performs later,
    when it consumes those enqueued jobs, are outside this cycle and
    still notify through the writer path; a future plan may batch those
    too, but they are not covered here.
    """
    settings = get_settings()
    if settings.task_provider != "nirvana":
        log.debug("nirvana_poll_sweep_inactive", active_provider=settings.task_provider)
        return

    redis = ctx["redis"]
    session_factory = ctx["session_factory"]
    task_provider = ctx["task_provider"]

    counts = await task_provider.get_task_counts()
    log.info("nirvana_poll_sweep_start", counts=counts)

    # SYNC ORIGIN POLICY (2026-10-21, CLAUDE.md top blockquote +
    # memory `sync-origin-policy.md`): ONLY Zoho-created tasks propagate
    # to Nirvana. A task the user creates by hand in the Nirvana app is
    # intentionally Nirvana-only — personal notes, not personal tasks —
    # and must never create a Zoho counterpart.
    #
    # The `tags=["Zoho"]` filter is what enforces that, and it is NOT a
    # performance optimisation that may be widened. Every task this sync
    # creates carries the tag (app.nirvana.writer.BASE_TAGS), so the filter
    # is exactly the set of "Zoho-originated" tasks. The 218 untagged tasks
    # in the live account (verified 2026-10-21) are correctly invisible here.
    #
    # RESEARCH.md BLOCKER-2 considered and the user REJECTED three
    # widenings on 2026-10-21: (A) tag-based opt-in — that is what this IS;
    # (B) creation-window adoption — would adopt 24 untagged tasks created
    # since 2026-10-01 on the very first run; (C) full-account adoption —
    # would create 218 Zoho tasks at once, structurally identical to the
    # 76-deletion incident of 2026-10-20. Do not re-litigate.
    tasks = await task_provider.get_tasks_paginated(
        page_size=NIRVANA_POLL_PAGE_SIZE, max_pages=NIRVANA_POLL_MAX_PAGES, tags=["Zoho"]
    )
    if len(tasks) >= NIRVANA_POLL_PAGE_SIZE * NIRVANA_POLL_MAX_PAGES:
        log.warning(
            "nirvana_poll_sweep_cap_hit",
            limit=NIRVANA_POLL_PAGE_SIZE * NIRVANA_POLL_MAX_PAGES,
            hint="Zoho-tagged tasks may exceed the pagination safety cap; some may be missed this cycle.",
        )

    # Second walk: trash. `state` is a QUERY FILTER, not a response field
    # (RESEARCH.md BLOCKER-3) — a completed Nirvana task leaves the default
    # walk entirely, so without this the poll would never see a completion.
    # Live probe 2026-10-21: 25 Zoho-tagged active tasks, 8 Zoho-tagged trashed
    # tasks, zero overlap. A failure here must NOT abort the default walk's
    # results, so it is caught and logged.
    try:
        trashed = await task_provider.get_tasks_paginated(
            page_size=NIRVANA_POLL_PAGE_SIZE,
            max_pages=NIRVANA_POLL_MAX_PAGES,
            tags=["Zoho"],
            state="trash",
        )
    except (NirvanaRateLimitError, NirvanaAPIError) as exc:
        trashed = []
        log.warning("nirvana_poll_sweep_trash_walk_failed", error=str(exc))

    # Defensive de-dup: the two walks are disjoint live, but a task that is
    # mid-transition could appear in both. Processing it twice would enqueue
    # twice (harmless — enqueue_sync dedups on sync:{zoho_task_id}) and double-
    # count in the cycle summary that Plan 10-06 adds.
    default_ids = {str(t.get("id")) for t in tasks}
    trashed_only = [t for t in trashed if str(t.get("id")) not in default_ids]

    events: list[str] = []
    for raw_task in tasks:
        events.extend(await _process_one(raw_task, ctx, is_trashed=False))
    for raw_task in trashed_only:
        events.extend(await _process_one(raw_task, ctx, is_trashed=True))

    async with session_factory() as session:
        await upsert_kv(session, KV_NIRVANA_POLL_LAST_RUN, datetime.now(timezone.utc).isoformat())
        await session.commit()

    # ONE email per poll cycle, and only when something was deleted or
    # broke. `events` still holds every line; `notable` is the actionable
    # subset. Filtering HERE rather than inside send_cycle_summary keeps the
    # `enqueued`/`events` structured log below computed from the full list.
    notable = notable_events(events)
    # Transient transport failures (timeouts, connection resets) are noise:
    # the task is skipped this cycle and retried 15 minutes later with no
    # data loss. They are aggregated, and only reach email when enough of
    # them land in one cycle to mean Nirvana was actually unreachable.
    # Everything else is a real error and is deduped by signature, so a
    # recurring failure reports once per 24h instead of once per cycle.
    transient = [e for e in notable if is_transient_error(e)]
    durable = [e for e in notable if not is_transient_error(e)]
    to_email, suppressed = await dedupe_recurring_errors_safe(ctx.get("redis"), durable)
    to_email = [*to_email, *transient_summary(transient)]
    if suppressed and to_email:
        to_email = [*to_email, recurring_note(suppressed)]
    if suppressed:
        log.info("nirvana_poll_sweep_errors_suppressed", count=suppressed)
    await send_cycle_summary(
        "nirvana_poll_sweep",
        to_email,
        summarise_events("nirvana_poll_sweep", to_email),
    )

    # `enqueued` keeps its original meaning (decision lines that resulted in
    # a sync_task enqueue) for log-grep continuity across plan versions;
    # `events` counts ALL accumulated lines (enqueues + trash deletes +
    # ERROR rows), which is what `send_cycle_summary` reports to the user.
    enqueued = sum(1 for e in events if e.startswith(("updated Zoho", "completed Zoho")))
    log.info(
        "nirvana_poll_sweep_complete",
        task_count=len(tasks),
        trashed_count=len(trashed_only),
        enqueued=enqueued,
        events=len(events),
    )


def _provider_client_for_row(ctx: dict, provider: str) -> Any:
    """Select the client matching a sync_state row's OWN `provider` column —
    never the globally active ctx["task_provider"]. Mixed-provider state
    (old provider='todoist' rows coexisting with new provider='nirvana' rows)
    is the normal condition during and after a migration cutover; using the
    wrong client for a row always 404s, and orphan_sweep's two-cycle
    confirmation turns that false-404 into a real deletion. This caused a
    real incident on 2026-07-28 (64 Zoho tasks deleted, recovered from
    Zoho's Recycle Bin) before this fix.
    """
    if provider == "todoist":
        return ctx["todoist_client"]
    if provider == "nirvana":
        return ctx["nirvana_client"]
    # Defensive fallback for any unexpected/legacy provider value — mirrors
    # the pre-fix behavior rather than crashing, but should never trigger in
    # practice since provider is DB-constrained to ('todoist', 'nirvana').
    return ctx["task_provider"]


async def orphan_sweep(ctx: dict) -> None:
    """Hourly sweep: check all sync_state rows for orphaned task pairs.

    Two-cycle confirmation (EDGE-5): first detection increments orphan_check_count;
    second consecutive detection triggers deletion + notification + cleanup.
    Rate-limit errors skip the row (not counted as 404). SEED-6.

    Safeguards added 2026-10-20 after a broken NirvanaClient fed 76 false
    positives into this sweep and the two-cycle confirmation turned them
    into real Zoho deletions (see memory
    `2026-10-20-orphan-sweep-incident`):

    * Hard kill-switch via ZTS_DISABLE_ORPHAN_SWEEP=1 — short-circuits the
      sweep entirely (still persists orphan_sweep_last_run so the
      monitoring dashboard knows it ran). Until the NirvanaClient fix has
      been E2E-verified, keep this on in production.
    * Longer confirm cycle for mixed-provider rows: a row whose `provider`
      doesn't match the currently active provider needs
      zts_orphan_mixed_provider_confirm_cycles (default 3) consecutive
      missing cycles before deletion — protects against using the wrong
      client for the row's own provider (the 2026-07-28 incident root
      cause; see commit `e1df7b3` for the row-provider fix).
    * First-cycle sweep alert: if more than
      zts_orphan_first_cycle_alert_threshold (default 5) rows are flagged
      as first-cycle in a single sweep, log a warning that includes the
      count. Would have caught the 2026-10-20 incident within one sweep
      instead of two.
    """
    session_factory = ctx["session_factory"]
    zoho_client = ctx["zoho_client"]
    settings = get_settings()

    if settings.zts_disable_orphan_sweep:
        log.warning(
            "orphan_sweep_kill_switch_on",
            hint="ZTS_DISABLE_ORPHAN_SWEEP=1; sweep no-op. Persisting last-run timestamp for monitoring.",
        )
        async with session_factory() as session:
            await upsert_kv(
                session,
                KV_ORPHAN_SWEEP_LAST_RUN,
                datetime.now(timezone.utc).isoformat(),
            )
            await session.commit()
        return

    log.info("orphan_sweep_start")

    # Sync client token from global state (proactive_refresh_loop updates token_state only).
    zoho_client.access_token = token_state["access_token"]

    # Load all sync_state rows for the scan
    async with session_factory() as session:
        result = await session.execute(select(SyncState))
        rows = result.scalars().all()

    # Safeguard: count rows that hit their FIRST consecutive-missing cycle
    # this sweep. If that count blows past the configured threshold, emit a
    # warning at the end of the sweep so the operator sees a single,
    # high-signal alert instead of N individual `orphan_first_cycle` lines.
    # The 2026-10-20 incident (76 first-cycle rows in one sweep) would have
    # been caught here within one sweep instead of two.
    first_cycle_count = 0
    matched_provider_first_cycle_count = 0
    events: list[str] = []

    try:
        for state in rows:
            zoho_missing = False
            todoist_missing = False
            # The Zoho task can be missing for two very different reasons, and
            # they need opposite handling:
            #   deleted    — the task is gone (404). Its Nirvana twin is a
            #                leftover and should be removed with it.
            #   reassigned — the task still exists but is now owned by someone
            #                else. The user's Nirvana copy is NOT a leftover;
            #                destroying it loses the user's own task.
            zoho_reassigned = False
            zoho_completed = False
            external_task = None
            zoho_data: dict | None = None
    
            # Safeguard: longer confirm cycle for mixed-provider rows. The active
            # provider might not have a fresh client warm for the inactive
            # provider's API (different auth flow, different rate limit) and the
            # historical failure mode here has been "wrong client always 404s,
            # counters tick, next cycle deletes". Forcing an extra confirmation
            # cycle for those rows is a cheap defence.
            try:
                is_mixed_provider = state.provider != settings.task_provider
            except Exception:
                is_mixed_provider = False
            required_cycles = (
                settings.zts_orphan_mixed_provider_confirm_cycles
                if is_mixed_provider
                else 2
            )
    
            # ------------------------------------------------------------------
            # Zoho check: existence + ownership (EDGE-1 reassignment detection)
            # ------------------------------------------------------------------
            try:
                response = await zoho_client.get_task(state.zoho_task_id)
                data = (response.get("data") or [{}])[0]
                zoho_data = data
                # A Zoho task already in a terminal status (Completed) is a
                # RECORD of finished work, not a leftover to be swept away.
                # See the zoho_completed branch in _handle_orphan.
                zoho_completed = (
                    data.get("Status") in settings.zoho_terminal_statuses_list
                )
                owner_raw = (data.get("Owner") or {}).get("id", "")
                # V5 input validation: ensure str before comparison (T-7-07)
                if not isinstance(owner_raw, str):
                    owner_raw = str(owner_raw) if owner_raw is not None else ""
                if owner_raw != settings.zoho_user_id:
                    zoho_missing = True
                    # EDGE-1: the task still exists but is owned by someone
                    # else. It is NOT a deletion candidate — see zoho_reassigned.
                    zoho_reassigned = True
                    log.warning(
                        "orphan_sweep_zoho_reassigned",
                        zoho_task_id=state.zoho_task_id,
                        new_owner=owner_raw,
                    )
            except ZohoNotFoundError:
                zoho_missing = True
            except (ZohoAuthError, ZohoRateLimitError, ZohoAPIError) as exc:
                # ZohoAuthError MUST be caught here, not just the rate-limit
                # and generic-API branches. It does NOT subclass ZohoAPIError
                # (app/zoho/client.py), so before this it escaped the
                # per-row handler, unwound the whole sweep, and — with the
                # kill-switch lifted — would abort the run that carries the
                # delete authority. A stale in-memory token is the realistic
                # trigger: proactive_refresh_loop sleeps a fixed 50 min while
                # the Zoho token lives 60 min, so the two drift apart and a
                # cron landing near expiry 401s.
                #
                # SKIP is the only safe reading of a 401. Treating it as
                # anything else — crash, or worse, "row is unreadable so it
                # must be gone" — is how a detection failure becomes a
                # deletion. sync_task already self-heals a 401 by refreshing
                # and retrying (jobs.py); the next sweep picks the new token
                # up via token_state.
                log.warning(
                    "orphan_sweep_zoho_api_error",
                    zoho_task_id=state.zoho_task_id,
                    error=str(exc),
                )
                continue  # SKIP — do not count as 404; retry next sweep
    
            # ------------------------------------------------------------------
            # External (Todoist/Nirvana) check: existence
            # ------------------------------------------------------------------
            provider_client = _provider_client_for_row(ctx, state.provider)
            try:
                external_task = await provider_client.fetch(state.external_task_id)
            except (TodoistNotFoundError, NirvanaNotFoundError):
                todoist_missing = True
            except (TodoistRateLimitError, TodoistAPIError, NirvanaRateLimitError, NirvanaAPIError) as exc:
                log.warning(
                    "orphan_sweep_external_api_error",
                    external_task_id=state.external_task_id,
                    error=str(exc),
                )
                continue  # SKIP — do not count as 404; retry next sweep
    
            # ------------------------------------------------------------------
            # Healthy path: both sides present
            # ------------------------------------------------------------------
            if not zoho_missing and not todoist_missing:
                # Recovery: reset orphan_check_count if it was elevated
                if state.orphan_check_count > 0:
                    async with session_factory() as sess:
                        async with sess.begin():
                            locked = await sess.get(SyncState, state.zoho_task_id)
                            if locked is not None:
                                locked.orphan_check_count = 0
    
                # Drift detection: if Zoho hash has diverged from last_hash, re-enqueue sync.
                # `data` is in scope from the Zoho fetch try-block above.
                zoho_norm = zoho_record_to_normalised(data, settings.zoho_terminal_statuses_list)
                zoho_hash = canonical_hash(zoho_norm)
                if zoho_hash != state.last_hash:
                    log.warning(
                        "orphan_sweep_drift_detected",
                        zoho_task_id=state.zoho_task_id,
                        stored_hash_prefix=state.last_hash[:8] if state.last_hash else "None",
                        current_hash_prefix=zoho_hash[:8],
                    )
                    await enqueue_sync(
                        ctx["redis"],
                        state.zoho_task_id,
                        defer_secs=0,
                        source="orphan_drift",
                    )
                    await _mark_poll_processed(
                        ctx, state.provider, state.external_task_id
                    )
                continue
    
            # ------------------------------------------------------------------
            # Two-cycle confirmation (EDGE-5): first detection — increment counter
            # ------------------------------------------------------------------
            if state.orphan_check_count < required_cycles - 1:
                log.warning(
                    "orphan_first_cycle",
                    zoho_task_id=state.zoho_task_id,
                    zoho_missing=zoho_missing,
                    todoist_missing=todoist_missing,
                    provider=state.provider,
                    active_provider=settings.task_provider,
                    required_cycles=required_cycles,
                )
                async with session_factory() as sess:
                    async with sess.begin():
                        locked = await sess.get(SyncState, state.zoho_task_id)
                        if locked is not None:
                            locked.orphan_check_count += 1
                first_cycle_count += 1
                if not is_mixed_provider:
                    matched_provider_first_cycle_count += 1
                events.append(
                    f"first-cycle candidate Zoho {state.zoho_task_id} "
                    f"(provider={state.provider}, required_cycles={required_cycles})"
                )
                continue
    
            # Second consecutive detection → orphan confirmed; handle it
            await _handle_orphan(
                state, zoho_missing, todoist_missing, ctx,
                todoist_task=external_task, zoho_data=zoho_data,
                zoho_reassigned=zoho_reassigned,
                zoho_completed=zoho_completed,
                events=events,
            )
    finally:
        # ONE email per cycle, success or failure. A mid-loop exception
        # must still report the work already done — that is precisely the
        # moment the operator most needs to see it. send_cycle_summary
        # never raises and is silent when `events` is empty (EDGE-6).
        # As in the poll sweep, only deletions / errors / failed deletes
        # are notable; a cycle of first-cycle candidates stays silent.
        notable = notable_events(events)
        # Deletions always reach email — suppressing one would hide real data
        # loss. Recurring failures are deduped by signature so a task that
        # fails to delete every cycle reports once per 24h, not 96 times.
        to_email, suppressed = await dedupe_recurring_errors_safe(ctx.get("redis"), notable)
        if suppressed and to_email:
            to_email = [*to_email, recurring_note(suppressed)]
        if suppressed:
            log.info("orphan_sweep_errors_suppressed", count=suppressed)
        await send_cycle_summary(
            "orphan_sweep",
            to_email,
            summarise_events("orphan_sweep", to_email),
        )

    # ------------------------------------------------------------------
    # Safeguard alert: many first-cycle rows in one sweep is a strong
    # leading indicator of a client bug (the 2026-10-20 NirvanaClient
    # parser broke 76 rows in one sweep). The threshold can be disabled
    # by setting it to 0.
    # ------------------------------------------------------------------
    threshold = settings.zts_orphan_first_cycle_alert_threshold
    if threshold > 0 and first_cycle_count > threshold:
        log.warning(
            "orphan_sweep_first_cycle_threshold_exceeded",
            first_cycle_count=first_cycle_count,
            threshold=threshold,
            matched_provider_first_cycle_count=matched_provider_first_cycle_count,
            hint=(
                "Unexpectedly many rows hit their first missing cycle in one "
                "sweep. Verify both TaskProvider clients are healthy before "
                "the next sweep (next deletion cycle). Consider toggling "
                "ZTS_DISABLE_ORPHAN_SWEEP=1 if this repeats."
            ),
        )

    # ------------------------------------------------------------------
    # Persist last-run timestamp
    # ------------------------------------------------------------------
    async with session_factory() as session:
        await upsert_kv(session, KV_ORPHAN_SWEEP_LAST_RUN, datetime.now(timezone.utc).isoformat())
        await session.commit()

    log.info(
        "orphan_sweep_complete",
        row_count=len(rows),
        first_cycle_count=first_cycle_count,
    )


async def _handle_orphan(
    state: Any,
    zoho_missing: bool,
    todoist_missing: bool,
    ctx: dict,
    todoist_task: Any = None,
    zoho_data: dict | None = None,
    zoho_reassigned: bool = False,
    zoho_completed: bool = False,
    events: list[str] | None = None,
) -> None:
    """Resolve a confirmed orphan pair: drop the sync_state row, log a
    SyncEvent, and — only where a side is genuinely gone — delete the
    counterpart. EDGE-1, EDGE-2, EDGE-6.

    `zoho_reassigned` is the case where the Zoho task still exists but is
    owned by someone else. It is NOT a deletion: the Nirvana twin is the
    user's own task, and destroying it because a colleague picked up the
    Zoho ticket is data loss, not cleanup. That path only drops the link.

    `zoho_completed` is the case where the Zoho task exists and is already
    in a terminal status (Completed). It is ALSO not a deletion: the Nirvana
    twin has already gone, so the Zoho task is the last remaining record of
    finished work. Deleting it would destroy completed work — the exact
    outcome the user's 2026-10-21 decision refused for the trash walk
    ("trash + done" routes to a terminal Status, never a delete). That path
    only drops the link too.

    Per-row email is SUPPRESSED here (notify=False on both deletes): the
    2026-10-20 incident turned 76 rows into 76 individual Resend emails in
    five minutes. Each decision is appended to `events` instead, and
    `orphan_sweep` emits ONE `send_cycle_summary` for the whole cycle.
    `events=None` means no accumulation wanted — every caller except
    `orphan_sweep` keeps the same signature.

    Failed deletes are recorded as FAILED entries in `events`, not as
    "completed" — a swallowed delete must not look like a successful one
    in the cycle summary the operator reads.
    """
    # ------------------------------------------------------------------
    # ORDERING GUARD (Phase 10 plan 03).
    #
    # nirvana_poll_sweep runs at :00,:15,:30,:45 and orphan_sweep at :00, so
    # they collide at the top of every hour; arq's max_jobs=10 lets them run
    # concurrently against the same sync_state rows. When the poll has already
    # acted on a row this cycle (enqueued a sync, or deleted both sides on a
    # trash signal), the orphan path must NOT also act on it — that is how a
    # detection failure becomes a second, conflicting deletion.
    #
    # The stamp expires after 30 minutes, comfortably before the next hourly
    # orphan_sweep, so a genuinely orphaned row is still resolved on schedule.
    # ------------------------------------------------------------------
    redis = ctx.get("redis")
    already_handled = None
    if redis is not None:
        try:
            already_handled = await redis.get(
                _processed_key(state.provider, state.external_task_id)
            )
        except Exception as exc:
            # Redis unavailable: fail OPEN. The guard is a de-dup optimisation;
            # the two-cycle confirmation in orphan_sweep is the real safety net.
            already_handled = None
            log.warning("orphan_processed_check_failed", error=str(exc))

    if already_handled:
        log.info(
            "orphan_skipped_poll_processed",
            zoho_task_id=state.zoho_task_id,
            external_task_id=state.external_task_id,
            provider=state.provider,
        )
        return

    session_factory = ctx["session_factory"]

    if zoho_missing and zoho_reassigned:
        # ------------------------------------------------------------------
        # REASSIGNED, NOT DELETED (EDGE-1, corrected 2026-11-05).
        #
        # The Zoho task still exists — it just belongs to a colleague now.
        # The Nirvana twin is the user's own task and was NOT asked to go
        # anywhere, so deleting it destroys live user data. All this path
        # does is drop the link, so the pair stops being synced.
        #
        # This used to delete the Nirvana twin and email about it, once per
        # occurrence. In the 30 days to 2026-11-05 that destroyed live
        # Nirvana tasks and produced most of the operator's mail. The Zoho
        # tasks involved still existed (verified against the live API).
        #
        # No email: unlinking is non-destructive, expected, and routine. It
        # is recorded in the log and in sync_events for audit.
        # ------------------------------------------------------------------
        log.warning(
            "orphan_unlinked_reassigned",
            zoho_task_id=state.zoho_task_id,
            external_task_id=state.external_task_id,
            provider=state.provider,
        )
        if events is not None:
            events.append(
                f"unlinked Nirvana {state.external_task_id} "
                f"<- Zoho {state.zoho_task_id} reassigned away (Nirvana task kept)"
            )

    elif zoho_missing:
        # Zoho task genuinely gone (404) → delete external counterpart.
        # external_task is a NormalisedTask (task_provider.fetch() already
        # normalises) — use its .title, not a raw SDK object's .content.
        # Must use the client matching THIS row's own provider, not whichever
        # provider is globally active — see _provider_client_for_row.
        task_name = getattr(todoist_task, "title", None) if todoist_task is not None else None
        try:
            provider_client = _provider_client_for_row(ctx, state.provider)
            await provider_client.delete(state.external_task_id, task_name=task_name, notify=False)
            if events is not None:
                events.append(
                    f"deleted Nirvana {state.external_task_id} "
                    f"({task_name or 'untitled'}) "
                    f"<- Zoho {state.zoho_task_id} missing"
                )
        except Exception as exc:
            detail = str(exc).strip() or type(exc).__name__
            log.error(
                "orphan_external_delete_failed",
                external_task_id=state.external_task_id,
                error=detail,
            )
            if events is not None:
                events.append(
                    f"FAILED to delete Nirvana {state.external_task_id} "
                    f"[{type(exc).__name__}]: {detail}"
                )

    if todoist_missing and not zoho_reassigned:
        # Todoist task gone (EDGE-2) → delete Zoho counterpart.
        # Skipped when the Zoho task was reassigned away: it belongs to a
        # colleague now and is not ours to delete.
        # Also skipped when the Zoho task is already in a terminal status:
        # the Nirvana twin has already gone, so the Zoho task is the last
        # remaining record of finished work, and deleting it destroys that
        # work. Same rule the trash walk follows for a completed Nirvana
        # task (direction 5 → terminal Status, never a delete, per the
        # user's 2026-10-21 decision). That case unlinks, like the
        # reassignment case above — the Zoho task stays, the link goes.
        # zoho_data is the live record fetched earlier in the sweep (Subject = task name)
        task_name = (zoho_data or {}).get("Subject")
        if zoho_completed:
            log.warning(
                "orphan_unlinked_completed",
                zoho_task_id=state.zoho_task_id,
                external_task_id=state.external_task_id,
                hint="Zoho task is already in a terminal status; kept as the record of completed work.",
            )
            if events is not None:
                events.append(
                    f"unlinked Zoho {state.zoho_task_id} "
                    f"({task_name or 'untitled'}) "
                    f"<- Nirvana {state.external_task_id} missing "
                    f"(Zoho task kept — already Completed)"
                )
        else:
            try:
                access_token = token_state["access_token"]
                await delete_zoho_task(state.zoho_task_id, access_token, task_name=task_name, notify=False)
                if events is not None:
                    events.append(
                        f"deleted Zoho {state.zoho_task_id} "
                        f"({task_name or 'untitled'}) "
                        f"<- Nirvana {state.external_task_id} missing"
                    )
            except Exception as exc:
                detail = str(exc).strip() or type(exc).__name__
                log.error(
                    "orphan_zoho_delete_failed",
                    zoho_task_id=state.zoho_task_id,
                    error=detail,
                )
                if events is not None:
                    events.append(
                        f"FAILED to delete Zoho {state.zoho_task_id} "
                        f"[{type(exc).__name__}]: {detail}"
                    )

    # Delete sync_state row + log SyncEvent in a single transaction
    async with session_factory() as session:
        async with session.begin():
            row = await session.get(SyncState, state.zoho_task_id)
            if row is not None:
                await session.delete(row)
            session.add(SyncEvent(
                zoho_task_id=state.zoho_task_id,
                action="orphan_unlinked" if (zoho_reassigned or zoho_completed) else "orphan",
                source="reconciler",
                detail={
                    "external_task_id": state.external_task_id,
                    "zoho_missing": zoho_missing,
                    "zoho_reassigned": zoho_reassigned,
                    "zoho_completed": zoho_completed,
                    "todoist_missing": todoist_missing,
                },
            ))

    log.info(
        "orphan_resolved",
        zoho_task_id=state.zoho_task_id,
        zoho_reassigned=zoho_reassigned,
        zoho_completed=zoho_completed,
    )
