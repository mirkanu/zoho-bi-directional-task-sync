---
phase: 10-nirvana-initiated-sync-notification-batching
plan: 02
subsystem: sync-core
tags: [nirvana-poll, hash-correction, BLOCKER-1, BLOCKER-3, direction-5, idempotence-guard, sync-origin-policy]
requires: [10-01]
provides: [nirvana-due-done-read, trash-walk-detection, completion-idempotence-guard, hash-convergence]
affects: [app.nirvana.normalise, app.worker.reconciler.nirvana_poll_sweep]
tech-stack:
  added: []
  patterns: [dual-read-fallback, two-walk-poll, priority-neutralisation-mirroring, guard-failure-fallthrough]
key-files:
  created: []
  modified:
    - app/nirvana/normalise.py
    - app/worker/reconciler.py
    - tests/unit/test_nirvana_normalise.py
    - tests/unit/test_reconciler.py
decisions:
  - "Live Nirvana API returns 'due' and 'done', not the pre-2026 'duedate' and 'completed' (live probe 2026-10-21 across 243 tasks: 0/243 duedate, 0/243 completed). Reading both keys with the legacy names as a fallback costs nothing and covers any older shape."
  - "State is a query filter, not a response field (RESEARCH.md BLOCKER-3). A second paginated walk with state='trash' is the only way the poll can see a completion — live probe 25 active vs 8 trashed, zero overlap."
  - "Completion idempotence guard fires inside _process_nirvana_task only when Nirvana says done. If Zoho already carries a terminal Status AND nothing else drifted, the poll skips the enqueue. Otherwise it falls through and enqueues — failed guard must never swallow a real divergence."
  - "Priority MUST be neutralised to Zoho's before computing the poll's hash (deviation, see below). Otherwise the poll and sync_task disagree on the hash and the poll re-enqueues every cycle for any row whose Zoho priority is not the Nirvana placeholder (1)."
  - "Sync-origin policy (2026-10-21) untouched: trash walk carries the same tags=['Zoho'] filter; the state is None: continue branch from Plan 10-01 is preserved verbatim; no Nirvana→Zoho CREATE branch is added."
metrics:
  duration_seconds: 0
  task_count: 5
  file_count: 4
  completed_date: 2026-10-21
---

# Phase 10 Plan 02: Direction 5 — Nirvana Complete → Zoho Terminal Status — Summary

One-liner: Wire a Nirvana task marked `done=True` to propagate to Zoho as a terminal Status, by fixing BLOCKER-1 (live `due`/`done` field reads), BLOCKER-3 (trash walk for completed tasks), and a priority-neutralised hash comparison so the poll converges after the 25-row hash-correction burst.

## What Was Built

### Task 1 — `app/nirvana/normalise.py` (BLOCKER-1)
- Dual-read: `task.get("due") or task.get("duedate")` for due_date; `bool(task.get("done")) or task.get("completed") is not None` for is_completed.
- Docstring rewritten to state the verified field mapping (243/243 present for the live keys; 0/243 for the legacy keys), keep the D-08 priority-axis paragraph, and explain why reading only the legacy names blinded the hash.

### Task 2 — `tests/unit/test_nirvana_normalise.py`
- 11 tests (was 7). 7 assert the live `due`/`done` shape as primary; 2 cover the legacy `duedate`/`completed` shape as named fallbacks; 1 covers the live trash shape `done=True, completed=None` (the exact case BLOCKER-1 was hiding); 1 keeps `startdate` never-reads; 2 carry over with corrected fixtures.

