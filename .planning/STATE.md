---
gsd_state_version: 1.0
milestone: v1.1
milestone_name: Nirvana Provider
current_phase: 10
status: complete
last_updated: "2026-10-22T17:45:00.000Z"
progress:
  total_phases: 2
  completed_phases: 2
  total_plans: 15
  completed_plans: 15
  percent: 100
---

# Project State: zoho-todoist-sync

**Current milestone:** v1.1 Nirvana Provider
**Current phase:** 10

## Accumulated Context

v1.0 (Phases 1-8) shipped 2026-05-01: two-way Zoho CRM Tasks ↔ Todoist sync running on Hetzner VPS. See `CLAUDE.md` for architecture, deployment, and critical constraints — the original STATE.md/ROADMAP.md history was purged from git for containing infra-specific details (commit 991b280).

Phase 9 is informed by three validated spikes in `.planning/spikes/` (001-003): Nirvana's MCP server can be driven headlessly via a personal access token, task data shape confirmed (state + starred as independent axes, open-vocabulary state field), and writes (create/update/complete/trash) confirmed to persist. A REST wrapper (`POST mcp.nirvanahq.com/playground/run/:tool`) was also confirmed working — simpler than the full MCP SDK/session protocol.

### Roadmap Evolution

- Phase 9 added: Nirvana TaskProvider — replace Todoist with Nirvana as the sync target behind a TaskProvider abstraction, based on validated spikes 001-003
- Phase 10 added: Nirvana-initiated sync + notification batching — stop the per-row email flood that produced 76 deletion emails on 2026-10-20, and propagate Nirvana-side completion (direction 5) and trash (direction 6) for tasks already linked to a Zoho twin. 8 plans; depends on Phase 9 + quick tasks 261020-ljh and 261021-fix-e2e. **Note:** the original goal text said "Nirvana creates → Zoho gets it"; that is superseded by the 2026-10-21 sync-origin policy — Nirvana-created tasks never auto-create in Zoho.

### Both delete paths are now ARMED — plan 10-08 lifted both switches (2026-10-21, verified 2026-10-22)

`ZTS_DISABLE_ORPHAN_SWEEP` guards **only** `orphan_sweep()`. It never reached `nirvana_poll_sweep`'s trash walk, so plan 10-03 added a second, distinct switch: `ZTS_DISABLE_TRASH_DELETE` (code default `true` = disabled). Both are now `false` in `/home/services/.env.production` (lines 224 and 225), user-approved, and `ZTS_DISABLE_NOTIFICATIONS=false` (line 232) with the `notable_events()` severity filter live. Both switches are asserted `false` via `docker exec zoho-sync-worker printenv` before and after every 10-08 operation.

**This is the most dangerous configuration in the project.** Both sweeps now have real delete authority over live Zoho CRM records. The rollback is a ~90-second path: set the switch to `true`, `docker compose up -d --force-recreate zoho-sync-worker`, confirm `orphan_sweep_kill_switch_on` in the logs. Documented in `CLAUDE.md` under "Delete kill-switches — ALL LIFTED (armed)". Setting any of the three to an EMPTY value crashes the worker (`bool` field + `Settings()` at import time) — use `false`, never `""`.

**Lift gates (all satisfied):** (a) live E2E green; (b) a read-only shadow dry-run over all 83 `sync_state` rows reported `healthy_nirvana: 25`, `healthy_todoist: 58`, "no rows would be flagged", `threshold check passed (0 <= 5)` — exit 0, and re-run 2026-10-22 with the same result immediately before the E2E; (c) the 8 Zoho-tagged trash rows triaged 2026-10-21 (5 completed → terminal Status, 3 hand-trashed, none with a `sync_state` row, so the lift would delete zero tasks).

**Pre/post `sync_state` row counts — the deletion yardstick:**

| Provider | Pre-lift / pre-E2E | Post-E2E | Change |
|---------|--------------------|----------|--------|
| nirvana | 25 | 25 | 0 |
| todoist | 58 | 58 | 0 |
| **total** | **83** | **83** | **0** |

All 83 rows sat at `orphan_check_count=0` before and after.

**Two consecutive real cycles required; 23 observed.** Every `orphan_sweep_complete` since the lift reads `row_count: 83, first_cycle_count: 0`. Zero `orphan_first_cycle`, zero `orphan_resolved`, zero `orphan_sweep_first_cycle_threshold_exceeded`, zero `orphan_sweep_kill_switch_on` (the last confirms the sweep is armed, not short-circuiting).

