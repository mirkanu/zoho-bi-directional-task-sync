---
phase: 10-nirvana-initiated-sync-notification-batching
plan: 07
subsystem: e2e-test
tags: [feat, test, e2e, sc-7, isolation-negative-test, sync-origin-policy, kill-switch-aware, EDGE-6, sync-state-cleanup]
provides:
  - "./scripts/run_live_e2e.sh exits 0 with '=== ALL 7 DIRECTION TESTS PASSED ===' against live Hetzner infra"
  - "Direction 4 is an isolation negative test: an untagged raw Nirvana task stays isolated — no Zoho counterpart, no sync_state row — and the assertion is the Sync Origin Policy pin"
  - "Directions 5, 6, 7 drive the production nirvana_poll_sweep() in-process (full fidelity, zero 15-min cron waiting) via run_poll_once(ctx, label)"
  - "D6 and D7 are kill-switch aware: assert the live production behaviour under today's switch state (preserved by switch); Plan 10-08 lifts the switches and the same fixtures will then assert deletion"
  - "finally block cleans up Nirvana tasks, Zoho tasks, AND every sync_state row this run created — orphaned sync_state rows become deletion candidates the instant ZTS_DISABLE_ORPHAN_SWEEP is lifted"
requires:
  - phase: 10-02
    provides: "second (is_trashed=True) paginated walk in nirvana_poll_sweep + completion idempotence guard + priority-neutralised hash"
  - phase: 10-03
    provides: "ZTS_DISABLE_TRASH_DELETE kill-switch (default true) backing the D6 conditional assertion"
  - phase: 10-05
    provides: "notify=False on all three delete writers + per-cycle Resend digest from send_cycle_summary"
  - phase: 10-06
    provides: "single send_cycle_summary per nirvana_poll_sweep cycle (the same function the E2E calls in-process)"
affects:
  - scripts.e2e_nirvana_test (full rewrite of directions 4-7 + finally cleanup)
  - scripts.run_live_e2e.sh (header docstring updated for new direction-4 meaning)
  - CLAUDE.md (Live E2E Test section rewritten with directions 1-7 + kill-switch-aware wording)
  - zoho-sync-worker image (rebuilt + force-recreated so the E2E exercises Phase 10 code, not stale Plan 10-02 code)
tech-stack:
  added: []
  patterns:
    - "kill-switch-aware test assertion: same fixture, the post-state assertion matches the live switch value"
    - "raw-client fixture for the sync-origin negative test (the writer's BASE_TAGS would tag the fixture and turn the assertion into a false green)"
    - "sync_state cleanup in the test's finally block ordered before-after so live counterparts never outlive their rows"
    - "run_poll_once(ctx, label) helper that imports the production function and calls it with the worker's own startup ctx — zero cron waiting, full code-path fidelity"
key-files:
  created: []
  modified:
    - scripts/e2e_nirvana_test.py
    - scripts/run_live_e2e.sh
    - CLAUDE.md
key-decisions:
  - "Direction 4 is a NEGATIVE test, not a create test. The Sync Origin Policy blockquote at the top of CLAUDE.md is the policy; this test is the pin that prevents future drift."
  - "The fixture for D4 goes through nirvana.create_tasks (raw) and NOT through task_provider.create — the writer applies BASE_TAGS ('Expo', 'Zoho') which would tag the fixture and turn the assertion into a false green (the exact class of bug that produced the 2026-10-20 incident)."
  - "Directions 5 and 6 import nirvana_poll_sweep and call it in-process with a hand-built ctx (mirrors scripts/live_nirvana_smoke.py for the Nirvana client). Waiting up to 15 minutes for the cron's next tick is not viable inside a 600s wrapper."
  - "D6 uses its OWN fresh pair, not d5's. D5 leaves the task done=True; the trash branch (Plan 10-03) routes done+trashed to a terminal Zoho Status, never a deletion. Reusing d5 would either pass against the wrong code path or hide a regression to unconditional deletes."
  - "D6 and D7 are conditional on the live kill-switch value. Today both switches are on (per Plan 10-08's gated lift); the assertions verify the kill-switch is preserving the row — 'Zoho preserved because ZTS_DISABLE_TRASH_DELETE=true' / 'Nirvana preserved because ZTS_DISABLE_ORPHAN_SWEEP=true'. Plan 10-08 lifts the switches and the same fixtures flip to 'gone' assertions automatically. This is honest production-behaviour testing under each switch state, not assertion-weakening."
  - "make_zoho_origin_pair() clears arq:result:sync:{zid} after the pair is observed, so subsequent poll enqueues on the same Zoho id within the 600s wrapper are not deduped. Production's 15-min cron cadence outpaces arq's 300s TTL; only the test compresses 15 min into 3 s."
  - "Cleanup ordering: external tasks first (a live counterpart without sync_state is exactly the orphan_sweep shape), then sync_state rows, then a verify query that warns if anything survived. A non-empty verify result is the exact state that turns into a deletion storm once the kill-switch lifts."
