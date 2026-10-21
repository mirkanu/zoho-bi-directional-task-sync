---
phase: 10-nirvana-initiated-sync-notification-batching
plan: 03
subsystem: sync-core
tags: [feat, test, direction-6, trash-walk, ordering-guard, kill-switch, sc-3, sync-origin-policy]
requires:
  - phase: 10-02
    provides: "second (is_trashed=True) paginated walk in nirvana_poll_sweep + the events accumulator"
  - phase: 10-05
    provides: "notify: bool = True on all three delete writers, removed dead send_deletion_notification import"
provides:
  - "DIRECTION 6: a linked Nirvana task found in the trash walk deletes its Zoho counterpart in ONE pass and clears sync_state"
  - "Trash is authoritative — the implicit 'trashed -> NirvanaNotFoundError -> orphan_sweep two-cycle detector -> delete' edge no longer exists"
  - "Trashed AND done routes to direction 5 (terminal Zoho Status) instead of a deletion"
  - "ZTS_DISABLE_TRASH_DELETE kill-switch, default DISABLED, so the trash delete path is inert until Plan 10-08 lifts it"
  - "Redis ordering guard zts:processed:{provider}:{external_task_id} (30 min TTL) makes double-processing within a cycle impossible"
affects:
  - app.worker.reconciler (_process_nirvana_task, _handle_orphan, orphan_sweep, nirvana_poll_sweep)
  - app.core.config (ZTS_DISABLE_TRASH_DELETE)
  - tests.unit.test_reconciler + tests.unit.test_orphan_sweep_safeguards
tech-stack:
  added: []
  patterns:
    - "authoritative positive signal beats inferred absence — trash is seen, never inferred from a missing default-walk row"
    - "stamp only when the poll ACTS; a stamp without a decision livelocks the orphan path"
    - "fail open on the de-dup guard, fail closed on nothing — Redis trouble must never block or silently disable a real sync"
key-files:
  created: []
  modified:
    - app/worker/reconciler.py
    - app/core/config.py
    - tests/unit/test_reconciler.py
    - tests/unit/test_orphan_sweep_safeguards.py
key-decisions:
  - "ZTS_DISABLE_ORPHAN_SWEEP guards ONLY orphan_sweep(). It does not reach the poll's trash walk, so the trash delete needed its own switch. Added ZTS_DISABLE_TRASH_DELETE with default True (DISABLED). Without it, deploying this plan arms a DELETE against live Zoho CRM records that no env var can stop."
  - "notify=False on the trash delete. The decision travels back as the returned event string into nirvana_poll_sweep's events accumulator, which Plan 10-06 drains into one send_cycle_summary. notify=True here would re-introduce the per-row flood Plan 10-05 removed from orphan_sweep."
  - "The processed-stamp is written ONLY on the branches that actually act (delete, or completion-route). A stamp with no decision would make the ordering guard stand orphan_sweep down forever for a row nothing ever resolves."
  - "NO DEPLOYMENT from this plan. The trash path lands inert. Plan 10-08 is the designated deployment point and is gated behind a dry-run the user wants to see first."
requirements-completed: [SC-3]
metrics:
  duration_seconds: 840
  task_count: 4
  file_count: 4
  completed_date: 2026-10-21
---

# Phase 10 Plan 03: Direction 6 — Authoritative Nirvana Trash Walk — Summary

**A Nirvana task moved to trash now deletes its linked Zoho task through exactly one code path — the poll's own trash walk — instead of falling through `NirvanaNotFoundError` into `orphan_sweep`'s two-cycle "missing" detector, and a Redis-backed ordering guard makes it impossible for both sweeps to act on the same row in the same cycle.**

## What Shipped

Before this plan there was **no explicit trash edge at all**. It existed implicitly and dangerously: `NirvanaClient.fetch()` filters `tags=["Zoho"]` with no trash awareness, so a trashed task raises `NirvanaNotFoundError`, `orphan_sweep` records "external missing", and two cycles later `_handle_orphan` deletes the Zoho task. That is a *detection failure converted into a deletion* — the identical shape of the 2026-07-28 incident (64 tasks) and the 2026-10-20 incident (76 tasks).

### `_process_nirvana_task` — DIRECTION 6 branch

