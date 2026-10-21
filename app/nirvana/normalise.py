"""Nirvana-side normalisation. Pure functions only — no I/O."""
from app.core.normalise import NormalisedTask, normalise_due_date, normalise_title

# Placeholder — always overridden by app.worker.jobs._execute_sync, which
# replaces this with zoho_norm.priority before hashing (priority is a
# non-signal for Nirvana; see app/core/priority.py). The value here never
# reaches canonical_hash() unmodified in real sync_task execution, but
# nirvana_task_to_normalised must still return a valid NormalisedTask for
# direct/unit-test callers.
_IGNORED_PRIORITY_PLACEHOLDER = 1


def nirvana_task_to_normalised(task: dict) -> NormalisedTask:
    """Convert a raw Nirvana get_tasks() dict to NormalisedTask.

    Field mapping, verified by a read-only probe of the live API on
    2026-10-21 (all 243 default-state tasks):
      name      -> title          (243/243 present)
      due       -> due_date       (243/243 present; `duedate` is 0/243)
      done      -> is_completed   (243/243 present; `completed` is 0/243)

    Both legacy keys (`duedate`, `completed`) remain accepted as fallbacks.
    Reading only the legacy names made due_date always None and is_completed
    always False, which blinded the canonical hash to due dates and completion
    in both directions — see RESEARCH.md BLOCKER-1.

    D-08 stands: only the due field maps to due_date. Nirvana's distinct
    scheduled-start field is never read — no Zoho equivalent, deferred
    indefinitely.

    Priority: Nirvana has no priority mapping (2026-07-28 decision) — the
    placeholder value here is replaced by the caller (app.worker.jobs) with
    Zoho's own priority before hashing, so priority never causes a
    Nirvana-Zoho divergence. The same replacement must be applied by any code
    that compares a Nirvana normalisation against a Zoho one outside
    sync_task (see nirvana_poll_sweep's completion idempotence guard).
    """
    return NormalisedTask(
        title=normalise_title(task.get("name")),
        # BLOCKER-1 (RESEARCH.md, live probe 2026-10-21): the live API returns
        # `due` (ISO date string) and NEVER `duedate` — 0/243 tasks had the
        # latter. Reading only `duedate` made due_date permanently None, so
        # the loop-prevention hash ignored due dates in BOTH directions. Keep
        # the legacy key as a fallback: it costs nothing and covers any older
        # shape still produced by a fixture or a cached response.
        due_date=normalise_due_date(task.get("due") or task.get("duedate")),
        priority=_IGNORED_PRIORITY_PLACEHOLDER,
        # Same blocker: the live signal is the boolean `done` (243/243 tasks).
        # `completed` was 0/243 — reading only it pinned is_completed to False
        # forever, which is exactly why direction 5 was unreachable via the
        # hash path. The legacy `completed is not None` check is retained as a
        # fallback because the pre-2026 shape stored a date string there.
        is_completed=bool(task.get("done")) or task.get("completed") is not None,
    )
