---
phase: 10-nirvana-initiated-sync-notification-batching
plan: 08
subsystem: ops
tags: [chore, ops, kill-switch, e2e, sc-8, delete-paths, armed, notification-filter]
provides:
  - "All three kill-switches armed and VERIFIED end-to-end: ZTS_DISABLE_ORPHAN_SWEEP=false, ZTS_DISABLE_TRASH_DELETE=false, ZTS_DISABLE_NOTIFICATIONS=false"
  - "./scripts/run_live_e2e.sh exits 0 with all 7 directions passing against the ARMED delete paths — D6 and D7 assert real deletions, not 'preserved by kill-switch'"
  - "23 consecutive natural orphan_sweep cron cycles at first_cycle_count=0, zero orphan_first_cycle, zero orphan_resolved, zero threshold alerts"
  - "sync_state row count identical before and after (25 nirvana + 58 todoist = 83), all at orphan_check_count=0"
  - "CLAUDE.md documents all three kill-switches, the rollback procedure, the notification severity filter, and the real 7-direction E2E coverage"
requires:
  - phase: 10-07
    provides: "kill-switch-aware D6/D7 fixtures that flip from 'preserved' to 'gone' assertions when the switches lift"
  - phase: 10-03
    provides: "ZTS_DISABLE_TRASH_DELETE kill-switch guarding the poll's trash walk"
  - phase: 10-06
    provides: "single send_cycle_summary per nirvana_poll_sweep cycle"
affects:
  - CLAUDE.md (Live E2E Test rewritten; two new sections added)
  - .planning/STATE.md (Phase 10 completion record, pre/post row counts, verbatim orphan events)
  - .planning/ROADMAP.md (10-08 checked, phase marked 8/8 Complete, SC-1 and SC-8 corrected)
tech-stack:
  added: []
  patterns:
    - "read-only shadow dry-run before arming a delete path: reproduce the sweep's detection logic by importing its own helpers so the two cannot drift, and write nothing"
    - "switch-aware E2E fixture: same fixture, same code path, assertion keyed on the live switch value"
    - "cycle-by-cycle abort path (~90 seconds): flip switch to true, force-recreate, verify kill-switch log line"
key-files:
  created: []
  modified:
    - CLAUDE.md
    - .planning/STATE.md
    - .planning/ROADMAP.md
key-decisions:
  - "Re-ran the live E2E as the headline verification rather than trusting the earlier green run: both delete paths are now armed with real authority over live Zoho records and had never been exercised end-to-end"
  - "Re-ran the read-only shadow dry-run immediately before the E2E as a pre-flight, because D7 drives two REAL orphan_sweep cycles over all 83 production sync_state rows — any pre-existing row already missing on one side would have been deleted on cycle 2"
  - "Did NOT manually invoke orphan_sweep or nirvana_poll_sweep outside the test; every cycle observed was either a natural cron tick or driven from inside the self-cleaning E2E"
  - "Corrected ROADMAP SC-8: the lift value is `false`, never an empty value. ROADMAP's 'emptied' phrasing would crash the worker — the field is typed bool and Settings() is constructed at import time"
  - "Corrected ROADMAP SC-1: it was written before the 2026-10-21 sync-origin policy inverted it. The criterion is now a negative test (Nirvana-only task produces no Zoho counterpart), not a create test"
metrics:
  duration_seconds: 900
  task_count: 4
  file_count: 3
  completed_date: 2026-10-22
---

# Phase 10 Plan 08: Lift the kill-switches and verify the armed delete paths — Summary

**Verified both armed delete paths end-to-end for the first time: the live E2E now exits 0 with all 7 directions passing, and D6/D7 assert real deletions instead of "preserved by kill-switch".**

## The one-line version

The switches were already lifted on 2026-10-21 (before this agent was spawned — an earlier run of this plan was interrupted mid-flight to stop an email flood). The work that remained was **verification and honest documentation**, and that is what shipped here: the live E2E was re-run against both armed delete switches, D6/D7 were confirmed to have taken the *deleted* branch rather than the *preserved-by-switch* branch, zero residue was left in Zoho/Nirvana/`sync_state`, and `CLAUDE.md` — which still claimed "directions 1–3 pass, 4–7 are not yet implemented" — was corrected.

## Switch state (asserted before AND after every operation)

