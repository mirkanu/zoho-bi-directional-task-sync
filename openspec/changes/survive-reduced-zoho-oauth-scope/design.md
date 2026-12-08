# Design

## Context

See `proposal.md` — Why, for the incident and the live evidence. This
document covers the implementation shape.

Two constraints shape the approach:

- **The `Todoist_Task_ID` api_name is not really metadata — it is a
  constant.** Every one of the 34 linked Nirvana rows in production carries
  a Zoho record whose `Todoist_Task_ID` field holds a Nirvana UUID, so the
  api_name is `Todoist_Task_ID` and has been since the field was created.
  `app/worker/jobs.py:319` already treats `"Todoist_Task_ID"` as the
  fallback for *reading* that field. The metadata endpoint is therefore
  fetching a value the codebase already knows, over a permission that can be
  withdrawn.
- **The `Status` picklist has exactly one consumer**, a startup warning in
  `app/main.py:89` that a configured terminal status is absent from the
  picklist. Nothing else reads it.

## Goals / Non-Goals

**Goals:**
- The web service and the worker start under a reduced Zoho scope.
- The external-task-id field still resolves to a correct api_name, with the
  configured override taking precedence.
- The failure is diagnosable from the logs without repeating the
  investigation.
- The delete paths stay exactly as armed as they were before the outage.

**Non-Goals:**
- Restoring the scope (lives in the Zoho API console).
- Changing the api_name resolution *policy* — the override already existed
  and was documented as "resolved at startup if left empty"; this change
  makes it actually resolve.
- Any change to the sync engine, the origin policy, or the delete paths.

## Decisions

### 1. Fall back to a constant, not to "no field"

**Decision.** When field metadata cannot be read, resolve the
external-task-id field to `ZOHO_TODOIST_TASK_ID_FIELD` if set, else to the
constant `Todoist_Task_ID`.

**Why.** The alternative — continuing with an unresolved field — would make
every `write_todoist_id_to_zoho` call raise
`ZohoAPIError("todoist_task_id_api_name not resolved")`, which
`app/worker/jobs.py` catches and logs as non-fatal. The sync would keep
running but would **never write the external task id back to Zoho**, so every
re-sync would re-create a duplicate external task instead of linking to the
existing one. That is a silent data-duplication bug, which is strictly worse
than a loud startup failure.

**Alternative considered.** Fail the boot and require an operator to fix the
scope before the service returns. Rejected: it puts a single point of
failure in someone else's admin console, and it is the behaviour that
caused a three-day outage in the first place. A metadata read that the
service can survive losing must not be fatal.

**Consequence worth stating.** The fallback is also used when Zoho *can* be
read but reports no field with `Todoist` in its label. The api_name is then
the default constant rather than `None`, so the write-back path attempts a
`PUT` to a field that may not exist. Zoho rejects that write, the failure
is caught non-fatally by the job runner, and the sync continues — the same
outcome as before this change, when an unresolved api_name raised the same
error one step earlier. What the fallback buys is that the common case
(field present, scope missing) writes correctly instead of failing.

### 2. A tolerant client method, not a try/except at each call site

**Decision.** Add one method to `app/zoho/client.py` that returns the
resolved api_name and the picklist, treating an unreadable endpoint as
"no metadata" rather than raising. Both startup paths call it.

**Why.** There are exactly two call sites today (`app/main.py:78` and
`app/worker/settings.py:115`), and a third would be easy to add later.
Duplicating the fallback logic at each site is how the two would drift — and
drift here is a bug that only shows up as a duplicate external task weeks
later. One method, one fallback, one place to test.

**Alternative considered.** Catch `ZohoAuthError` at both call sites. Fewer
new lines, but it keeps the api_name constant in two places and re-implements
"which exceptions count as 'metadata unavailable'" twice. Note the client
raises `ZohoAuthError` for *any* 401, including a genuinely invalid token —
so the tolerant method must distinguish "the token is bad" from "this
endpoint is not permitted". The client already knows the difference: it can
read the response body's `code` field, which Zoho sets to
`OAUTH_SCOPE_MISMATCH` for a scope problem.

### 3. Tolerate a failed read; a broken token still fails the boot

**Decision.** The client raises a distinct exception for a 401 whose body
says `OAUTH_SCOPE_MISMATCH`. The tolerant path catches that, and it also
catches every *other* failure to read the endpoint — a 403, a 404, a 429, a
5xx, or a transport error. A plain 401 (a bad or expired token) still
propagates and still fails the boot.

