---
gsd_state_version: 1.0
milestone: v1.1
milestone_name: Nirvana Provider
current_phase: 10
status: active
last_updated: "2026-10-21T19:05:00.000Z"
progress:
  total_phases: 2
  completed_phases: 1
  total_plans: 15
  completed_plans: 14
  percent: 93
---

# Project State: zoho-todoist-sync

**Current milestone:** v1.1 Nirvana Provider
**Current phase:** 10

## Accumulated Context

v1.0 (Phases 1-8) shipped 2026-05-01: two-way Zoho CRM Tasks ↔ Todoist sync running on Hetzner VPS. See `CLAUDE.md` for architecture, deployment, and critical constraints — the original STATE.md/ROADMAP.md history was purged from git for containing infra-specific details (commit 991b280).

Phase 9 is informed by three validated spikes in `.planning/spikes/` (001-003): Nirvana's MCP server can be driven headlessly via a personal access token, task data shape confirmed (state + starred as independent axes, open-vocabulary state field), and writes (create/update/complete/trash) confirmed to persist. A REST wrapper (`POST mcp.nirvanahq.com/playground/run/:tool`) was also confirmed working — simpler than the full MCP SDK/session protocol.

### Roadmap Evolution

- Phase 9 added: Nirvana TaskProvider — replace Todoist with Nirvana as the sync target behind a TaskProvider abstraction, based on validated spikes 001-003
- Phase 10 added: Nirvana-initiated sync + notification batching — close the propagation asymmetry hidden by the 2026-10-21 live test (Nirvana creates → Zoho gets it) and stop the per-row email flood that produced 76 deletion emails on 2026-10-20. 8 plans; depends on Phase 9 + quick tasks 261020-ljh and 261021-fix-e2e.

### Two delete paths now exist — and only one of them has a kill-switch

`ZTS_DISABLE_ORPHAN_SWEEP` guards **only** `orphan_sweep()`. It does **not** reach `nirvana_poll_sweep`'s trash walk, so plan 10-03 added a second, distinct switch: `ZTS_DISABLE_TRASH_DELETE` (default **true** = disabled). Until an operator sets it to false, a Nirvana task moved to trash is logged as `nirvana_trash_delete_disabled` and left completely untouched. Plan 10-08 is the plan that lifts it, and it must lift BOTH switches.

Direction 6 is now authoritative in code: a linked Nirvana task in the `state="trash"` walk deletes its Zoho twin, drops the `sync_state` row, and writes `SyncEvent(action='trash')`. The exception is trash + `done=True` — Nirvana auto-trashes on completion, so those get a terminal Zoho Status instead of a deletion. A Redis-backed ordering guard (`zts:processed:{provider}:{id}`, 30-min TTL, fails open) stops `orphan_sweep` and the poll from both acting on the same row in the same cycle.

**Live trash inventory triaged 2026-10-21 (Plan 10-08 gate item (c), satisfied):** 8 Zoho-tagged trashed Nirvana tasks — 5 completed (→ terminal Status), 3 hand-trashed (2 E2E leftovers + `mgt: should we offer trial? Austar`). Only 2 of the 8 have a `sync_state` row and both are `done=True`, so lifting the switch today would delete **zero** Zoho tasks.

### Quick Tasks Completed

| # | Description | Date | Commit | Directory |
|---|-------------|------|--------|-----------|
| 261020-ljh | Fix NirvanaClient API parser (groups[].tasks + cursor pagination) + orphan_sweep safeguards (3-cycle for non-active provider, threshold alert, client_data_stale detection). 61 unit tests added/updated; live-network smoke test marked @pytest.mark.live_network for owner to run manually after deploy. | 2026-10-20 | 3d962d7 | [261020-ljh-fix-nirvanaclient-api-parser-add-orphan-](./quick/261020-ljh-fix-nirvanaclient-api-parser-add-orphan-/) |
| 261021-fix-e2e | Fixed scripts/e2e_nirvana_test.py to detect Nirvana completion via the `done` field (live probe showed `completed=None, done=True`) and walk `state='trash'` to find completed tasks; pre-init `cleanup_zoho_ids_after` to avoid `UnboundLocalError` on early failure. CLAUDE.md honest scope: directions 1-3 pass today (Zoho → Nirvana CREATE/UPDATE/COMPLETE); directions 4-7 (Nirvana → Zoho) test a feature the production sync does not implement — tracked as a follow-up phase. Wrapper `scripts/run_live_e2e.sh` docstring clarified: passing it does NOT justify lifting `ZTS_DISABLE_ORPHAN_SWEEP`. | 2026-10-21 | 5c55298, b1baa32, caf1205 | [261021-fix-e2e-test-nirvana-completion-detection](./quick/261021-fix-e2e-test-nirvana-completion-detection/) |
| 261021-np0 | **Notification severity filter.** `notable_events()` in `app/core/notifications.py` decides which cycle-summary lines reach email: only deletions, per-task errors and failed deletes. Routine `updated`/`completed` and `first-cycle candidate` lines are log-only. Applied at both `send_cycle_summary` call sites, so `send_cycle_summary` stays dumb and the `enqueued`/`events` structured log still reports the FULL count. Replaced the blunt `ZTS_DISABLE_NOTIFICATIONS` mute, which had silenced deletions and real errors too. 7 tests added (5 pure-function + 2 flood regression guards with control assertions); 2 existing count assertions updated. Suite: 440 passed, only the 2 known env-pollution failures. Mute lifted `true`→`false` **only after** a live in-container probe proved the filter (`cycle_summary_empty channel=probe_filtered` vs `notification_muted channel=probe_unfiltered`). Post-lift: 4 poll cycles + 1 orphan cycle all `cycle_summary_empty`, zero emails sent. Both armed delete switches untouched. | 2026-10-21 | 6237fba, e29c9ae, 31e7660 | [261021-np0-notification-severity-filter](./quick/261021-np0-notification-severity-filter/) |