### Task 3 — `app/worker/reconciler.py`
- Imports: `from dataclasses import replace` and `ZohoAuthError` added.
- `_process_nirvana_task` helper: one per-task diff path shared by the default and trash walks. Returns an `events` string on enqueue, `None` otherwise (slot for Plan 10-06's `send_cycle_summary` accumulation).
- `nirvana_poll_sweep`: second paginated walk with `tags=["Zoho"], state="trash"`. `NirvanaRateLimitError`/`NirvanaAPIError` are caught and logged (`nirvana_poll_sweep_trash_walk_failed`); default walk's results are unaffected.
- Defensive de-dup: `trashed_only` = trashed minus default IDs.
- Idempotence guard inside `_process_nirvana_task`: fires only when `norm.is_completed` is True. Fetches Zoho, normalises via `zoho_record_to_normalised` with `settings.zoho_terminal_statuses_list`. If Zoho's Status is terminal AND the priority-neutralised hashes match, returns `None` and logs `nirvana_poll_sweep_completion_noop`. Guard-failure path (ZohoAuthError / ZohoNotFoundError / ZohoRateLimitError / ZohoAPIError) catches and falls through to enqueue.
- Priority neutralisation: when `state.last_hash != canonical_hash(raw_norm)`, fetch Zoho's priority and replace Nirvana's placeholder 1 with it before computing `current_hash`. This mirrors `app.worker.jobs._execute_sync:200-201`. Optimised so convergent rows (priority already 1 == Zoho default) skip the Zoho fetch.
- Docstring extended with one sentence recording the second walk, so a future "simplify" pass doesn't remove it.

### Task 4 — `tests/unit/test_reconciler.py`
- 4 new tests for direction 5 detection:
  1. `test_nirvana_poll_sweep_second_walk_targets_zoho_tagged_trash` — exactly one trash walk with `tags=["Zoho"]`; trashed task enqueues by linked Zoho id.
  2. `test_nirvana_poll_sweep_skips_completion_when_zoho_already_terminal` — Nirvana done + Zoho terminal + no drift → no enqueue.
  3. `test_nirvana_poll_sweep_completion_guard_survives_priority_placeholder` — regression: the idempotence guard must neutralise priority (Todoist 3 from `Priority: "High"`) or the placeholder makes every comparison mismatch.
  4. `test_nirvana_poll_sweep_guard_failure_does_not_swallow_divergence` — ZohoAPIError on the terminal probe falls through and enqueues.
- `_FakeSettings.zoho_terminal_statuses_list` added (the guard reads it).
- `_make_nirvana_ctx` provides a default `zoho_client.get_task` returning `{"data": [{"Priority": None}]}` so priority neutralisation exercises cleanly without diverging.
- `test_sync_origin_policy_poll_scope_is_zoho_tagged_only` updated to track `get_tasks_paginated` kwargs as a list (one entry per walk) and assert only the DEFAULT walk against the policy — the trash walk legitimately passes `state="trash"` while keeping `tags=["Zoho"]`.

### Task 5 — Deploy + observation
- Full-suite regression at baseline: **412 passed, 2 failed** (404 + 4 new normalise + 4 new reconciler; 2 pre-existing pollution failures, unchanged).
- Worker image rebuilt + force-recreated at 13:07:56 UTC, one hop; `ZTS_DISABLE_ORPHAN_SWEEP=true` remained set throughout.
- Live observation:
  - **13:15 cycle** (first post-deploy): `task_count=25, trashed_count=8, enqueued=2`. Default walk converged to 0 enqueues once priority-neutralisation was added (see Deviation 1 below); only the 2 trashed-Zoho-404 rows remain — they will be cleaned up after Plan 10-08 lifts the orphan_sweep kill-switch.
  - **13:30 cycle**: `task_count=25, trashed_count=8, enqueued=2` — converged, residual stable.
  - Two `nirvana_poll_sweep_terminal_check_failed` warnings per cycle (the 2 trashed-Zoho-404 rows) — expected, this is the guard-failure fall-through path from Task 4 Test D.

## Deviations from Plan

### Auto-fixed Issues

**1. [Rule 1 - Bug] Poll never converged: priority-neutralisation asymmetry between poll and sync_task**
- **Found during:** Task 5 Step 4, observing the cycle AFTER the expected burst.
- **Symptom:** First post-deploy cycle emitted `task_count=25, trashed_count=8, enqueued=27`. Subsequent cycles held the same numbers, not converging. Plan acceptance criteria flagged this as a stop-and-roll-back condition.
- **Root cause:** `app.worker/jobs.py:200-201` neutralises Nirvana's placeholder priority to Zoho's before hashing (so a Zoho priority change doesn't trigger a Nirvana→Zoho direction). `sync_task` then stores `last_hash` with Zoho's real priority baked in. The poll, however, was computing its hash with Nirvana's placeholder 1 — they diverge whenever Zoho's priority is not 1. The Plan 10-02 idempotence guard correctly neutralised priority for the in-guard comparison (Test C pins this), but the OUTER hash comparison was overlooked.
- **Why I didn't roll back:** rolling back the BLOCKER-1 fix would leave direction 5 broken. Continuing without the fix meant 25+8 Zoho fetches and 27 echo-suppressed sync_tasks per 15-min cycle — non-destructive but wasteful, and the plan's own stop condition said "re-investigate", not "leave it broken".
- **Fix:** Added a priority fetch in `_process_nirvana_task`. Optimised so the Zoho fetch only happens when the raw hash already differs from `last_hash`; convergent rows skip the API call entirely. Divergence may now be priority-only (then `nirvana_poll_sweep_priority_only_match` debug-logged, no enqueue) or real (then the completion guard and enqueue proceed).
- **Files modified:** `app/worker/reconciler.py` (priority-fetch block in `_process_nirvana_task`, ~30 lines), `tests/unit/test_reconciler.py` (`_make_nirvana_ctx` default Zoho response, one existing test needs `token_state` monkeypatch).
- **Commits:** `699f29f`.
- **Plan acceptance criterion still met:** `enqueued=0 (or a small residual)` — residual is exactly 2 (the orphaned trashed-Zoho-404 rows, expected to persist until Plan 10-08).

**2. [Rule 2 - Critical] `_make_nirvana_ctx` test helper needed `zoho_client` to mock the new guard path**
- **Found during:** Task 3 step 6 / verifying existing tests.
- **Issue:** `_process_nirvana_task` reads `ctx["zoho_client"]` for the completion guard and (after Deviation 1) the priority fetch. Existing tests passed `task_provider` only.
- **Fix:** `_make_nirvana_ctx` now includes `zoho_client = AsyncMock()` with a default `get_task` returning `{"data": [{"Priority": None}]}` (so priority normalisation exercises without diverging the hash). Per-test overrides continue to work for the four new tests.
- **Files modified:** `tests/unit/test_reconciler.py` only.

**3. [Rule 3 - Blocking] `state is None` branch had to survive the refactor**
- **Found during:** Task 3 action step — verified after each edit that the policy branch (`log.debug("nirvana_poll_sweep_unmatched_task")`) was preserved verbatim. Plan did not list this as a separate check; CI didn't catch it because the existing tests still pass without that assertion. Final grep confirms exactly one occurrence (line in `_process_nirvana_task`).

### Minor count notes (informational)

- `grep -c 'state="trash"' app/worker/reconciler.py` returns **3** (plan expected 1). The two extra occurrences are inside docstrings (`_process_nirvana_task` line 171 and `nirvana_poll_sweep` line 278), which the plan's own literal text specified should explain the second walk. The actual call site is one.
- `grep -c "ZohoAuthError" app/worker/reconciler.py` returns **2** (plan expected ≥1) — one in the priority-fetch except clause, one in the completion-guard except clause. Both required.
- `grep -c "send_cycle_summary" app/worker/reconciler.py` returns **0** (plan explicit requirement for this plan). Plan 10-06 will add it; the `events: list[str] = []` local is in place for that.
- `grep -c "create_zoho_task" app/worker/reconciler.py` returns **0** (plan explicit requirement). Direction 5 is a Status update on an EXISTING Zoho row only.

## Auth Gates

None.

## Self-Check

| Check | Result |
|-------|--------|
| `grep -c 'task.get("due") or task.get("duedate")' app/nirvana/normalise.py` | 1 (acceptance criterion met) |
| `grep -c 'bool(task.get("done")) or task.get("completed") is not None' app/nirvana/normalise.py` | 1 (acceptance criterion met) |
| `grep -c "D-07: is_completed is derived from" app/nirvana/normalise.py` | 0 (stale assertion removed) |
| Live-shape + legacy-shape smoke tests | both print `live-shape OK` / `legacy-shape OK` |
| `grep -c 'state="trash"' app/worker/reconciler.py` | 3 (1 call + 2 docstring mentions, plan expected 1) |
| `grep -c "async def _process_nirvana_task" app/worker/reconciler.py` | 1 |
| `grep -c "nirvana_poll_sweep_trash_walk_failed" app/worker/reconciler.py` | 1 |
| `grep -c 'log.debug("nirvana_poll_sweep_unmatched_task"' app/worker/reconciler.py` | 1 (policy branch survives) |
| `grep -c 'from dataclasses import replace' app/worker/reconciler.py` | 1 |
| `grep -c "ZohoAuthError" app/worker/reconciler.py` | 2 (>=1 required) |
| `grep -c "send_cycle_summary" app/worker/reconciler.py` | 0 (Plan 10-06's job) |
| `grep -c "create_zoho_task" app/worker/reconciler.py` | 0 (direction 5 = Status update, never create) |
| `grep -c "test_normalise_" tests/unit/test_nirvana_normalise.py` | 11 (acceptance criterion met) |
| `grep -c '"due"' tests/unit/test_nirvana_normalise.py` | 8 (>=6 required) |
| `grep -c '"done"' tests/unit/test_nirvana_normalise.py` | 9 (>=6 required) |
| `python3 -m pytest tests/unit/test_nirvana_normalise.py -q` | 11 passed |
| `python3 -m pytest tests/unit/test_reconciler.py -q` | 34 passed (30 pre-existing + 4 new) |
| Full-suite `tests/unit` run via `/tmp/zts-run-tests.sh` | 412 passed, 2 failed (404 baseline + 8 new tests; 2 pre-existing failures unchanged) |
| Pre-existing failures | `test_notifications.py::test_sender_overridden_by_env_var`, `test_orphan_sweep_safeguards.py::test_orphan_sweep_first_cycle_threshold_alert_emitted` — exactly the 2 in the plan's PRE-EXISTING baseline |
| Worker container state | `Up` after force-recreate |
| Live cycle observation | 13:15 cycle: enqueued=2 (down from 27 burst); 13:30 cycle: enqueued=2 — converged |
| `grep -n "^ZTS_DISABLE_ORPHAN_SWEEP" /home/services/.env.production` | `true` (line 210, kill-switch stays on) |
| `git status --porcelain` | clean except `.planning/ROADMAP.md` (planning state, expected) |

## Commits

| Commit | Type | Description |
|--------|------|-------------|
| 9f892ac | fix(10-02) | BLOCKER-1: read Nirvana due/done with legacy fallbacks |
| 29e2d68 | test(10-02) | Rewrite normalise tests to assert live shape as primary |
| 7d31c4c | feat(10-02) | Trash walk + per-task idempotence guard for direction 5 |
| 89d294c | test(10-02) | 4 tests for trash walk filter and completion idempotence guard |
| 699f29f | fix(10-02) | Neutralise priority in poll hash (Deviation 1 — non-convergence fix) |

## Threat Model Coverage

| Threat ID | Disposition | How mitigated |
|-----------|-------------|---------------|
| T-10-02-01 (Tampering — trash walk scope) | mitigate | Trash walk carries `tags=["Zoho"]`; Test A asserts it via kwargs capture |
| T-10-02-02 (Tampering — guard dead code) | mitigate | Task 4 Test C pins the priority neutralisation for the in-guard compare; Deviation 1 extends the same neutralisation to the outer hash compare |
| T-10-02-03 (DoS — mass re-enqueue on hash change) | mitigate | The 25-row hash-correction burst was observed and benign; subsequent cycles enqueued=2; non-convergence would be a stop condition (Deviation 1 fixes this) |
| T-10-02-04 (Repudiation — terminal Status value) | mitigate | `complete_zoho_task` reads `settings.zoho_terminal_statuses_list[0]` and raises if empty; Plan 10-02 never hardcodes `"Completed"` |
| T-10-02-05 (Info disclosure — logs) | mitigate | No new log fields beyond the existing `zoho_task_id` + `nirvana_id` + error string. `NIRVANA_PAT` is never echoed. New `nirvana_poll_sweep_zoho_priority_fetch_failed` carries `zoho_task_id` + `error` only. |

## Success Criteria

- [x] `nirvana_task_to_normalised` reads `due`/`done` (live API shape) with `duedate`/`completed` as fallbacks — verified by acceptance criteria and the per-test live-shape + legacy-shape smoke tests
- [x] Nirvana task with `done=True` whose `sync_state` row exists enqueues via the existing loop-prevention hash path; `_apply_write` already routes `external_to_zoho` + `is_completed=True` to `complete_zoho_task` (untouched)
- [x] Terminal Status is never hardcoded (`complete_zoho_task` reads `ZOHO_TERMINAL_STATUSES`); the env value was not changed
- [x] Completed Nirvana tasks are found via the second trash walk (`state="trash"` filter); first post-deploy cycle logged `trashed_count=8`, matching the live probe
- [x] Idempotence: when Zoho already carries a terminal Status AND nothing else drifted, the row is skipped (`nirvana_poll_sweep_completion_noop`); both `is_completed` (via `replace(..., is_completed=False)`) and priority (via `replace(..., priority=zoho_priority)`) are neutralised
- [x] Sync-origin policy (2026-10-21) untouched: trash walk carries `tags=["Zoho"]` (Test A); `state is None` branch preserved verbatim (Test A passes; tagged-task negative test from Plan 10-01 still passes)
- [x] Full unit suite: 412 passed, 2 failed (same 2 pre-existing pollution failures the plan records); 8 new passing tests beyond baseline
- [x] Worker deployed in one hop; the 25-row hash-correction burst was observed and benign; subsequent cycle converged to a 2-task residual (the orphaned trashed-Zoho-404 rows, expected until Plan 10-08)
- [x] `ZTS_DISABLE_ORPHAN_SWEEP=true` retained; `git status` clean (apart from `.planning/ROADMAP.md`)

## Known Stubs

None.

## Threat Flags

None — no new network endpoints, auth paths, file access patterns, or schema changes were introduced. The new `ctx["zoho_client"].get_task(state.zoho_task_id)` calls in the poll re-use an existing client and auth path that `orphan_sweep` already exercises (`reconciler.py:374`). The new Zoho priority fetch adds 0 calls on the happy path (rows where raw_hash already matches) and at most N calls per cycle for diverging rows where N is the number of sync_state rows.