**Why.** The first version of this change tolerated *only* the scope
mismatch. That was too narrow for the requirement it was written against —
"the service starts when the field-metadata endpoint cannot be read" — and
too narrow for the failure it exists to prevent. The 2026-12-05 outage was
three days of a startup crash-loop: the service refused to run because a
nice-to-have metadata read failed. A rule that says "only one specific
error is survivable" keeps that fragility for every other error, including
the transient network blips that will eventually happen at 03:00.

The one failure that must stay fatal is an *authentication* failure. The
token lifecycle is deliberately fail-fast (`INFRA-6`: refresh failure stops
the service), and a real auth failure must not be silently downgraded to a
degraded-but-running service. Zoho gives us the distinction for free in the
response body: `OAUTH_SCOPE_MISMATCH` for a permissions problem, anything
else for a token problem.

**Alternative considered.** Treat every 401 as fatal at startup, and any
error as tolerable. Rejected: it conflates two different failures with
opposite correct responses.

**Alternative considered.** Treat every error as tolerable, including a
broken token. Rejected: the service would start, look healthy, and fail
every API call — worse than not starting at all, because the failure would
be silent until a sweep noticed.

### 3a. The scope exception is raised from the shared response handler

**Decision.** `ZohoScopeError` is raised by the client's shared `_handle`,
so it applies to any endpoint, not just `/settings/*`. The tolerance for
it, however, lives in one place: `resolve_field_metadata`. Everywhere else
a scope mismatch is a hard failure.

**Why.** The distinction "permissions problem, not a token problem" is a
property of the *response*, not of the endpoint, so it belongs where the
response is read. But only the metadata read is *survivable*: the service
can run without it. A scope reduction on a data endpoint (say `PUT /Tasks`)
is not survivable — that is the sync itself — so it must not be swallowed
by the same reasoning. `sync_task` therefore handles `ZohoScopeError`
explicitly and before `ZohoAuthError`: it logs it, gives up on that job
(no token refresh — refreshing cannot fix a permissions problem), and lets
the reconciler pick the task up again. Nothing is deleted and nothing is
silently skipped.

### 3b. A successful read beats the default, all the way

**Decision.** When the metadata *can* be read, its answer is the answer.
The `Todoist_Task_ID` default applies only when the endpoint could not be
read at all.

**Why.** The default is a guess about an org we could not read. When Zoho
*could* be read and reported no field labelled "Todoist", it has told us
the field does not exist — substituting a guessed name there would turn a
clean early refusal (`write_todoist_id_to_zoho` refuses to write an
unresolved api_name) into a runtime `PUT` to a field that does not exist,
failing deeper in the task path where it is swallowed as non-fatal. The
"field not found" warning still fires either way, so the situation stays
diagnosable.

### 4. Non-fatal webhook renewal, with the refusal recorded

**Decision.** A refused `POST /crm/v6/actions/watch` is logged and the
sweep continues.

**Why.** The webhook is a *notification* channel. The sync is carried by
`reconcile_sweep` (every 15 minutes) and `nirvana_poll_sweep` (every 15
minutes), both of which poll the provider and the Zoho side independently
of any webhook. Losing the webhook costs latency (changes are noticed on
the next 15-minute sweep rather than instantly), not correctness.

**Alternative considered.** Keep webhook failure fatal. Rejected: it would
reproduce the same outage by a different route, and the sweep that carries
the sync does not depend on it.

### 5. The env override wins over Zoho's answer; Zoho's answer wins over
the default

**Decision.** Resolution order: explicit `ZOHO_TODOIST_TASK_ID_FIELD` →
Zoho's answer (when it reports such a field) → the `Todoist_Task_ID`
default.

**Why.** An explicit operator override must win — it is the only way to
point the service at a differently-named custom field, and it is the only
way to override a stale default. A successful read must beat the default,
because it is the live truth. The default is the last resort, and is
correct for this Zoho org.

**Note on the current behaviour.** `ZOHO_TODOIST_TASK_ID_FIELD` is currently
*logged and never used* — `app/core/config.py:13` defines it and
`app/main.py:38` logs it, but nothing resolves the field from it. The
README claims it is "resolved at startup if left empty". This change makes
that claim true, which is why the README needs no edit.

### 6. The outage gap is backfilled explicitly, not by widening the sweep

**Decision.** Backfill the gap with a one-off operation over the Zoho
tasks changed during the outage. Do **not** raise
`RECONCILE_LOOKBACK_MINUTES`.

