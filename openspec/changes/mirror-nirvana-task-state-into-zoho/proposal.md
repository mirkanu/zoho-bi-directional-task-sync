# Proposal

## Why

Completing or trashing a Nirvana task deletes the linked Zoho task instead of
mirroring the Nirvana state into Zoho, and the service cannot tell those cases
apart. `NirvanaClient.fetch()` answers existence with a single walk of the
default (non-trash) state, so a task that Nirvana holds in trash — completed or
merely trashed — is reported as "not found"; the orphan sweep reads that as
"the twin was deleted" and, two cycles later, deletes the Zoho task. Live
evidence (2026-12-16): Zoho task `741520000020169006` was deleted at 10:00
because its Nirvana twin `01a27556-…` was "missing", while a trashed-but-not-
completed twin (`741520000018280003`) was deleted at 11:15 by the trash walk.
The service must track Nirvana's task state and mirror it into Zoho, rather
than treating every non-active Nirvana task as a deletion.

## What Changes

- The task provider learns to report the **provider-side state** of a task —
  active, completed, trashed, or absent — instead of a binary found/not-found.
  For Nirvana this means walking both the default state and `state="trash"`.
- The sync records the observed provider state **durably per linked pair**, so
  that "was completed, now absent" is distinguishable from "never seen again",
  and so that a state learned in one cycle is not lost if a later walk fails.
- Nirvana-side state is mirrored into Zoho by an explicit mapping:
  - **completed** (in trash, `done=True`) → Zoho `Status` set to the
    configured terminal status (`Completed`);
  - **trashed** (in trash, not completed) → the Zoho task is deleted, which
    moves it into Zoho's Recycle Bin (recoverable, not destroyed);
  - **absent** (in neither walk) → the Zoho task is deleted into the Recycle
    Bin as well, and the deletion is reported with full task detail.
- Deletions are reported by **email with full detail** — one message per
  deletion cycle, one block per deleted task, each block naming the subject,
  due date, priority, status, Zoho id, Nirvana id and the reason for the
  deletion. Deletion notifications are never suppressed or deduplicated.
- The orphan sweep no longer deletes a Zoho task on a "missing" twin that was
  observed as completed or trashed; it acts on the recorded state instead.

## Capabilities

### New Capabilities
- `task-state-mirroring`: how the sync observes, records and mirrors the
  provider-side state (active / completed / trashed / absent) of a linked task
  pair, and how each state maps onto Zoho.

### Modified Capabilities
<!-- None. The existing capabilities (project-identity, readme-content,
     zoho-oauth-scope-tolerance) are unaffected by this change. -->

## Impact

- `app/nirvana/client.py` — `fetch()` and a new state-aware read; the trash
  walk becomes part of existence checks rather than a separate side channel.
- `app/providers/base.py` — the `TaskProvider` protocol gains a state-bearing
  read; the Todoist implementation keeps its current behaviour.
- `app/db/models.py` + a new Alembic revision — a per-pair column recording
  the last observed provider state.
- `app/worker/reconciler.py` — the poll's trash branch and the orphan
  sweep's missing-twin branch route on the recorded state instead of on
  "not found".
- `app/core/notifications.py` — the deletion report carries full task detail,
  one message per cycle rather than one per task.
- `app/worker/jobs.py` — the completion write path for the completed case.
- `scripts/e2e_nirvana_test.py` — new directions covering completed-mirroring
  and trashed-mirroring.
- Production behaviour: Zoho tasks that today are deleted because a Nirvana
  twin was completed will instead be marked `Completed`, and every deletion
  email will carry the full record.