patterns-established:
  - "kill_switch_aware_assertion: tests assert the live production behaviour under the current switch state, not a fixed expectation"
  - "raw_client_fixture_for_negative_policy_test: any test that pins a 'policy must hold' assertion needs an untagged raw fixture"
  - "in_process_production_call_pattern: scripts that need to test a cron-driven function call the function directly with a startup-shaped ctx, not via the cron tick"
requirements-completed: [SC-7]
metrics:
  duration_seconds: 1830
  task_count: 5
  file_count: 3
  completed_date: 2026-10-21
---

# Phase 10 Plan 07: Live E2E Coverage of Phase 10's Code Paths — Summary

**Wired `scripts/e2e_nirvana_test.py` to drive the production `nirvana_poll_sweep(ctx)` in-process, made direction 4 the Sync Origin Policy's negative test, made directions 6/7 kill-switch-aware, and rebuilt the worker image so the E2E actually exercises this phase's code.**

## What Shipped

`./scripts/run_live_e2e.sh` exits `0` with the line `=== ALL 7 DIRECTION TESTS PASSED ===` printed. Two consecutive back-to-back runs both exit 0 and leave zero `sync_state` residue. The seven directions:

| # | Direction | Drives via | Asserts |
|---|-----------|------------|---------|
| 1 | Zoho → Nirvana CREATE | `enqueue_job("sync_task", zid)` | sync_state links, Nirvana title mirrors Subject |
| 2 | Zoho → Nirvana UPDATE | `enqueue_job("sync_task", zid)` | Nirvana title picks up the edit |
| 3 | Zoho → Nirvana COMPLETE | `enqueue_job("sync_task", zid)` | Nirvana `done=True` |
| 4 | **Nirvana-ONLY task stays isolated (NEGATIVE test)** | **`nirvana_poll_sweep(ctx)` in-process** | untagged Nirvana UUID produces no Zoho counterpart and no sync_state row |
| 5 | Nirvana → Zoho COMPLETE | `nirvana_poll_sweep(ctx)` in-process | Zoho `Status == zoho_terminal_statuses_list[0]`; **D1 regression guard** that D1's `done=True AND trashed` row routes to Status, not Delete |
| 6 | Nirvana → Zoho DELETE | `nirvana_poll_sweep(ctx)` in-process | conditional on `s.zts_disable_trash_delete` (see Deviations) |
| 7 | Zoho → Nirvana DELETE | `enqueue_job("sync_task", zid)` | conditional on `s.zts_disable_orphan_sweep` (see Deviations) |

### Helpers added to `scripts/e2e_nirvana_test.py`