| Switch | Env file | Live container | Code default |
|--------|----------|----------------|--------------|
| `ZTS_DISABLE_ORPHAN_SWEEP` | line 224 `false` | `false` | `false` |
| `ZTS_DISABLE_TRASH_DELETE` | line 225 `false` | `false` | `true` |
| `ZTS_DISABLE_NOTIFICATIONS` | line 232 `false` | `false` | `false` |

Verified via `docker exec zoho-sync-worker printenv`. No switch was modified by this plan.

## Live E2E — the headline result

```
./scripts/run_live_e2e.sh   →  EXIT=0
=== ALL 7 DIRECTION TESTS PASSED ===
```

| # | Direction | Result |
|---|-----------|--------|
| 1 | Zoho → Nirvana CREATE | PASS — `OK — Nirvana title: 'E2E-NV-1792690760'` |
| 2 | Zoho → Nirvana UPDATE | PASS — `OK — Nirvana title now: 'E2E-NV-1792690760-edited'` |
| 3 | Zoho → Nirvana COMPLETE | PASS — `OK — Nirvana task is_completed=True` |
| 4 | Nirvana-only stays isolated (NEGATIVE) | PASS — `OK — no Zoho counterpart created for 01a164b2-9ab8-7eed-9ffb-09d91228f6fc` |
| 5 | Nirvana → Zoho COMPLETE | PASS — `OK — Zoho Status = 'Completed'` + regression guard `the completed D1 pair's Zoho task 741520000018437001 survived the poll` |
| **6** | **Nirvana → Zoho DELETE** | **PASS — `OK — Zoho 741520000018448001 deleted after Nirvana 01a164b2-f7f2-7eed-9ffb-10d5e817f477 was trashed`** |
| **7** | **Zoho → Nirvana DELETE** | **PASS — `OK — Nirvana 01a164b3-2bc8-7779-807a-812bbcf80b2a gone after Zoho 741520000018436002 delete`** |

### D6 and D7 took the DELETION branch — this is the verification that matters

The D6/D7 fixtures were built switch-aware in plan 10-07. Under the old switch state they asserted *"Zoho preserved because `ZTS_DISABLE_TRASH_DELETE=true`"* / *"Nirvana preserved because `ZTS_DISABLE_ORPHAN_SWEEP=true`"*. With both switches armed the same fixtures, same code path, same ids, asserted **deletion instead** — confirmed by the exact strings above, not by inference from the exit code.

D7 additionally proves the **two-cycle confirmation is intact** under the armed sweep. The in-process `orphan_sweep` cycles emitted exactly this and nothing more:

```
orphan_first_cycle     zoho_task_id=741520000018436002  zoho_missing=true  provider=nirvana  required_cycles=2
orphan_sweep_complete  row_count=86  first_cycle_count=1
orphan_resolved        zoho_task_id=741520000018436002
orphan_sweep_complete  row_count=86  first_cycle_count=0
```

`741520000018436002` is the test's own pair — the test deletes that Zoho task to create the orphan. The test hard-asserts the Nirvana twin **survives cycle 1** (`assert await d7_nirvana_present() is True`, failure message: *"was deleted on the FIRST missing cycle; the two-cycle confirmation is the only thing that makes the lifted orphan_sweep survivable and it must not be skipped"*). So a regression to first-miss deletion would fail this suite loudly.

Whole-run event tally: `orphan_sweep_start` ×2, `orphan_sweep_complete` ×2, `orphan_first_cycle` ×1 (the test's own row), `orphan_resolved` ×1 (the test's own row). **Zero** first-cycle or resolution events against any production row.

## Residue verification — zero

| Check | Before | After |
|-------|--------|-------|
| `sync_state` nirvana | 25 | 25 |
| `sync_state` todoist | 58 | 58 |
| `sync_state` total | **83** | **83** |
| rows at `orphan_check_count > 0` | 0 | 0 |
| live Nirvana tasks tagged `E2E-NV` | — | **0** |
| E2E-created Zoho tasks still resolvable | — | **0 of 4** (all 404) |

Per-id Zoho confirmation: `741520000018437001`, `741520000018425002`, `741520000018448001`, `741520000018436002` → all `GONE (404)`.

**One honest caveat, documented rather than hidden:** the E2E soft-deletes Nirvana tasks into `state="trash"` — the only delete primitive the Nirvana API exposes — so `E2E-NV-*` rows accumulate in **Nirvana trash** across runs (36 currently, spanning every run since E2E testing began). This is not a sync hazard: trash-resident Nirvana tasks carry no `sync_state` row, and `orphan_sweep` iterates `sync_state` only, so it structurally cannot see them. `state=None` (live) returns `E2E-NV=0`. Recorded in CLAUDE.md so a future operator does not mistake it for a leak.

