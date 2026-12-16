# Tasks

## 1. Provider state read

- [x] 1.1 Add a provider-side state type (`active`, `completed`, `trashed`, `absent`) and a state-bearing read to the `TaskProvider` protocol, keeping the existing `fetch()` contract intact, and verify the protocol's existing implementers still satisfy it
- [x] 1.2 Implement the Nirvana state read: walk the default state and `state="trash"` with `tags=["Zoho"]`, classify a trash hit as `completed` when `done` is true and `trashed` otherwise, and return `absent` only when neither walk contains the id; verify unit tests cover all four outcomes
- [x] 1.3 Make the Nirvana state read retain the last known state when the trash walk cannot be read, and verify a unit test asserts that a read failure does not yield `absent`
- [x] 1.4 Implement the Todoist state read so it reports `active` for a found task and `absent` for a missing one, and verify the Todoist unit tests still pass unchanged

## 2. Durable state on the linked pair

- [x] 2.1 Add a `sync_state.external_state` column with a server default and an Alembic revision that adds it, and verify the migration applies cleanly to a database created from the previous head
- [x] 2.2 Record the observed state on every linked pair that a sweep observes, and retain the previous value when the provider cannot be read; verify unit tests assert both the write and the retention
- [x] 2.3 Add a lookup that returns a linked pair together with its recorded state, and verify it returns `active` for rows written before the migration

## 3. Mirroring the observed state into Zoho

- [x] 3.1 Route a `completed` observation to a write of the configured terminal status on the Zoho task, and verify a unit test asserts the Zoho task is not deleted in that case
- [x] 3.2 Make the completion write idempotent — a Zoho task already carrying the terminal status is left alone and produces no new sync event — and verify a unit test asserts no write is issued
- [x] 3.3 Route a `trashed` observation to a deletion of the Zoho task, and verify a unit test asserts the delete is issued and the reported reason is that the provider task was trashed
- [x] 3.4 Route an `absent` observation to a deletion of the Zoho task with the reported reason that the provider task vanished, and verify a unit test asserts both the delete and the reason
- [x] 3.5 Make `completed` outrank `trashed` when a task is observed as both, and verify a unit test asserts the Zoho task is completed rather than deleted

## 4. Sweeps act on the recorded state

- [x] 4.1 Change the poll sweep to use the state read instead of its separate trash walk, and verify the poll still enqueues the same syncs for an active task that changed
- [x] 4.2 Change the orphan sweep so a provider task that is absent from the active state is resolved by the absent-state rule rather than by the missing-twin inference, and verify a unit test asserts the resolution reason
- [x] 4.3 Make the orphan sweep skip a pair entirely when the provider's state cannot be read — no cycle counted, no deletion — and verify a unit test asserts the cycle counter does not advance
- [x] 4.4 Keep the two-cycle confirmation, the first-cycle threshold alert and both kill-switches behaving as they do today, and verify the existing safeguard unit tests still pass unchanged

## 5. Deletion reporting

- [x] 5.1 Extend the deletion report so each deleted task carries its subject, due date, priority, status, Zoho id, provider task id and the reason for the deletion
- [x] 5.2 Keep one notification per deletion cycle regardless of how many tasks were deleted, and verify a unit test asserts a single notification for several deletions
- [x] 5.3 Ensure deletion reports are never suppressed or deduplicated, while per-task error reports keep their existing dedup behaviour, and verify unit tests cover both

## 6. Live verification

- [x] 6.1 Add an E2E direction that completes a linked Nirvana task and asserts the Zoho task survives with a terminal Status, and verify the direction runs against the live API
- [x] 6.2 Add an E2E direction that trashes a linked Nirvana task without completing it and asserts the Zoho task is deleted and the deletion report names the task in full
- [x] 6.3 Run the full live E2E suite and verify all directions pass and no residue is left behind
- [x] 6.4 Update `CLAUDE.md` so the Nirvana state model, the mirroring table and the deletion report are described, and verify the documented behaviour matches the implemented behaviour

## Workflow follow-up

- Apply the migration to the production database before deploying the new worker image.
- Deploy with `ZTS_DISABLE_ORPHAN_SWEEP=true` for the first cycle, then re-arm once the state read is observed working in the logs.
- Archive the change after the project's review requirements are satisfied.