Direction 6 is authoritative in code: a linked Nirvana task in the `state="trash"` walk deletes its Zoho twin, drops the `sync_state` row, and writes `SyncEvent(action='trash')`. The exception is trash + `done=True` — Nirvana auto-trashes on completion, so those get a terminal Zoho Status instead of a deletion. A Redis-backed ordering guard (`zts:processed:{provider}:{id}`, 30-min TTL, fails open) stops `orphan_sweep` and the poll from both acting on the same row in the same cycle.

### Phase 10 closed — all 7 E2E directions pass against armed delete switches

`./scripts/run_live_e2e.sh` exits `0` with `=== ALL 7 DIRECTION TESTS PASSED ===` (2026-10-22). The switch-aware D6/D7 fixtures took the **deleted** branch, which is the verification that justified the lift:

```
OK — Zoho 741520000018448001 deleted after Nirvana 01a164b2-f7f2-7eed-9ffb-10d5e817f477 was trashed
OK — Nirvana 01a164b3-2bc8-7779-807a-812bbcf80b2a gone after Zoho 741520000018436002 delete
```

D7's in-process `orphan_sweep` cycles produced exactly the expected signature and nothing more — cycle 1 flagged only the test's own row (`zoho_missing: true, provider: nirvana, required_cycles: 2`), and the test hard-asserts the twin survived cycle 1 before cycle 2 deleted it, so a regression to first-miss deletion would fail the suite:

```
orphan_first_cycle       zoho_task_id=741520000018436002  (the test's own pair)
orphan_sweep_complete    row_count=86  first_cycle_count=1
orphan_resolved          zoho_task_id=741520000018436002
orphan_sweep_complete    row_count=86  first_cycle_count=0
```

Residue after the run: 0 rows in live Nirvana tagged `E2E-NV`; all 4 E2E-created Zoho tasks return 404; `sync_state` back to 83. The 36 `E2E-NV-*` rows in **Nirvana trash** are expected — `state="trash"` is the only delete primitive the Nirvana API exposes, and they carry no `sync_state` row so `orphan_sweep` cannot see them.

`send_cycle_summary` is Resend-only (the Telegram half was dropped per the 2026-10-21 user decision — the worker container has no route to the host dashboard). Severity filtering lives in `notable_events()`; `send_cycle_summary` stays dumb and the structured log still reports the full event count.

### Notification noise and the reassignment delete bug — fixed 2026-11-05

The operator reported an email "almost every day". Measured over the 30 days to 2026-11-05: **20 emails, 16 of them from one cause**. Two independent bugs, both now fixed.

**1. Transient transport failures were emailing.** 18 per-task errors, 16 of them `httpx.ConnectTimeout`/`ConnectError` on tasks that were simply skipped and retried 15 minutes later — nothing lost, nothing to do. Transient failures are now classified via `TRANSIENT_ERROR_TYPES` (derived from `httpx.TransportError` at import, so it cannot drift) and are log-only below `TRANSIENT_ERROR_EMAIL_THRESHOLD` (3); at or above it they collapse into ONE aggregate line, because "Nirvana was unreachable" is an outage signal while "task 37 timed out" is not.

**2. Reassigned Zoho tasks were DELETING their Nirvana twin.** `orphan_sweep` treated "the Zoho side is not mine" and "the Zoho side is gone" as one boolean (`reconciler.py:760`). Verified against the live API: of four orphan deletions in the preceding 30 days, **three were Zoho tasks that still exist** (owned by Brian Murphy and Michael Goggin), and one Nirvana task was destroyed **twice, a fortnight apart**, because the Zoho task keeps coming back reassigned and the sweep kept destroying its twin. Each occurrence also produced one of the operator's emails. The two cases are now separate: a task genuinely gone (404) still deletes its twin (E2E direction 7, unchanged); a **reassigned** task only drops the link — `sync_state` row deleted, Nirvana task kept, logged as `orphan_unlinked_reassigned`, `sync_events.action='orphan_unlinked'`, and deliberately **not** emailed. The two-cycle confirmation applies to both.

**3. Recurring errors are deduped by exception class**, with a rolling 24h window refreshed on each hit, so an ongoing failure reports once a day rather than once per 15-minute cycle — and not "once, ever". Deletions are never suppressed. The exception class is carried in a bracketed slot at a fixed position right after the prefix, because the rest of the line carries user-controlled Zoho Subject text that may contain colons and brackets.