Placed **after** the `state is None` policy guard and **before** the hash quick-path (a trashed row's hash almost always matches, so it must be handled first).

- **Trashed, not done** → `_fetch_zoho_subject` (best-effort, for the notification name) → `delete_zoho_task(..., notify=False)` → drop the `sync_state` row and write `SyncEvent(action='trash', source='nirvana_trash', detail={... direction: "nirvana_to_zoho_trash"})` in one transaction → log `nirvana_to_zoho_trash` → return an event string into the cycle accumulator.
- **Trashed AND done** → Nirvana auto-trashes on completion, so this is "finished", not "deleted". Logs `nirvana_trash_completed_routed_to_status` and falls through to the normal enqueue path (direction 5 → terminal Zoho Status). Deleting here would destroy real completed work.

Because presence in the trash walk is a **positive** signal (a task is only ever seen as trashed because it came back from the `state="trash"` query — `state` is a query filter, never a response field), the branch can never be triggered by "the default walk didn't return it". That is the property that makes it authoritative.

### `ZTS_DISABLE_TRASH_DELETE` kill-switch — new, default DISABLED

`ZTS_DISABLE_ORPHAN_SWEEP` protects **only** `orphan_sweep()`. It does **not** reach the poll's second walk. Without its own switch, deploying this plan would arm a live DELETE against real Zoho CRM records that no env var could stop. Added to `app/core/config.py`:

```
zts_disable_trash_delete: bool = True   # env: ZTS_DISABLE_TRASH_DELETE
```

While the switch is on, a trashed-but-not-done row is left **completely** untouched — no delete, no sync_state change, and critically **no processed-stamp** — so `orphan_sweep`'s behaviour is byte-identical to today and lifting the switch makes the very next poll tick perform the delete.

### Ordering guard — `zts:processed:{provider}:{external_task_id}`

`nirvana_poll_sweep` runs at `:00/:15/:30/:45`, `orphan_sweep` at `:00`, and `arq`'s `max_jobs=10` lets them run concurrently against the same `sync_state` rows. `_handle_orphan` now returns **before any delete** when the key exists, logging `orphan_skipped_poll_processed`. TTL is 1800s (< the 60-minute `orphan_sweep` cadence), so it is a same-cycle de-dup and never a permanent block.

It **fails open**: a Redis exception, or a ctx with no `"redis"` key, resolves to "not handled" and the sweep proceeds. The two-cycle confirmation in `orphan_sweep` is the real safety net; the guard is only an optimisation.

Stamped from three places: the trash delete, the trash completion-route, the poll's normal enqueue, and the orphan drift-enqueue (so both directions of the overlap are covered).

## Live Triage of the 8 Zoho-tagged Trash Rows (Task 4)

Read-only inspection against the live Nirvana API (`scripts/_inspect_trash_rows.py`, run in an ephemeral `--no-deps` container, deleted afterwards). **Nothing was deployed or restarted.**

| Class | Count | Rows |
|---|---|---|
| `done=True` (auto-trashed on completion → direction 5, terminal Status) | **5** | 4 × `E2E-NV-*-edited` leftovers + `video call with Deamer` (completed 2026-10-06) |
| `done=False` (trashed by hand → deletion) | **3** | `E2E-NV-1792515656`, `E2E-NV-1792572282-nirvana-only`, `mgt: should we offer trial? Austar` |

**Cross-referenced against `sync_state`: of the 8 trashed rows, only 2 have a linked Zoho twin at all** — and **both are `done=True`**:

| Nirvana id | Zoho id | done | Classification |
|---|---|---|---|
| `01a15da2-7609-7779-8066-740e8bb83289` (`E2E-NV-1792572282-edited`) | 741520000018256012 | `True` | → terminal Status, **not** deleted |
| `01a15d89-d270-7eed-9fe7-3d02e9234ede` (`E2E-NV-1792570671-edited`) | 741520000018272007 | `True` | → terminal Status, **not** deleted |

Those two Zoho ids are exactly the known pre-existing residue from the 2026-10-20 incident (they return 204/404). Their Zoho twins are already gone, so `delete_zoho_task`'s 404 idempotence treats them as a no-op rather than an error.

**The single real `done=False` row** — `mgt: should we offer trial? Austar` — has **no `sync_state` row**, so the sync-origin policy gate stops it: no delete, no insert. Same for the other two E2E leftovers.

**Blast radius of lifting the trash switch today: zero Zoho deletions.** `sync_state` currently holds 27 `provider='nirvana'` rows; none of them is a linked, trashed, not-done task. This is the data Plan 10-08's gate needed.

## Deviations from Plan

### Auto-fixed Issues

**1. [Rule 2 - Critical] Added `ZTS_DISABLE_TRASH_DELETE`; the plan shipped an unguarded live delete path.**
- **Found during:** Task 1 pre-implementation review.
- **Issue:** `ZTS_DISABLE_ORPHAN_SWEEP` short-circuits `orphan_sweep()` only — it does not reach `nirvana_poll_sweep`'s second walk. The plan as written would have left the trash walk armed against live Zoho CRM records with no way to turn it off, on a project that has already lost 140 real tasks to two detection failures in this exact shape.
- **Fix:** New `zts_disable_trash_delete: bool = True` (default DISABLED). While on, the row is untouched; lifting it requires a deliberate env change, which Plan 10-08 does under its dry-run gate.
- **Files modified:** `app/core/config.py`, `app/worker/reconciler.py`, `tests/unit/test_reconciler.py`.
- **Commit:** `c4ae447`.
- **Rule 3 note:** the brief instructed preferring a kill-switch only "if the plan does not already specify one". The plan specifies none for this path, so it was added.

**2. [Rule 1 - Bug in test design] Two new tests asserted against a mock that was never patched in.**
- **Found during:** Task 3, first full run.
- **Issue:** Both orphan tests did `mock_delete_zoho = AsyncMock()` and then called `_common_orphan_patches(monkeypatch)`, which creates and patches in its **own** `delete_zoho_task` mock. The assertions ran against an unused object and failed with "Awaited 0 times" while the sweep was in fact deleting correctly (`orphan_resolved` was in the captured logs).
- **Fix:** Take the mock from the helper's return value (`_, mock_delete_zoho, _, _ = _common_orphan_patches(...)`), matching the ~20 existing call sites.
- **Files modified:** `tests/unit/test_reconciler.py`.
- **Commit:** `f50d58c`.

**3. [Rule 2 - Critical] Stamp written only when the poll acts.**
- **Found during:** Task 1 implementation.
- **Issue:** The plan stamped `zts:processed:` at the top of the trash branch, before deciding anything. If the trash branch decided to do nothing (the kill-switch case), the stamp would still be written — and since `nirvana_poll_sweep` re-stamps every 15 minutes while `orphan_sweep` checks at `:00`, `_handle_orphan` would stand down for that row **forever**. A livelock on the orphan path caused by a stamp that recorded no decision.
- **Fix:** The stamp moved into each acting branch (delete branch, completion-route branch). The kill-switch branch returns before any stamp. Pinned by `test_nirvana_poll_sweep_respects_trash_delete_kill_switch`, which asserts `ctx["redis"].set.assert_not_awaited()`.
- **Files modified:** `app/worker/reconciler.py`, `tests/unit/test_reconciler.py`.

**4. [Rule 2 - Critical] `notify=False` on the trash delete.**
- **Found during:** Task 1 implementation.
- **Issue:** The plan called `delete_zoho_task` with its default `notify=True` because it was written before Plan 10-05 landed. Plan 10-05 then threaded `notify` through all three writers precisely so batched callers stop firing one Resend email per row. Shipping `notify=True` here would have produced up to 8 per-row emails and then doubled up with the cycle summary Plan 10-06 adds from the same `events` accumulator.
- **Fix:** `notify=False`; the decision rides the returned event string into `nirvana_poll_sweep`'s existing `events` list, exactly as `_handle_orphan` does today.
- **Files modified:** `app/worker/reconciler.py`.

**5. [Rule 4 avoided → executor directive] No deployment.**
- **Found during:** Task 4 Step 3.
- **Issue:** The plan's Task 4 Steps 3–6 instruct a `docker compose build zoho-sync-worker && docker compose up -d --force-recreate zoho-sync-worker` followed by live log verification. The execution brief explicitly forbids it: Plan 10-08 is the designated deployment point and is gated behind a dry-run the user wants to see first.
- **Resolution:** Steps 1, 2, and 7 were performed (read-only inventory, classification, cleanup). Steps 3–6 were **skipped**. The change lands inert — and with `ZTS_DISABLE_TRASH_DELETE` defaulting to disabled, it would stay inert even if it *were* deployed.
- **Files modified:** none.
- **Consequence for Plan 10-08:** its gate item (c) — "the 8 Zoho-tagged trash rows have been triaged" — is now satisfied with hard data rather than an assumption. The rows are *not* resolved yet; they will resolve on the first poll tick after the switch is lifted.

### Minor count notes (informational)

- `grep -c "await _mark_poll_processed" app/worker/reconciler.py` returns **4**, not the plan's 3. The plan had a single call at the top of the trash branch covering both sub-branches; Deviation 3 split it into one per acting branch. All four call sites are real.
- `grep -c "ORPHAN_PROCESSED_KEY_PREFIX" app/worker/reconciler.py` returns **2** (the constant definition and the `_processed_key` builder), not 1.
- The two-file run reports **54 passed**, not the plan's predicted 43. The plan's arithmetic assumed 10-01/10-02 added only 7 tests to `test_reconciler.py`; Plans 10-01, 10-02 and 10-05 added more. 46 in `test_reconciler.py` + 8 in `test_orphan_sweep_safeguards.py`, all green.
- `test_nirvana_poll_sweep_second_walk_targets_zoho_tagged_trash` (Plan 10-02) still passes unchanged — its `done=True` fixture now takes the completion-route branch and still enqueues, which is the correct behaviour.

### Total deviations

5 (3 production-code corrections, 1 test-setup bug, 1 executor-directive override). **No deviation weakened the safety properties.** Two of them (the kill-switch and the stamp-only-when-acting rule) *strengthen* them.

## Self-Check

| Check | Result |
|-------|--------|
| `grep -c "nirvana_to_zoho_trash" app/worker/reconciler.py` | 2 (log event + SyncEvent detail) — criterion met |
| `grep -c "ORPHAN_PROCESSED_KEY_TTL_SECONDS = 1800" app/worker/reconciler.py` | 1 — criterion met |
| `grep -c "async def _mark_poll_processed" app/worker/reconciler.py` | 1 — criterion met |
| `grep -c "async def _fetch_zoho_subject" app/worker/reconciler.py` | 1 — criterion met |
| `grep -c "nirvana_trash_completed_routed_to_status" app/worker/reconciler.py` | 1 — criterion met |
| `grep -rc "async def create_zoho_task" app/` | 0 (no create path introduced) — criterion met |
| `grep -c 'log.debug("nirvana_poll_sweep_unmatched_task"' app/worker/reconciler.py` | 1 (trash branch sits AFTER the policy gate) — criterion met |
| `grep -c "orphan_skipped_poll_processed" app/worker/reconciler.py` | 1 — criterion met |
| `grep -c "mock_redis.get = AsyncMock(return_value=None)" tests/unit/test_reconciler.py` | 1 — criterion met |
| `grep -c "mock_redis.get = AsyncMock(return_value=None)" tests/unit/test_orphan_sweep_safeguards.py` | 1 — criterion met |
| `grep -c "await _mark_poll_processed" app/worker/reconciler.py` | 4 (plan said 3 — see Minor count notes) |
| All 5 plan-named Task 3 tests present, each `grep -c` = 1 | yes |
| `python3 -c "import ast; ast.parse(open('app/worker/reconciler.py').read())"` | exits 0 |
| `test_reconciler.py` + `test_orphan_sweep_safeguards.py`, env-isolated | 54 passed, 0 failed |
| **Full suite via `/tmp/zts-run-tests.sh`** | **427 passed, 2 failed** (baseline was 419/2 → +8 new tests, zero regressions) |
| Failure names | exactly the 2 documented pre-existing pollution failures: `test_notifications.py::test_sender_overridden_by_env_var`, `test_orphan_sweep_safeguards.py::test_orphan_sweep_first_cycle_threshold_alert_emitted`. **No new failure name.** |
| `ls scripts/_inspect_trash_rows.py` | fails — throwaway inspector deleted — criterion met |
| `grep -n "^ZTS_DISABLE_ORPHAN_SWEEP" /home/services/.env.production` | `true` (line 210, untouched) — criterion met |
| `grep -c "^ZTS_DISABLE_TRASH_DELETE" /home/services/.env.production` | 0 — not set, so the code default (DISABLED) governs |
| `docker compose ps zoho-sync-worker` | `Up 53 minutes`, same image — **not rebuilt, not restarted** |
| `git status --porcelain` | clean |

## Auth Gates

None. The only third-party call was a read-only `get_tasks` against the live Nirvana API from an ephemeral `--no-deps` container, using the PAT already in the worker's environment. No mutation, no new credentials.

## Threat Model Coverage

| Threat ID | Status | How mitigated |
|---|---|---|
| T-10-03-01 (Tampering — trash delete reachable too easily) | mitigated | Reachable only from the `tags=["Zoho"]` trash walk AND requires a matching `sync_state` row (`test_nirvana_poll_sweep_trashed_unlinked_task_stays_isolated`); `done=True` routes away from deletion (`..._done_and_trashed_routes_to_status_not_delete`); the whole branch is behind `ZTS_DISABLE_TRASH_DELETE`, default off |
| T-10-03-02 (Tampering — guard is dead code) | mitigated | Guard returns before ANY delete; TTL pinned under 3600s by `test_orphan_sweep_guard_expires_within_the_hour`; the skip test carries an un-stamped positive control so a vacuous pass is impossible |
| T-10-03-03 (DoS — guard failing closed) | mitigated | `_mark_poll_processed` swallows Redis errors and the guard read swallows them too, both logging a warning; `test_orphan_guard_fails_open_when_redis_unavailable` pins the fail-open direction |
| T-10-03-04 (Repudiation — who deleted what) | mitigated | Every deletion writes `SyncEvent(action='trash', source='nirvana_trash')` with the Nirvana id and the direction string, plus a `nirvana_to_zoho_trash` log line carrying `zoho_task_id` + `nirvana_id` |
| T-10-03-05 (Info disclosure — inspection script) | mitigated | The throwaway inspector printed ids, `done`, `completed_at`, and 70-char truncated names only; never `NIRVANA_PAT` or any other env value. Deleted in Step 7 |

## Threat Flags

None — no new network endpoints, no new auth paths, no file access patterns, and no schema changes. `SyncEvent` rows reuse the existing table with a new `action` value (`'trash'`); `action` is a free-text `String(32)` with no check constraint, so no migration is needed.

The one genuinely new surface is the **irreversible DELETE reachable from the trash walk**, which is why `ZTS_DISABLE_TRASH_DELETE` was added and defaults to disabled. With that switch off, the code path is unreachable in production regardless of what else ships.

## Known Stubs

None.

## Decisions Made

- **One authoritative delete path, enforced positively.** Trash is now *seen* by a dedicated walk, never *inferred* from an absence. The `NirvanaNotFoundError → orphan two-cycle → delete` chain that produced both past incidents no longer has a row to act on, because the trash walk removes the `sync_state` row first.
- **Completed work is never destroyed.** Nirvana auto-trashes on completion, so `trash` alone cannot distinguish "deleted" from "finished". `done=True` routes to a terminal Zoho Status; only `done=False` deletes. This is a deliberate, documented narrowing of the user's stated "delete the Zoho counterparts" intent, made because the alternative destroys a real completed task (`video call with Deamer`).
- **A stamp must record a decision.** Ordering guards that stamp before deciding livelock the path they are supposed to protect. The stamp is written on act, never on no-op.
- **The de-dup guard fails open, always.** Redis is an optimisation here, not a source of truth. Every Redis interaction in the guard is wrapped so that an outage can neither block a sync nor silently disable the orphan sweep.
- **No deployment from this plan.** The worker image was not rebuilt and the container was not restarted. Combined with the kill-switch default, the change is doubly inert.

## Plans Built On / Plans This Enables

**Built on:** Plan 10-02 (the second walk and the `events` accumulator this branch writes into) and Plan 10-05 (the `notify` flag and the removal of the dead `send_deletion_notification` import from this module).

**This enables:**
- **Plan 10-06** — `nirvana_poll_sweep`'s `events` accumulator now receives `deleted Zoho <id> <- Nirvana <id> moved to trash` lines from a real producer, so the poll's `send_cycle_summary` has something to digest.
- **Plan 10-07** — the live E2E direction-6 assertion (Nirvana trash → Zoho delete) now has a code path to exercise, and the E2E leftovers visible in the live trash inventory are the residue of previous runs.
- **Plan 10-08** — the kill-switch lift. Its gate item (c), "the 8 Zoho-tagged trash rows have been triaged", is now satisfied with data: 5 completed (route to terminal Status), 3 hand-trashed (2 E2E leftovers + 1 real task, none of which has a `sync_state` row). The operator must still set `ZTS_DISABLE_TRASH_DELETE=false` at that point — nothing in the codebase or the env file does it today.

## Follow-up Noted, Not Fixed (out of scope)

The 2 residue `sync_state` rows pointing at the already-deleted Zoho tasks 741520000018272007 and 741520000018256012 will keep emitting `sync_task_zoho_not_found` and `nirvana_poll_sweep_terminal_check_failed` every 15 minutes. `sync_task` catches `ZohoNotFoundError`, writes a failure event, and returns without removing the row (`app/worker/jobs.py:152-156`). That is safe, pre-existing behaviour and was explicitly out of scope. A future plan could add "Zoho twin gone → drop the `sync_state` row" as a cleanup rule; that would retire the residue permanently.

---

*Phase: 10-nirvana-initiated-sync-notification-batching*
*Completed: 2026-10-21*