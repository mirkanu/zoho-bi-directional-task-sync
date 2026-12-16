# Design

## Context

See proposal.md — Why.

The mechanical facts that shape the approach, all verified against the live
APIs on 2026-12-16:

- Nirvana's `get_tasks` accepts `state` values `next`, `someday`, `scheduled`,
  `waiting`, `active`, `inbox` and `trash`. There is **no** completed bucket.
  A completed task carries `done=True` and stays **visible in the default
  bucket** until Nirvana trashes it (confirmed live 2026-12-16 by the E2E:
  the completed fixture was still in the default walk; the 8 tasks with
  `done=True` seen in the trash bucket were ones completed *and* thrown
  away). So completion is a property of the task, not of its bucket.
- The `tags=["Zoho"]` filter works in the trash bucket as well as in the
  default one, so a linked task remains reachable by tag after it is trashed.
- `NirvanaClient.fetch()` walks only the default state, so any trashed task —
  completed or not — raises `NirvanaNotFoundError`, which is exactly the
  signal `orphan_sweep` turns into a Zoho deletion.
- Zoho's `DELETE /crm/v8/Tasks/{id}` moves the record into Zoho's Recycle
  Bin; it is recoverable. The observed `Status` values in the live account are
  `Completed`, `Not Started` and `In Progress`; the field-metadata endpoint is
  scope-denied, so the picklist cannot be enumerated from the service.
- The deletion notification layer is deliberately batched: one summary per
  cycle, because the 2026-10-20 incident produced 76 per-task emails.

## Goals / Non-Goals

**Goals:**
- Make "completed", "trashed" and "absent" three distinguishable observations
  for a linked Nirvana task, and mirror each one deliberately into Zoho.
- Survive a cycle in which the provider cannot be read, without treating the
  unreadable state as a deletion.
- Keep one deletion notification per cycle, carrying the full record of every
  deleted task.

**Non-Goals:**
- Changing the sync-origin policy, the priority mapping, the due-date rules
  or the canonical hash.
- Adding a Zoho `Status` value. The trash case is mirrored by deletion, not by
  a picklist value, precisely because the picklist cannot be enumerated and
  cannot be written safely.
- Restoring API access to Zoho's Recycle Bin. `ZohoCRM.settings.recycle_bin.READ`
  is not granted; restoring a deleted task remains a Recycle Bin UI action.
- Changing the Zoho → Nirvana direction: a Zoho task deleted in Zoho still
  trashes its Nirvana twin, unchanged.

## Decisions

**D1 — The provider reports a state, not a boolean.**
`TaskProvider` gains a state-bearing read alongside `fetch()`. For Nirvana the
read walks the default state and `state="trash"` and returns
`active | completed | trashed | absent`, where a trash hit with `done=True` is
`completed` and a trash hit with `done=False` is `trashed`.
*Alternative*: keep `fetch()` and add a second `fetch_trashed()`. Rejected —
two calls leave the caller to re-derive the mapping, which is where the
current bug lives.

**D2 — The state is read from both buckets, and `done` decides completion.**
The state read walks the default bucket and the trash bucket; a task with
`done=True` is COMPLETED wherever it sits, a trashed task that is not
completed is TRASHED, and a task in neither bucket is ABSENT. The poll's
separate trash walk is folded into the state read rather than remaining a
side channel with its own failure mode.
*Alternative*: keep the trash walk and only fix the orphan sweep. Rejected —
the trash walk would remain the only place the truth is learned, so a single
failed walk (it currently swallows rate-limit errors into an empty list)
would still let a completed task read as absent.

**D3 — The observed state is persisted on the linked pair.**
A new `sync_state.external_state` column (`active|completed|trashed|absent`,
default `active`) records the last observation. It is written by every sweep
that observes the pair, and it is **not** overwritten when the provider cannot
be read — the recorded value is retained.
*Alternatives*: (a) infer the state from Zoho's own Status — rejected, it
cannot distinguish "completed then removed" from "never seen"; (b) a separate
table — rejected, the pair row already exists and is keyed by the Zoho id.

**D4 — The mapping is a single decision point.**
Given the observed state of a Nirvana task, the Zoho action is:

| observed | Zoho action | reason reported |
|---|---|---|
| `active` | field sync (unchanged) | — |
| `completed` | `Status = <terminal status>` | (no deletion) |
| `trashed` | delete → Recycle Bin | "trashed" |
| `absent` | delete → Recycle Bin | "vanished" |

`completed` outranks `trashed`, so a task that was finished and later thrown
away is completed — the rule the trash walk already applied, kept.
*Alternative*: mirror trash as a Zoho `Status` value. Rejected: the picklist
cannot be enumerated under the current scope, and an unknown picklist value
would make the write fail silently.

**D5 — Deletion stays recoverable.** Both delete paths use Zoho's `DELETE`,
which is a soft delete into the Recycle Bin. The service never issues a
hard delete, and no path erases a Zoho record's data.

**D6 — One email per cycle, full detail per task.** The deletion report keeps
the cycle-summary shape and gains the full Zoho record per deleted task:
subject, due date, priority, status, Zoho id, Nirvana id, reason. Deletion
reports are never suppressed or deduplicated — the existing notification filter
already treats deletion lines as always-notable — while per-task errors keep
their existing dedup behaviour.
*Alternative*: one email per deleted task. Rejected: that is the 2026-10-20
flood, and the Resend daily quota is finite.

**D7 — The orphan sweep reads the recorded state.** A pair whose Nirvana task
is absent from the active state is resolved by the absent-state rule, not by
the "missing" inference. When the provider's state cannot be read, the pair is
skipped entirely — no cycle is counted, no deletion happens. The two-cycle
confirmation, the first-cycle threshold alert and the kill-switches stay as
they are.

**D8 — The provider's trash read is bounded and cheap.** The state read
performs at most one extra walk per sweep, and the walked pages are the same
`page_size`/`max_pages` bounds the poll already uses. The trash walk is
already performed every 15 minutes, so the added cost is one default-state
walk per sweep — the mirror image of today's arrangement.

## Risks / Trade-offs

- [A sweep that observes a state and writes it before acting could record a
  state and then fail to mirror it] → write the observed state only after the
  Zoho action succeeds, so a failed write is retried rather than remembered.
- [The trash bucket grows without bound (54 tasks today, mostly test
  residue)] → the walk is already paginated and capped; the recorded-state
  design means old trash entries are harmless once their pairs are resolved.
- [Deleting a Zoho task for a task that was merely completed in Nirvana
  would be a regression] → `completed` outranks `trashed`, and the E2E gains a
  direction that asserts a completed Nirvana task leaves the Zoho task alive
  with a terminal Status.
- [The new column needs a migration on a live database] → the migration is
  additive with a server default, applied before the new code is deployed.
- [More Zoho writes per cycle as completed tasks are mirrored] → the
  completion write is idempotent: a Zoho task already carrying the terminal
  status is left alone.