**Verification:** 465 unit tests pass (2 known pre-existing env-pollution failures). Live E2E exits 0 with `=== ALL 7 DIRECTION TESTS PASSED ===` against the rebuilt image — direction 7 still asserts the genuine-deletion branch. Deployed to `zoho-sync-worker`; all three switches unchanged (`false`). An owner scan of all 84 linked `sync_state` rows found **0 reassigned**, so nothing will be unlinked spuriously. Live in-container probe confirms: transient blip → silent, transient burst → one aggregate line, real error → first only, deletion → never suppressed.

### The Nov 6 deletion was correct; the Nov 5 email burst was the E2E test (2026-11-07)

The operator reported 6 emails "2 days ago". Resend's send log is the authoritative record here — `docker logs` is wiped on every container recreate, so the worker's own history cannot answer it.

**All six were sent by the live E2E test**, in two runs on the morning of 2026-11-05 (08:48–08:51 and 09:00–09:02), three per run: the legacy per-deletion email from the direction-6 setup (`task_provider.delete()` without `notify=False`), the poll's `deleted Zoho …` summary, and the orphan sweep's `deleted Nirvana …` summary. Two independent proofs: the timestamps are off-cron-boundary (production `nirvana_poll_sweep` fires at :00/:15/:30/:45, `orphan_sweep` at :00), and the `sync_events` rows for those minutes are the E2E's own fixtures (create → trash → orphan, in that order, matching directions 6 and 7).

**The test no longer emails.** `scripts/e2e_nirvana_test.py` now patches `resend.Emails.send_async` at module import to record instead of send, and prints what *would* have gone out under `=== NOTIFICATIONS ===`. A capture that receives nothing is treated as a regression: the delete directions must still notify.

**The one email after the fix was a genuine, correct deletion.** Resend shows exactly one zts email on 2026-11-06 13:01 — `orphan_sweep: 1 deletion`. Forensics: the poll's `task_count` was 27 at 11:15 and 28 at 11:30 while two new Nirvana tasks were created at 11:23 and 11:24 — net −1, so Nirvana task `019fa86e-4ef3-7334-84d6-d8877b39d1ee` left the active set in that 15-minute window. It did **not** go to trash (`trashed_count` stayed 51, the account trash list 75) and it is absent from the account entirely today — **hard-deleted, not completed**. `orphan_sweep` flagged it on the first cycle (12:00) and deleted the leftover Zoho task `741520000018267003` on the second (13:00): the designed two-cycle confirmation, ~40 minutes after the Nirvana deletion. The event carried `zoho_missing: false, zoho_reassigned: false` — the Zoho task existed and was still the user's, so the 2026-11-05 reassignment fix did not misfire.

**The 16-day gap in `sync_events` was not a blind spot.** `echo_suppressed` is written only when a task's *content* changes, so quiet rows leave no trail; the poll was seeing that task every cycle. And a task deleted from Nirvana is invisible to the poll by construction — it is a LIST walk. Only the per-row existence check in `orphan_sweep` can see it, which is what that sweep is for. The `task_count` arithmetic, not the event timestamps, is what pins the deletion to a 15-minute window.

Post-state: `sync_state` 86 rows (58 todoist, 28 nirvana), 0 flagged. Zero zts emails on 2026-11-07.

### A completed Zoho task is UNLINKED, not deleted (2026-11-07)

`orphan_sweep` deleted the Zoho counterpart whenever the Nirvana twin had vanished — including when that Zoho task was already in a terminal status (`Completed`). Deleting it destroyed the last remaining record of finished work, and contradicted the user's 2026-10-21 "keep terminal Status" decision that the trash walk already honours (trash + done routes to a terminal Status, never a delete).

A completed Zoho task now takes the same path as a reassigned one: the `sync_state` row is dropped, the Zoho task is kept, the event is logged as `orphan_unlinked` and **nothing is emailed**. A task that is genuinely gone (204/404) still deletes its twin — E2E direction 7 is unchanged. Three unit tests cover it, including a regression guard that an open task is still deleted.

### The poll was stamping rows it could not sync (2026-11-07)

The live E2E caught this one: the production poll's 16:45 cron tick stamped the E2E's own direction-7 row, the ordering guard made `orphan_sweep` stand down on the second cycle, and the Nirvana twin survived — direction 7 failed.

The mechanism is a production leak, not a test artefact. When the poll's priority-neutralising fetch found the Zoho task gone (the Zoho API answers **204** for a deleted record), the poll fell through, enqueued a sync that could only 404, and stamped the row as "poll processed". The stamp has a 30-minute TTL and the poll refreshed it every 15 minutes — because `last_hash` can never converge while the Zoho task is missing, every cycle took the same path. `orphan_sweep` therefore stood down on every cycle, forever: **a Nirvana twin whose Zoho task was deleted was never cleaned up**.