## Natural production cycles — 23 observed, all clean

The plan required two consecutive real cycles. The switch had been up ~23 hours, so the evidence is far stronger than the gate asked for:

```
orphan_sweep_start     ×23
orphan_sweep_complete  ×22   (23rd in flight at read time)
orphan_first_cycle      ×0
orphan_resolved         ×0
orphan_sweep_first_cycle_threshold_exceeded  ×0
orphan_sweep_kill_switch_on                 ×0   ← sweep is armed, not short-circuiting
```

Last five verbatim, all identical in shape:

```
{"row_count": 83, "first_cycle_count": 0, "event": "orphan_sweep_complete", "timestamp": "2026-10-22T13:00:52.306869Z"}
{"row_count": 83, "first_cycle_count": 0, "event": "orphan_sweep_complete", "timestamp": "2026-10-22T14:00:58.443650Z"}
{"row_count": 83, "first_cycle_count": 0, "event": "orphan_sweep_complete", "timestamp": "2026-10-22T15:00:53.204112Z"}
{"row_count": 83, "first_cycle_count": 0, "event": "orphan_sweep_complete", "timestamp": "2026-10-22T16:00:48.753619Z"}
{"row_count": 83, "first_cycle_count": 0, "event": "orphan_sweep_complete", "timestamp": "2026-10-22T17:00:48.402110Z"}
```

`row_count: 83` on every single cycle — no row has ever been deleted.

## Pre-flight safety: why this run was safe to execute

D7 drives two REAL `orphan_sweep` cycles across **all 83 production rows**, not just the test's own. Any pre-existing row already missing on one side would have been incremented on cycle 1 and **deleted on cycle 2**. So the read-only shadow dry-run was re-run immediately before the E2E:

```
healthy_nirvana: 25
healthy_todoist: 58
total rows: 83
no rows would be flagged
threshold check passed (0 <= 5)
exit=0
```

Zero flagged rows ⇒ cycle 1 could only ever touch the test's own orphan ⇒ cycle 2 could only ever delete it. No manual sweep was triggered; the shadow script was verified read-only (`grep` for `UPDATE|DELETE|INSERT|upsert_kv` → none) before running.

## Documentation corrections

### CLAUDE.md

The "Live E2E Test" section was stale in a way that would have misled the next operator — it still described the plan-10-07-era state where directions 4–7 "are not yet implemented in production code". Replaced with:

- The real 7-direction coverage table, each direction naming what drives it and what it asserts.
- The D4 negative-test warning preserved and strengthened (raw-client fixture, `BASE_TAGS` rationale).
- The "does NOT justify lifting the kill-switch" caveat **removed** — it is no longer true. The kill-switch IS lifted and the E2E now *does* exercise `orphan_sweep` via direction 7.
- Cleanup-ordering rationale, the 83-row before/after evidence, and the Nirvana-trash residue caveat.
- The unit-suite baseline (`/tmp/zts-run-tests.sh`, 440 passed / 2 known failures).

Two new sections:

- **`## Delete kill-switches — ALL LIFTED (armed)`** — table of all three switches with code default vs live state, why they were needed, the `orphan_first_cycle` / threshold-alert tripwire, the ~90-second rollback command, the live safeguards, and the empty-value-crashes-the-worker warning.
- **`## Notification severity filter`** — `NOTABLE_EVENT_PREFIXES = ("deleted ", "ERROR on Nirvana ", "FAILED to delete ")`, why the severity policy lives in `notable_events()` rather than `send_cycle_summary`, and that the structured log still carries the full count.

### STATE.md

Replaced the "only one of them has a kill-switch / Plan 10-08 is the plan that lifts it" section with a completion record: all three switches and their line numbers, the three satisfied gates with the dry-run output, the pre/post `sync_state` table, the verbatim orphan events, the 23-cycle evidence, and the D6/D7 result strings.

### ROADMAP.md