**Why.** `RECONCILE_LOOKBACK_MINUTES = 20` is a steady-state parameter: the
sweep runs every 15 minutes, so 20 minutes is the correct overlap and no
more. Widening it to cover three days would make every sweep re-scan three
days of Zoho history on every run, forever, to compensate for a one-time
outage — a permanent tax paid for a transient event. It would also re-run
the create-or-link decision over every task touched in that window, which
is precisely the path that creates duplicates if it misjudges.

**Alternative considered.** Let the reconcile sweep's existing drift
detection handle it. It cannot: the sweep only looks at tasks modified in
the last 20 minutes, and the gap is three days wide. The orphan sweep's
drift detection *does* cover the window (it scans all `sync_state` rows),
but it only fixes rows that already exist — the four Zoho tasks created
during the outage have no `sync_state` row at all and are invisible to it.

### 7. The two orphaned rows are resolved before the worker restarts, not
by the worker

**Decision.** Resolve the two genuinely-orphaned `sync_state` rows
operationally, before restarting the worker, rather than letting a restored
worker act on them unattended.

**Why.** Both delete paths are armed in production
(`ZTS_DISABLE_ORPHAN_SWEEP=false`, `ZTS_DISABLE_TRASH_DELETE=false`) — by
design, after the 2026-10-22 dry-run gate. The orphan sweep would delete
the two live Zoho counterparts (`organise CEM1 cement trial`, `mgt: decide
EOL & variable length Taso approach`) on its second cycle, unattended,
because their Nirvana twins are genuinely gone. Those Zoho records are the
user's own live work; the deletion is *correct* under the current policy
but it is a real deletion of real records, and it should not be the
side-effect of an outage recovery. The E2E's direction 7 drives two real
in-process `orphan_sweep` cycles, so this has to be settled before the E2E
runs too.

**Alternative considered.** Temporarily disarm the orphan sweep, restart,
and re-arm after the E2E. Rejected: it changes the armed state of a live
production service to work around a decision that has to be made anyway,
and it would make the E2E's direction 7 assertion vacuous — the test would
pass because the sweep was disabled, not because the sweep is correct.

## Risks / Trade-offs

**[The default api_name is wrong for some other Zoho org]** → The default
is a fallback, not a substitute. Any deployment whose field is named
differently must set `ZOHO_TODOIST_TASK_ID_FIELD`; the startup warning
names the endpoint so the mismatch is diagnosable. For this deployment the
default is verified correct against live records.

**[A scope reduction silently degrades behaviour]** → The warning is
specific and greppable, and the two consumers of the metadata (the field
api_name and the picklist) are both observable: the api_name by the
Zoho field write, the picklist by the absence of the "terminal status
missing" warning. A reduction is loud in the logs rather than silent.

**[The tolerant path masks a genuinely broken token]** → Mitigated by
decision 3: only `OAUTH_SCOPE_MISMATCH` is downgraded. A plain 401 still
fails the boot.

**[Losing the webhook delays change propagation]** → Accepted. The poll
sweeps carry the sync; the cost is up to 15 minutes of latency on a change
that would otherwise be noticed within seconds.

**[The backfill creates external tasks for Zoho tasks that should not
propagate]** → The backfill only covers the four Zoho tasks that were
*created* during the outage window and have no `sync_state` row. Every one
is Zoho-origin (it exists in Zoho, and the origin policy says Zoho-created
tasks propagate to the external provider and provider-created tasks never
propagate the other way). The backfill enqueues the ordinary `sync_task`
job rather than writing rows directly, so the normal create-or-link
decision and the normal hash echo-suppression apply.

**[Rebuilding the images changes more than this fix]** → The deployed
images are stale by months, and rebuilding is required for the fix to be
verifiable at all. The live E2E is the gate for the rebuild as a whole, and
it exercises all seven directions against real records.

## Migration Plan

1. Merge the fix and the unit tests.
2. Rebuild both images on the VPS from the merged checkout.
3. Resolve the two orphaned `sync_state` rows, and record the resolution.
4. Backfill the outage gap (the four Zoho tasks created during the outage).
5. Restart `zoho-sync-web`, then `zoho-sync-worker`, with both delete
   paths armed as they were.
6. Run `./scripts/run_live_e2e.sh` on the VPS — all seven directions.
7. Verify the health endpoint reports healthy and that a real sync event
   lands.

**Rollback.** The code change is small and self-contained: reverting the
commit and rebuilding restores the previous behaviour. The operational steps
(3 and 4) are data changes, not code, and are individually reversible —
the row resolutions are recorded with their prior values, and the backfill
creates rows that can be deleted.

## Open Questions

None. Restoring the Zoho scope is a decision for the account owner, not a
design question for this change — the app-side behaviour is correct either
way.