The trigger is ordinary: the twin's canonical content must differ from `last_hash` — either it was edited after the last sync, or Zoho's priority was not the default 1. (The poll's quick path returns before any Zoho fetch when the hashes match, so an untouched twin never reached the stamp.) A live scan of all 86 `sync_state` rows found 0 rows currently in that state, so nothing was leaking today — but the trap was armed.

The poll now stands down when the Zoho counterpart is gone: there is nothing to sync into, and no stamp, so `orphan_sweep`'s two-cycle detector owns the row as designed. Transient Zoho failures (auth, rate limit, 5xx) still fall through and enqueue — only a genuinely absent record makes the poll stand down.

**Verified live, not just in unit tests.** The E2E was re-run timed so the production poll's 17:15 cron tick would land between direction 7's two orphan cycles — the exact collision that broke the 16:43 run. The tick hit the E2E's own row (Zoho task deleted) and stood down:

```
nirvana_poll_sweep_zoho_missing_stand_down  zoho_task_id=741520000018812011  "Zoho task is gone; orphan_sweep owns the two-cycle cleanup."
nirvana_poll_sweep_complete                task_count=31  enqueued=0  events=0
orphan_resolved                             zoho_task_id=741520000018812011  17:15:45
```

Cycle 2 resolved the row 44 seconds later and deleted the Nirvana twin. All 7 directions passed, exit 0, 3 notifications captured and 0 sent. Before the fix that same tick stamped the row and cycle 2 was skipped (`orphan_skipped_poll_processed`) — which is how the 16:43 run failed.

### Quick Tasks Completed

| # | Description | Date | Commit | Directory |
|---|-------------|------|--------|-----------|
| 261020-ljh | Fix NirvanaClient API parser (groups[].tasks + cursor pagination) + orphan_sweep safeguards (3-cycle for non-active provider, threshold alert, client_data_stale detection). 61 unit tests added/updated; live-network smoke test marked @pytest.mark.live_network for owner to run manually after deploy. | 2026-10-20 | 3d962d7 | [261020-ljh-fix-nirvanaclient-api-parser-add-orphan-](./quick/261020-ljh-fix-nirvanaclient-api-parser-add-orphan-/) |
| 261021-fix-e2e | Fixed scripts/e2e_nirvana_test.py to detect Nirvana completion via the `done` field (live probe showed `completed=None, done=True`) and walk `state='trash'` to find completed tasks; pre-init `cleanup_zoho_ids_after` to avoid `UnboundLocalError` on early failure. CLAUDE.md honest scope: directions 1-3 pass today (Zoho → Nirvana CREATE/UPDATE/COMPLETE); directions 4-7 (Nirvana → Zoho) test a feature the production sync does not implement — tracked as a follow-up phase. Wrapper `scripts/run_live_e2e.sh` docstring clarified: passing it does NOT justify lifting `ZTS_DISABLE_ORPHAN_SWEEP`. | 2026-10-21 | 5c55298, b1baa32, caf1205 | [261021-fix-e2e-test-nirvana-completion-detection](./quick/261021-fix-e2e-test-nirvana-completion-detection/) |
| 261021-np0 | **Notification severity filter.** `notable_events()` in `app/core/notifications.py` decides which cycle-summary lines reach email: only deletions, per-task errors and failed deletes. Routine `updated`/`completed` and `first-cycle candidate` lines are log-only. Applied at both `send_cycle_summary` call sites, so `send_cycle_summary` stays dumb and the `enqueued`/`events` structured log still reports the FULL count. Replaced the blunt `ZTS_DISABLE_NOTIFICATIONS` mute, which had silenced deletions and real errors too. 7 tests added (5 pure-function + 2 flood regression guards with control assertions); 2 existing count assertions updated. Suite: 440 passed, only the 2 known env-pollution failures. Mute lifted `true`→`false` **only after** a live in-container probe proved the filter (`cycle_summary_empty channel=probe_filtered` vs `notification_muted channel=probe_unfiltered`). Post-lift: 4 poll cycles + 1 orphan cycle all `cycle_summary_empty`, zero emails sent. Both armed delete switches untouched. | 2026-10-21 | 6237fba, e29c9ae, 31e7660 | [261021-np0-notification-severity-filter](./quick/261021-np0-notification-severity-filter/) |