- Progress row → `10. ... | v1.1 | 8/8 | Complete | 2026-10-22`.
- 10-08 plan line checked with the verification evidence.
- **SC-8 corrected.** ROADMAP said the lift value is "emptied". That is wrong: `Settings.zts_disable_orphan_sweep` is typed `bool` and `Settings()` is constructed at import time (`app/core/config.py:63`), so `ZTS_DISABLE_ORPHAN_SWEEP=` raises `ValidationError` and crashes the worker on startup. Corrected to `false`, with the reason stated inline so the phrasing is not reintroduced.
- **SC-1 corrected.** SC-1 still described Nirvana→Zoho CREATE propagation, which the 2026-10-21 sync-origin policy **inverted**. Marked superseded and restated as the negative test it actually became.

## Test results

| Suite | Command | Result |
|-------|---------|--------|
| Live E2E | `./scripts/run_live_e2e.sh` | **exit 0** — `=== ALL 7 DIRECTION TESTS PASSED ===` |
| Unit | `/tmp/zts-run-tests.sh` | **440 passed, 2 failed** — exactly the 2 known env-pollution failures |

The 2 unit failures are the pre-documented baseline, unchanged from before this plan: `test_sender_overridden_by_env_var` and `test_orphan_sweep_first_cycle_threshold_alert_emitted`. Each passes in isolation. No third failure appeared.

## Deviations from Plan

### Scope deviation — the lift itself was already done

The plan's Tasks 3–5 (set the switch, observe two cycles, document) had already been executed on 2026-10-21 by an interrupted earlier run of this plan. This execution therefore:

- **Re-verified rather than re-lifted.** No switch value was changed. Asserted `false` before and after.
- **Substituted the headline verification.** The plan's Task 1 gate ran the E2E to confirm the lift was safe; that ran with the switches still on and could only have produced the *preserved* branch. The re-run with the switches armed is the check the plan was actually reaching for.
- **Widened the evidence.** The plan asked for two natural cycles; 23 were available and are recorded.

This is a deviation in the direction of *more* verification, not less. Nothing was skipped.

### Minor — plan Task 2's cleanup step not performed

The plan's Task 2 said to `rm scripts/_shadow_orphan_dryrun.py` at the end. **Deliberately not done**, per explicit instruction to leave that file and `scripts/_shadow_trash_triage.py` untouched as untracked scratch from the interrupted agent (the user has been told they will be cleaned up separately). Both remain untracked and unmodified. The file was only *read and executed* — as a read-only pre-flight — which is safe: `grep -E "UPDATE|DELETE|INSERT|upsert_kv"` returns nothing in it.

## Self-Check

| Check | Result |
|-------|--------|
| `./scripts/run_live_e2e.sh` | exit 0, `=== ALL 7 DIRECTION TESTS PASSED ===` |
| D6 assertion string contains `deleted after Nirvana` | YES — took the deletion branch |
| D7 assertion string contains `gone after Zoho` | YES — took the deletion branch |
| Neither D6 nor D7 printed `preserved` | CONFIRMED (grep found no `preserved` line in the D6/D7 output) |
| `sync_state` before E2E | nirvana 25, todoist 58, total 83 |
| `sync_state` after E2E | nirvana 25, todoist 58, total 83 |
| `orphan_check_count > 0` rows | 0 before, 0 after |
| Live Nirvana `E2E-NV` count | 0 |
| E2E-created Zoho tasks resolvable | 0 of 4 (all 404) |
| Env file switch values (before) | `false` / `false` / `false` (lines 224/225/232) |
| Container switch values (before) | `false` / `false` / `false` |
| Env file switch values (after) | `false` / `false` / `false` |
| Container switch values (after) | `false` / `false` / `false` |
| Natural cycles observed since lift | 23, all `first_cycle_count: 0` |
| `orphan_first_cycle` in production worker logs | 0 |
| `orphan_resolved` in production worker logs | 0 |
| `orphan_sweep_first_cycle_threshold_exceeded` | 0 |
| `orphan_sweep_kill_switch_on` | 0 (confirms armed) |
| `/tmp/zts-run-tests.sh` | 440 passed, 2 failed (known baseline) |
| `CLAUDE.md` mentions all three switches | YES |
| `CLAUDE.md` has rollback command | YES |
| `CLAUDE.md` warns empty value crashes worker | YES |
| `CLAUDE.md` documents `notable_events()` | YES |
| `CLAUDE.md` no longer claims "directions 1–3 pass, 4–7 not implemented" | CONFIRMED |
| `ROADMAP.md` phase 10 row | `8/8 | Complete | 2026-10-22` |
| `ROADMAP.md` 10-08 line | checked, with verification evidence |
| `ROADMAP.md` SC-1 + SC-8 corrected | YES |
| `STATE.md` records pre/post row counts + cycles | YES |
| Untracked scratch files untouched | `scripts/_shadow_orphan_dryrun.py`, `scripts/_shadow_trash_triage.py` — unmodified, not committed |
| Secrets committed | NONE — only flag names and boolean values appear in any diff |

