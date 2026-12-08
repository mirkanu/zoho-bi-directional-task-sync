# Proposal

## Why

The deployed sync has been **down since 2026-12-05** — three days without a
single successful sync — and the cause is not the one the logs suggest.

The crash is `ZohoAuthError: 401 Unauthorized — GET /settings/fields?module=Tasks`
raised from `app/main.py:78` during the web service's startup. The credentials
are fine: the client id, secret and refresh token in
`/home/services/.env.production` are byte-identical across every backup
(sha256-verified), and a token refresh succeeds. What changed is the **scope
Zoho grants this OAuth client**.

Live probes against production on 2026-12-08, refreshing the token with no
`scope` parameter, return exactly:

```
ZohoCRM.modules.tasks.ALL ZohoCRM.settings.recycle_bin.UPDATE
```

That is the client's own scope list, not the request's. Two consequences
follow, and they are the whole of this change:

1. `GET /crm/v8/settings/fields?module=Tasks` now answers
   **401 `OAUTH_SCOPE_MISMATCH`**. Every `/settings/*` endpoint does.
   `app/main.py:78` and `app/worker/settings.py:115` both call it **at
   startup**, so `zoho-sync-web` crash-loops and `zoho-sync-worker` never
   starts at all (it is not merely unhealthy — the container does not exist,
   because `depends_on` web being healthy was never satisfied).
2. `POST /crm/v6/actions/watch` now answers **401 `OAUTH_SCOPE_MISMATCH`**
   too, so the Zoho webhook cannot be renewed.

Everything the sync actually needs still works. Live-verified on the VPS:

| endpoint | result |
|---|---|
| `GET /crm/v8/Tasks` | 200 |
| `GET /crm/v8/Tasks/search` (criteria) | 200 |
| `GET /crm/v8/Tasks/{id}` | 200 |
| `POST /crm/v8/Tasks` | 201 |
| `PUT /crm/v8/Tasks/{id}` (writes `Todoist_Task_ID`) | 200 |
| `DELETE /crm/v8/Tasks/{id}` | 200 |
| `GET /crm/v8/settings/fields` | **401 `OAUTH_SCOPE_MISMATCH`** |
| `POST /crm/v6/actions/watch` | **401 `OAUTH_SCOPE_MISMATCH`** |

So the service is failing on **one piece of metadata it barely uses**, and
on **one optional mechanism it can live without**. The metadata it needs is
the `api_name` of the custom field that holds the external task id — a
stable, human-chosen identifier (`Todoist_Task_ID`) that is already recorded
in every linked Zoho record and already used as the fallback constant in
`app/worker/jobs.py:319`. The `Status` picklist it also fetches is used for
exactly one thing: a startup warning that a configured terminal status is
missing from the picklist. The webhook is a *notification* channel; the
15-minute poll sweeps carry the sync without it.

The correct fix is to make the service **tolerate a reduced scope** rather
than die on it — because the scope can be reduced again, at any time, by
anyone with access to the Zoho API console, and a sync service that dies
when a non-essential permission is withdrawn is a sync service with a
single point of failure in someone else's admin console.

This change is scoped to *surviving* the reduced scope. Restoring the scope
itself requires the Zoho API console (the OAuth client's scope list) and is
**not** something this repository can do; it is recorded here as the
preferred upstream remedy, not as part of this work.

## What Changes

- **Field metadata resolution becomes non-fatal.** A failed
  `GET /settings/fields` no longer aborts startup. The `Todoist_Task_ID`
  api_name resolves from, in order: the `ZOHO_TODOIST_TASK_ID_FIELD`
  environment override if set; otherwise a documented default constant
  (`Todoist_Task_ID`), which is the value already present on every linked
  Zoho record in production.
- **The `Status` picklist becomes optional.** It is used only for a startup
  warning, so an unavailable picklist downgrades that warning rather than
  failing the boot. The warning must state plainly that the picklist could
  not be read, so a missing terminal status is distinguishable from an
  unreadable one.
- **Webhook renewal becomes non-fatal.** A failed `POST /crm/v6/actions/watch`
  is logged and the sweep continues; the 15-minute poll sweeps carry the sync
  on their own. The failure must be visible in the logs rather than silent.
- **The scope reduction is diagnosed, not just survived.** The service logs
  a specific, greppable warning when field metadata cannot be read, naming
  the endpoint and the likely cause (a reduced OAuth scope), so the next
  operator does not have to repeat this investigation.
- **Recovery from the outage itself.** The reconcile sweep only looks back
  `RECONCILE_LOOKBACK_MINUTES = 20`, so the three days of Zoho-side edits
  that happened while the service was down are *not* covered by simply
  restarting it. A backfill is required to close the gap.

### Not in scope

- **Restoring the Zoho scope.** That lives in the Zoho API console. The
  app-side change stands on its own: it is correct whether or not the scope
  is ever restored, and it is the only half of the fix this repository owns.
- **The two genuinely-orphaned `sync_state` rows.** Two rows
  (`741520000019689071`, `741520000019630001`) point at Nirvana tasks that
  are confirmed absent — verified by ID query, title query, an unfiltered
  249-task account scan, and every state bucket including `trash`. They are
  real orphans, and the orphan sweep would delete their live Zoho
  counterparts. They are handled as an operational data decision
  (recorded on the tracker), not as a code change here.

## Capabilities

### New Capabilities

- `zoho-oauth-scope-tolerance`: the service starts, keeps syncing, and
  keeps its delete paths armed when Zoho's granted OAuth scope is narrower
  than the endpoints the app calls — including the specific reduced-scope
  failure observed on 2026-12-05.

### Modified Capabilities

- None. The project has no established `openspec/specs/` capabilities yet;
  the sync engine's existing behaviour is unchanged by this change.

## Impact

- **Code:** `app/zoho/client.py` (a tolerant field-metadata path),
  `app/main.py` and `app/worker/settings.py` (startup uses it),
  `app/worker/reconciler.py` (webhook renewal failure handling).
  `app/core/config.py` gains no new environment variable — the existing
  `ZOHO_TODOIST_TASK_ID_FIELD` override is what it already claimed to be,
  and this change makes that true.
- **Deployment:** the fix is useless until the images are rebuilt. Both
  deployed images are stale relative to this checkout — `zoho-sync-web`
  was built 2026-07-28 and `zoho-sync-worker` 2026-11-07, and both differ
  from `app/` in the checkout (including `app/core/config.py`,
  `app/core/notifications.py`, `app/nirvana/client.py`,
  `app/nirvana/normalise.py`, `app/nirvana/writer.py` and
  `app/providers/base.py`). The fix must be deployed together with the
  stale-image refresh, or the deploy proves nothing about the code that
  will actually run.
- **Ops:** the service comes back up with both delete paths still armed
  (`ZTS_DISABLE_ORPHAN_SWEEP=false`, `ZTS_DISABLE_TRASH_DELETE=false`).
  Because the delete paths are armed and the outage left real orphan rows
  behind, the two orphaned rows are resolved **before** the worker is
  restarted, so a restored worker never acts on them unattended.
- **Data:** a backfill of the 2026-12-05 → 2026-12-08 gap. Four Zoho tasks
  were created during the outage and have no `sync_state` row; they are
  Zoho-origin tasks, so under the sync-origin policy they must propagate to
  the external provider.
- **Verification:** `./scripts/run_live_e2e.sh` on the VPS is the gate —
  it drives all seven directions against real Zoho, Nirvana and Redis, and
  direction 7 drives two real in-process `orphan_sweep` cycles.
- **Credentials:** unchanged. Nothing here reads, prints or writes a
  secret.