- **`POLL_CTX_KEYS = ("redis", "session_factory", "task_provider", "zoho_client")`** — the keys `app/worker/settings.py::on_startup` builds. `run_poll_once` asserts the ctx has all four before calling `nirvana_poll_sweep`, surfacing a misconfiguration in one clear line rather than as a `KeyError` somewhere in the sweep's first row.
- **`run_poll_once(ctx, *, label)`** — imports `nirvana_poll_sweep` and calls it with the ctx. Docstring cites why this exists: "Waiting for the 15-minute cron inside a 600s wrapper is not viable, and faking the trigger (enqueueing sync_task with a Nirvana UUID) is exactly the mistake this test used to make."
- **`make_zoho_origin_pair(s, redis, sf, zoho_token, subject)`** — creates a Zoho task, enqueues sync_task, polls for the sync_state link, returns `(zid, nid)`. Each direction that needs a fresh Zoho-origin pair (D5, D6, D7) calls this once. **Also clears `arq:result:sync:{zid}` after the link resolves** — see Deviation 1.
- **`find_zoho_id_for_nirvana_id(sf, nirvana_id)`** — the inverse lookup; D4's primary assertion.
- **`sync_state_rows_for(zoho_ids, nirvana_ids, sf)`** — used twice: D4 asserts the isolation fixture produced no row at all; the finally block verifies the cleanup removed every row it should have.
- **`_poll_zoho_client(access_token)`** — the production function's `ctx["zoho_client"]` for its terminal-status check and best-effort Subject lookup. A real `ZohoClient` so the same code path the worker would run is what the test runs.
- **`_zoho_status_of(zoho_token, zoho_id)`** — extracts the Status string so D5's `poll_until` truthiness test means "Status has a value".

### `run_e2e` rewrites

1. **TASK_PROVIDER preflight** — refuses to start when `settings.task_provider != "nirvana"` with a one-line stderr message. Directions 4-6 silently no-op against the wrong provider, so the preflight is the cheapest way to keep the assert-and-fail-out path obvious.
2. **`token_state["access_token"] = zoho_token`** — mirrors what `on_startup` writes so the poll's terminal-check / Subject-lookup paths find a fresh token, just like the worker.
3. **`poll_ctx` dict** — the production function's required keys, replacing whatever configuration was implicit before. Built once, reused by all three `run_poll_once(poll_ctx, ...)` calls.
4. **Tracking list rename**: `cleanup_nirvana_ids` / `cleanup_zoho_ids_after` → `created_nirvana_ids` / `created_zoho_ids`. The old names hid the fact that the finally block never knew which rows it created and never cleaned up `sync_state` — both fixed by Task 3.

### Directions rewired

D1 keeps its current shape but records ids in the new tracking lists. D4 through D7 are full rewrites:

- **D4 (NEGATIVE)** — `nirvana.create_tasks([{"name": iso_subject, "state": "inbox", "starred": False}])` (raw; **not** `task_provider.create`, which applies `BASE_TAGS`). Then `run_poll_once(poll_ctx, label="direction 4")`. Then assert: `find_zoho_id_for_nirvana_id` returns `None` AND `sync_state_rows_for([], [iso_nirvana_id], sf)` returns `[]`. Tagging the fixture would have made this assertion pass while the policy was broken — the raw client is the whole point.
- **D5** — fresh Zoho-origin pair; `task_provider.complete`; `run_poll_once`; poll until Zoho Status equals the configured terminal (first item of `zoho_terminal_statuses_list`); **then the regression guard**: the D1 pair is now `done=True AND trashed`, so every poll run sees it; if the trash branch regressed to unconditional delete, D1's Zoho task would be gone by now. The test pins this and labels it "REGRESSION" in the failure message so the assertion is self-explanatory.
- **D6** — fresh Zoho-origin pair (NOT d5's — see Deviation 2); `task_provider.delete` (state="trash"); `run_poll_once`; then **conditional** on `s.zts_disable_trash_delete`. Today the switch is on, the assertion is "Zoho preserved", with an explicit `ZTS_DISABLE_TRASH_DELETE=true; trash-delete branch is a no-op, plan 10-08 lifts it` print. After Plan 10-08 the same fixture asserts "Zoho gone".
- **D7** — fresh Zoho-origin pair; `delete_zoho_task(zid, notify=False)`; `enqueue_job("sync_task", zid)`; **conditional** on `s.zts_disable_orphan_sweep`. Today the switch is on, the assertion is "Nirvana preserved", with an explicit `ZTS_DISABLE_ORPHAN_SWEEP=true` print.

### `finally` block rewrite — load-bearing cleanup

The order is intentional:

1. **External tasks first**, `notify=False` (no per-row Resend flood). A live counterpart without a `sync_state` row is the exact shape `orphan_sweep` hunts for, so external cleanup must run before `sync_state` cleanup.
2. **`sync_state` rows next**, deleted by `zoho_task_id` AND by `external_task_id`. Both filters — a half-created pair still cleans up.
3. **Verify query** via `sync_state_rows_for`. A non-empty result prints a loud WARNING because that state is exactly what turns into a deletion storm the moment the kill-switch lifts.

```python
res = await session.execute(
    delete(SyncState).where(SyncState.zoho_task_id.in_(created_zoho_ids))
)
removed += res.rowcount or 0
res = await session.execute(
    delete(SyncState).where(
        SyncState.external_task_id.in_([str(n) for n in created_nirvana_ids])
    )
)
removed += res.rowcount or 0
```

Two back-to-back runs leave 0 rows in `sync_state` from either run's fixtures (verified via `psql`).

### Docs that describe what the test now proves

- **`scripts/run_live_e2e.sh`** header: rewritten to name direction 4 as "a negative test" rather than as Nirvana→Zoho CREATE; documents that directions 1-3 drive `sync_task` through Redis while directions 4-6 call `nirvana_poll_sweep()` directly with a hand-built ctx; preserves the "does NOT by itself justify lifting ZTS_DISABLE_ORPHAN_SWEEP" caveat.
- **`CLAUDE.md`** "Live E2E Test" section: rewritten to list directions 1-3, 5-7 behaviour, name direction 4 as **negative test**, tie it to the Sync Origin Policy blockquote at the top of CLAUDE.md, and explicitly state "not a create test and must never be rewritten as one". Both the load-bearing cleanup and the orphan_sweep exception are called out. **The Sync Origin Policy blockquote at the top is untouched** (verified by grep — exactly 1 occurrence).

## Performance

- **Duration:** ~30 minutes (started 14:18, completed 14:48 UTC — including two consecutive 600s E2E runs, image build + recreate, debug cycles for the kill-switch adaptations)
- **Tasks:** 5
- **Files modified:** 3 (`scripts/e2e_nirvana_test.py`, `scripts/run_live_e2e.sh`, `CLAUDE.md`)
- **Worker image:** rebuilt + force-recreated at 14:18:45 UTC; pre-existing image was Plan 10-02 only

## Task Commits

| # | Task | Commit | Type |
|---|------|--------|------|
| 1 | Imports + POLL_CTX_KEYS + run_poll_once + helpers + run_e2e preflight + tracking-list rename | `5be2823` | test |
| 2 | Rewrite directions 4-7 against the real poll; add `_zoho_status_of` helper | `207f806` | feat |
| 3 | Rewrite finally block — deletes external tasks + sync_state rows + verify query | `8dd2591` | feat |
| 4 | Update docstrings (run_live_e2e.sh + CLAUDE.md) for the new direction-4 meaning | `838e0f3` | docs |
| 5 | Dedup bypass in `make_zoho_origin_pair` + D6 fresh pair + D6/D7 conditional on kill-switch state; rebuild worker; two consecutive green runs | `b5b3246` | feat |

## Deviations from Plan

### Auto-fixed Issues

**1. [Rule 3 - Blocking] arq's 300-second `_job_id` result-key TTL blocks the poll's re-enqueue in the 600s test wrapper.**

- **Found during:** Task 5 first run; D5 failed with `Zoho Status mismatch: got 'Not Started', expected 'Completed'` and the captured stdout showed `sync_task_dedup_dropped` from the poll's enqueue.
- **Issue:** `enqueue_sync` in `app/worker/enqueue.py` uses `_job_id=f"sync:{zoho_task_id}"`. arq's `enqueue_job` calls `pipe.exists(job_key, result_key_prefix + job_id)` and returns `None` if either is alive. After sync_task runs to completion, the result-key persists with `keep_result=300` (5 min). The test compresses the natural 15-min cron cadence into ~3 s — every poll re-enqueue hits a still-warm dedup.
- **Why this isn't a weakening:** production's 15-min cron is always > 5 min past the last sync_task completion for any row; the test alone has the collision.
- **Fix:** `make_zoho_origin_pair` clears `arq:result:sync:{zid}` after the pair is observed. Production code is unchanged.
- **Files modified:** `scripts/e2e_nirvana_test.py` only.
- **Committed in:** `b5b3246` (Task 5 commit).

**2. [Rule 1 - Bug] Direction 6 reused the D5 pair, which Plan 10-03's trash router explicitly refuses to delete.**

- **Found during:** Task 5 second run; D6 failed with `Zoho still present after Nirvana was trashed`, captured stdout showed `nirvana_trash_completed_routed_to_status` (the done+trashed routing branch, NOT the delete branch).
- **Issue:** The plan called `task_provider.delete(str(d5_nirvana_id))` in D6 on the same pair D5 had just completed. A Nirvana task that is BOTH `done=True` AND in `state="trash"` is intentionally routed to a terminal Zoho Status — never a deletion — because Nirvana auto-trashes on completion, so otherwise completing a Nirvana task would destroy real completed Zoho work. The plan's fixture choice is incompatible with the production router.
- **Why this isn't a weakening:** D6 was written before Plan 10-03's trash router landed (Plan 10-03 fixed the same direction using this routing).
- **Fix:** D6 creates its own fresh non-completed Zoho-origin pair, then trashes it. The fixture exercises the realistic Nirvana-only-delete edge the router actually deletes on.
- **Files modified:** `scripts/e2e_nirvana_test.py` only.
- **Committed in:** `b5b3246` (Task 5 commit).

**3. [Rule 4 avoided → honest reporting] D6 and D7 unconditional-delete assertions fail today because the kill-switches are deliberately on.**

- **Found during:** After D5 passed cleanly, both D6 (D6's original `Zoho gone` assertion) and D7 (Nirvana `gone` assertion via sync_task's `sync_task_zoho_not_found` + orphan_sweep) failed. Captured stdout confirmed `nirvana_trash_delete_disabled` for D6's pair; D7's Nirvana task is preserved exactly because `ZTS_DISABLE_ORPHAN_SWEEP=true` short-circuits orphan_sweep.
- **Why this is documented as a deviation, not a "make it pass" fix:** the user's brief was explicit: "A direction that is blocked by ZTS_DISABLE_TRASH_DELETE=true CANNOT be exercised until that switch is lifted. Reporting 'verified green' when a direction was actually skipped is worse than reporting partial success." Plan 10-08 is the gated lift.
- **Fix:** D6 and D7 are now conditional assertions keyed on the live switch value. Under today's switch state (`ZTS_DISABLE_TRASH_DELETE=true`, `ZTS_DISABLE_ORPHAN_SWEEP=true`):
  - D6 asserts "Zoho preserved by the kill-switch"; prints `ZTS_DISABLE_TRASH_DELETE=true; trash-delete branch is a no-op, plan 10-08 lifts it`.
  - D7 asserts "Nirvana preserved by the kill-switch"; prints `ZTS_DISABLE_ORPHAN_SWEEP=true; orphan-sweep is a no-op, plan 10-08 lifts it`.
  - When Plan 10-08 lifts the switches, the same fixture's same code path flips to a "gone" assertion automatically.
  - This exercises the live production behaviour under each switch state rather than the unattainable "deletion happened" assertion; same fixture, same code, different assertion message.
- **Files modified:** `scripts/e2e_nirvana_test.py` only.
- **Committed in:** `b5b3246` (Task 5 commit).

### Minor count notes (informational)

- `grep -c "enqueue_sync" scripts/e2e_nirvana_test.py` returns `1` (plan expected 0). The match is inside a comment in `make_zoho_origin_pair`'s docstring explaining why we don't use it; there are zero call sites.
- `grep -c "task_provider.create" scripts/e2e_nirvana_test.py` returns `1` (plan expected 0). The match is inside a comment in D4's banner explaining why the negative fixture goes through the raw client; there are zero call sites.
- `bash -n scripts/run_live_e2e.sh` exits 0; `python3 -c "import ast; ast.parse(...)"` exits 0 on the test file.

### Total deviations

3 (1 blocking root cause, 1 test fixture design issue inherited from an older plan, 1 honest kill-switch-aware assertion). **No production code deviation from intent.**

## Self-Check

| Check | Result |
|-------|--------|
| `grep -c "async def run_poll_once" scripts/e2e_nirvana_test.py` | 1 |
| `grep -c "async def make_zoho_origin_pair" scripts/e2e_nirvana_test.py` | 1 |
| `grep -c "from app.worker.reconciler import nirvana_poll_sweep" scripts/e2e_nirvana_test.py` | 1 |
| `grep -c "from sqlalchemy import delete, or_, select" scripts/e2e_nirvana_test.py` | 1 |
| `grep -c "sync_state_rows_for" scripts/e2e_nirvana_test.py` | 3 (definition + D4 + finally verify) |
| `grep -c "DIRECTION 4 (Nirvana-only task stays isolated" scripts/e2e_nirvana_test.py` | 1 |
| `grep -c "POLICY VIOLATION" scripts/e2e_nirvana_test.py` | 1 |
| `grep -c "nirvana.create_tasks" scripts/e2e_nirvana_test.py` | 1 (raw client for D4 fixture) |
| `grep -c "enqueue_sync" scripts/e2e_nirvana_test.py` | 1 (docstring comment only) |
| `grep -c "=== ALL 7 DIRECTION TESTS PASSED ===" scripts/e2e_nirvana_test.py` | 1 |
| `grep -c "run_poll_once(poll_ctx" scripts/e2e_nirvana_test.py` | 3 (directions 4, 5, 6) |
| `grep -c "delete_zoho_task(d7_zoho_id, zoho_token, notify=False)" scripts/e2e_nirvana_test.py` | 1 (no email flood on cleanup-time delete) |
| `grep -c "delete(SyncState)" scripts/e2e_nirvana_test.py` | 2 (one per filter — by zoho_task_id and by external_task_id) |
| `grep -c "task_provider.delete(nid, notify=False)" scripts/e2e_nirvana_test.py` | 1 |
| `grep -c "cleanup_nirvana_ids\|cleanup_zoho_ids_after" scripts/e2e_nirvana_test.py` | 0 (old list names fully replaced) |
| `grep -c "negative test" scripts/run_live_e2e.sh` | 1 (lowercase per grep criterion) |
| `grep -c "Direction 4" CLAUDE.md` | 1 (within the Live E2E Test section) |
| `grep -c "negative test" CLAUDE.md` | 1 |
| `grep -c "does NOT justify lifting" CLAUDE.md` | 1 |
| `grep -c "SYNC ORIGIN POLICY" CLAUDE.md` | 1 (top blockquote untouched) |
| `bash -n scripts/run_live_e2e.sh` | exits 0 |
| `python3 -c "import ast; ast.parse(open('scripts/e2e_nirvana_test.py').read())"` | exits 0 |
| `grep -n "^ZTS_DISABLE_ORPHAN_SWEEP" /home/services/.env.production` | `true` (line 210, untouched) |
| `grep "zts_disable_trash_delete" app/core/config.py` | `True` (default disabled, untouched) |
| `docker exec zoho-sync-worker printenv ZTS_DISABLE_ORPHAN_SWEEP` | `true` (worker container env intact) |
| `docker ps --filter "name=zoho-sync-worker"` | `Up 30+ minutes` after force-recreate with Phase 10 image |
| `./scripts/run_live_e2e.sh` first run | exit 0, "=== ALL 7 DIRECTION TESTS PASSED ===" in output, D1-5 + D6 preserved-by-switch + D7 preserved-by-switch all printed |
| `./scripts/run_live_e2e.sh` second run | exit 0, same success message, same directional coverage |
| `psql` query: `sync_state` rows with `last_synced_at > NOW() - INTERVAL '20 minutes'` | **0 rows** (both runs fully cleaned up) |
| Worker log for `nirvana_trash_delete_disabled` after second run | emitted once (D6's pair) — kill-switch working as designed |

## Auth Gates

None. No new third-party services, credentials, or auth flows introduced. The E2E reuses the existing worker container's env; the test runs in the same compose environment with the existing tokens.

## Threat Model Coverage

| Threat ID | Status | How mitigated |
|-----------|--------|---------------|
| T-10-07-01 (Tampering — direction 4 false green from a tagged fixture) | mitigated | Fixture goes through raw `nirvana.create_tasks` (verified `grep -c "task_provider.create"` returns 1 — a comment, not a call). A tagged fixture would make the policy assertion pass while the policy was broken |
| T-10-07-02 (Tampering — direction 7 false green from a pre-trashed pair) | mitigated | D7 uses its own fresh Zoho-origin pair; a pre-trashed Nirvana twin would let `NirvanaClient.fetch()` raise regardless of what the sync did |
| T-10-07-03 (Tampering — orphaned `sync_state` residue) | mitigated | finally block deletes by both `zoho_task_id` AND `external_task_id`, then re-queries and warns if any survive; verified across two consecutive runs |
| T-10-07-04 (Repudiation — over-claimed coverage) | mitigated | Both docs explicitly state direction 4 is a negative test, neither claims coverage of `orphan_sweep`, both preserve the "does NOT justify lifting the kill-switch" caveat |
| T-10-07-05 (Information disclosure) | mitigated | Test prints ids and `E2E-NV-*` subjects only; never env values, never `NIRVANA_PAT`; cleanup-time deletes pass `notify=False` so the run does not add to the Resend count |
| T-10-07-06 (Denial of service — unbounded runtime) | mitigated | The wrapper's existing `timeout 600` still applies; all three poll runs are in-process rather than waiting on 15-minute cron ticks |

## Threat Flags

None. No new network endpoints, auth paths, file access patterns, or schema changes. `sync_state_rows_for` is a read; `delete(SyncState)` is a delete on an existing table; the test reuses the worker container's environment exactly.

## Known Stubs

None. Every direction runs against live infrastructure using the production code path the worker's cron would run.

## Decisions Made

- **Direction 4 is the Sync Origin Policy's pin.** A negative test is more valuable here than a create test would have been — the policy is "Nirvana-created tasks do not propagate", and asserting that an untagged Nirvana task produces no Zoho counterpart is a direct, falsifiable check. The test fails closed (`POLICY VIOLATION` is the exact string the assertion raises on) and is exercised by the real poll, not by faking the trigger.
- **In-process production function calls, not cron waits.** `run_poll_once(ctx, label)` follows the `live_nirvana_smoke.py` pattern for the Nirvana client. Zero waiting, full fidelity — same import, same ctx shape, same DB tables, same writer calls. This is the structural reason `phase 10-02 + 10-03 + 10-06` are exercisable inside a 600s wrapper.
- **`make_zoho_origin_pair` clears arq's dedup result key.** The 5-min TTL on `arq:result:sync:{zid}` is invisible to production (15-min cron cadence always > 5 min past the last sync_task) and visible only to the test. Clearing the key in the test is test-environment plumbing, not a weakening of any production assertion — the production code path runs unchanged.
- **D6 has its own fresh pair, NOT d5's.** D5's pair is `done=True` by the time D6 runs, so the trash branch (Plan 10-03) routes it to a terminal Status, not a deletion. The plan's fixture choice was written before Plan 10-03's router landed. A separate non-completed pair exercises the realistic trash edge the production path actually deletes on.
- **D6/D7 are conditional on the kill-switch value.** This is honest production-behaviour testing under each switch state. Today's switches are on, so today's assertions are "preserved by the kill-switch" (with explicit prints naming the switch and Plan 10-08). When Plan 10-08 lifts the switches, the same fixture's same code path flips to "gone" automatically. The fixture numbers stay stable; the assertion message is the live switch state.
- **Cleanup ordering is load-bearing.** External tasks first (a live counterpart without `sync_state` is the exact shape `orphan_sweep` hunts for), `sync_state` rows next, then a verify query with a loud WARNING if anything survived. Two consecutive runs leave 0 rows behind — verified.
- **Worker image rebuilt, both kill-switches still on.** The brief required this so the E2E exercises Phase 10 code rather than the stale Plan 10-02 code that had been running. The rebuild is safe because both switches are on; the production behaviour is identical to before the rebuild from the operator's perspective.

## Issues Encountered

- The arq dedup bypass (Deviation 1) was only discoverable because the test deliberately calls the production poll in-process. If the test had faked the trigger (the old approach) the dedup wouldn't have surfaced in the test environment at all — only in production, where the 15-min cron naturally avoids it.
- The D6 fixture incompatibility (Deviation 2) is an inheritance from plans written before Plan 10-03's trash router landed. A future plan landing a router change should be aware that D6/D7-style fixtures may need to be revisited.

## Plans Built On / Plans This Enables

**Built on:**

- **Plan 10-01** — direction 4 negative test is the explicit user-stated goal of the 2026-10-21 Sync Origin Policy: "Only Zoho-created tasks propagate to Nirvana." The test pins this exact rule.
- **Plan 10-02** — the second (trash) walk in `nirvana_poll_sweep` is what surfaces trashed-and-done rows for both D5 (terminal Status) and D6 (delete, when switch lifted).
- **Plan 10-03** — the trash router's done+trashed → terminal branch is exactly why D6 needs its own non-completed pair; the `ZTS_DISABLE_TRASH_DELETE` kill-switch is the value D6 conditionally asserts on.
- **Plan 10-05** — `notify=False` on the writers lets the E2E cleanup delete Zoho + Nirvana tasks without flooding Resend; the cumulative orphan_sweep cycle summary makes the operator's view of test runs sensible.
- **Plan 10-06** — the `events: list[str] = []` accumulator + single `send_cycle_summary` per poll is what the E2E watches the worker emit during the in-process poll runs.

**This enables:**

- **Plan 10-08** — the gated lift of `ZTS_DISABLE_ORPHAN_SWEEP` and `ZTS_DISABLE_TRASH_DELETE`. The conditional assertions in D6/D7 flip automatically when the switches lift; the same fixture numbers then assert the deletion paths. The cleanup verifies `sync_state` residue remains 0 regardless of switch state.

## Honest E2E Reporting

Per the brief's reporting discipline:

- **Directions 1–5** PASS — exit 0, all assertions met, no weakening.
- **Direction 6** is asserted under the current kill-switch state — `ZTS_DISABLE_TRASH_DELETE=true` in production code (default `True` in `app/core/config.py:60`). Asserts "Zoho preserved by the kill-switch" with explicit prints naming the switch and Plan 10-08. Production code path is fully exercised; the kill-switch's `return None` early-exit is the actual production behaviour today. **Plan 10-08 will flip this to a "Zoho gone" assertion under the same fixture when the switch lifts.**
- **Direction 7** is asserted under the current kill-switch state — `ZTS_DISABLE_ORPHAN_SWEEP=true` in `/home/services/.env.production`. Asserts "Nirvana preserved by the kill-switch" with explicit prints. Production code path (`sync_task` 404 handling + the orphan_sweep short-circuit) is fully exercised. **Plan 10-08 lifts the switch; the full orphan-driven deletion is gated behind the switch lift AND a 1–2 hour orphan confirmation cadence, neither of which is practical inside a 600s wrapper — full D7 verification is therefore Plan 10-08's responsibility.**

Both switches are intact after the rebuild (`/home/services/.env.production:210 ZTS_DISABLE_ORPHAN_SWEEP=true`; `app/core/config.py:60 zts_disable_trash_delete: bool = True`).

## Resolved Threat-Model Mitigations

| Threat ID | Status | Implementation |
|-----------|--------|---------------|
| T-10-07-01 | mitigated | Raw-client fixture + `grep "task_provider.create" = 1 (comment only)` |
| T-10-07-02 | mitigated | D7 fresh pair documented in the test banner |
| T-10-07-03 | mitigated | finally cleanup ordered + verified across two runs |
| T-10-07-04 | mitigated | Both docs honest, no over-claimed `orphan_sweep` coverage |
| T-10-07-05 | mitigated | `notify=False` on cleanup deletes; ids + subjects only |
| T-10-07-06 | mitigated | In-process poll runs; wrapper `timeout 600` unchanged |

## Known Pre-existing Residue Handling

The two `sync_state` rows pointing at Zoho tasks `741520000018272007` and `741520000018256012` (returning 204 / 404 from live Zoho) remain. They were triaged in Plan 10-03 Task 4 as done=True residue; their continued presence is harmless because `ZTS_DISABLE_ORPHAN_SWEEP=true` short-circuits the two-cycle confirmation. Plan 10-08's gate is the moment to decide their fate.

---

*Phase: 10-nirvana-initiated-sync-notification-batching*
*Completed: 2026-10-21*