## Auth Gates

None. No new services, credentials, or auth flows. Every operation reused the existing worker container environment.

## Threat Model Coverage

| Threat ID | Status | How mitigated |
|-----------|--------|----------------|
| T-10-08-01 (Tampering — data loss after the lift) | mitigated | 23 natural cycles at `first_cycle_count: 0`; zero first-cycle / zero resolutions / zero threshold alerts; `sync_state` byte-identical at 83 |
| T-10-08-02 (Tampering — circular gate) | mitigated | Read-only shadow re-run immediately before the E2E; 0 rows flagged, so D7's two real cycles could only touch the test's own row |
| T-10-08-03 (Denial of service — malformed env value) | mitigated | No switch written at all; all three asserted `false` via `printenv` before and after. The empty-value hazard is now documented in CLAUDE.md and ROADMAP SC-8 |
| T-10-08-04 (Repudiation — silent state drift) | mitigated | Pre/post row counts, verbatim `orphan_sweep_complete` lines, verbatim orphan events, and the exact D6/D7 assertion strings all recorded |
| T-10-08-05 (Information disclosure — env file) | mitigated | No env file edit occurred. Diffs contain only flag names and boolean values |
| T-10-08-06 (Denial of service — manual sweep trigger) | mitigated | No manual `orphan_sweep` or `nirvana_poll_sweep` invocation. All observed cycles were natural cron ticks or driven inside the self-cleaning E2E |

## Threat Flags

None new. The E2E creates and deletes real records via the same production writers the cron uses; no new endpoint, auth path, or schema change was introduced by this plan.

## Known Stubs

None introduced. The one pre-existing gap is `tests/unit/test_backfill_descriptions.py` (broken import of `ZOHO_TASK_BASE_URL`), which the test wrapper `--ignore`s. Explicitly out of scope and untouched.

## Decisions Made

- **Re-ran the E2E rather than trusting the earlier green run.** Both delete paths now hold real authority over live Zoho records and had never been exercised end to end. A stale green from before the lift would have proved nothing about the armed configuration.
- **Re-ran the read-only shadow as a pre-flight, not just as a historical gate artifact.** D7's two cycles span all 83 production rows; this is the specific mechanism by which a pre-existing bad row could have been deleted. Measuring "0 flagged" immediately before the armed run converts an unbounded risk into a bounded one.
- **Left the shadow script in place.** The plan said to delete it; the operating instruction said not to touch it. Deleting a read-only safety instrument because a plan step was written before an interruption is the wrong trade. Documented rather than silently skipped.
- **Corrected SC-1 in ROADMAP rather than leaving it.** A roadmap that still claims "Nirvana creates → Zoho gets it" directly contradicts the policy blockquote at the top of CLAUDE.md. The next agent to read either document would be misled.
- **Documented the Nirvana trash residue instead of claiming a perfectly clean run.** 36 `E2E-NV-*` rows sit in Nirvana trash. Zero in live state, zero reachable by `orphan_sweep`. Stating that plainly is more useful than a bare "residue: 0" that a future operator would eventually contradict.

## Plans Built On / Plans This Enables

**Built on:** 10-03 (the second kill-switch), 10-05 / 10-06 (`send_cycle_summary`), 10-07 (the switch-aware D6/D7 fixtures this run exercised on their deletion branch), quick task `261021-np0` (the notification severity filter that replaced the blunt mute).

**This completes Phase 10.** All 8 plans are done, SC-1 through SC-8 are satisfied or explicitly superseded by the sync-origin policy, and both delete paths are live and verified.

## Operational State Left Behind

- Both delete switches armed and verified; the rollback is a ~90-second documented path.
- Notifications enabled through the severity filter — deletions and real errors email; routine updates do not.
- `sync_state`: 83 rows (25 nirvana / 58 todoist), all `orphan_check_count=0`.
- Worker healthy, running natural cron since the lift with zero anomalies.

---

*Phase: 10-nirvana-initiated-sync-notification-batching*
*Completed: 2026-10-22*