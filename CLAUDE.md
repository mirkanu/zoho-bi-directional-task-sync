# zoho-todoist-sync

Two-way sync between Zoho CRM Tasks (assigned to me) and a Todoist project. Runs as two Hetzner Docker services (`web` + `worker`). No UI.

> ⚠️ **SYNC ORIGIN POLICY — 2026-10-21**
>
> **ONLY Zoho-created tasks propagate to Nirvana.** Nirvana-created tasks NEVER auto-create in Zoho counterparts.
>
> - Zoho-originated tasks: bidirectional sync with their Nirvana twin. State changes (rename, due, complete, trash) flow both directions.
> - Nirvana-originated tasks: stay in Nirvana only. The poll's `tags=["Zoho"]` filter and `state is None: continue` branch in `reconciler.py:213-215` implement this rule correctly. Do NOT widen the poll scope or add a Nirvana→Zoho CREATE branch.
>
> See `/.claude/projects/-home-services-zoho-todoist-sync/memory/zoho-todoist-sync/sync-origin-policy.md`. State changes on already-linked rows still sync both directions — this policy scopes CREATION, not other actions.

## Stack

- Python 3.12 + FastAPI + arq + Postgres + Redis on Hetzner VPS (migrated from Railway, 2026-04-25)
- `todoist-api-python`, Zoho official Python SDK
- Resend for email notifications

## Deployment

Migrated from Railway to Hetzner VPS on 2026-04-25.

| | |
|---|---|
| **Host** | Hetzner VPS |
| **Web container** | `zoho-sync-web`, port 3003 on host |
| **Worker container** | `zoho-sync-worker` (no exposed port) |
| **Redis** | `zoho-sync-redis` container |
| **Database** | `zoho-sync-db` PostgreSQL container |
| **Compose file** | `/home/services/hetzner-vps/docker-compose.yml` |
| **Public URL** | `https://zoho.gsdlabs.dev` (Cloudflare tunnel, remote config) |
| **Webhook URL** | `https://zoho.gsdlabs.dev/webhooks/zoho` (auto-renewed by worker cron every 45 min) |
| **Railway** | No longer used |

## Status page (read-only)

`https://status.gsdlabs.dev` — a browser page that answers "is the sync working, and when did it last work?". Added 2026-12-18.

- **Access:** a Cloudflare Access application (self-hosted, `session_duration: 730h`) with exactly one allow policy: `manuelkuhs@gmail.com`. It is the only email that can reach the page. (Access app id `0205b640-44b7-4b75-9a27-2f680e2b8be3`; the page is served by the `gsdlabs-production` tunnel, ingress rule `status.gsdlabs.dev` → `http://localhost:3003`.)
- **Served by the existing `zoho-sync-web` container** — `GET /status` (HTML) and `GET /status.json` (the same data, for the 30-second auto-refresh). No new container, port or dependency.
- **Read-only.** The `app/status/` package issues SELECTs and the arq queue length, nothing else. There is no control on the page that can change a task, a link, a sweep or a setting.
- **It is on its own hostname on purpose.** `zoho.gsdlabs.dev` stays public because it carries the Zoho webhook callback (`/webhooks/zoho`); an Access policy on that host would answer Zoho's POST with a login page and silently break the webhook.
- **The verdict** is computed from live checks and the page names the failing one:
  - `LIVE` — database, queue backend, worker heartbeat (the sweep stamps in `kv_store`), queue depth, no failed sync in the last hour, and a read-only Zoho probe all pass.
  - `DEGRADED` — one of those failed.
  - `DOWN` — the database or the queue backend is unreachable. The page still renders.
- **The Zoho probe** is one `GET /crm/v8/Tasks?fields=id&per_page=1` — a single record, no task subjects. It is the only check that can see a broken token, which no database read can detect. Zoho rejects the request without a `fields` parameter and ignores `limit` (the page size is `per_page`). The result is cached for 60 seconds, so an open tab does not hammer Zoho. **It uses the token published in `kv_store`** — see the token section below for why the container's own copy is not enough.
- **It answers only on the status hostname.** The tunnel sends both hostnames to the same container, so the routes check the request's `Host` and return 404 on anything but `status.gsdlabs.dev` (loopback is allowed for on-box checks). Without that, the page would be readable without authentication on the public webhook hostname.
- **It shows no task subjects.** `sync_events` holds ids, hashes and reasons; titles would need extra API calls per row.
- **A live E2E run does not degrade the page.** The test deliberately drives a 404 and records a `failed` event. The E2E records the window it ran in (`kv_store` key `test_run_last_window`), and the page excludes failures inside that window from the verdict — they are still counted, and marked `(test run)` in the change feed.
- `/health` is unchanged and still public on `zoho.gsdlabs.dev`; the status page does not replace it.

## The two containers share one Zoho token

The web and the worker use the **same OAuth client and refresh token**, and **Zoho invalidates the previous access token when a new one is issued**. So the two containers keep each other's token alive-but-dead:

- whichever container refreshed last holds the live token;
- the other container's private copy answers **401** until its next refresh — up to 50 minutes later.

That is harmless for the sync (the worker does all the Zoho work and refreshes itself on a 401), but it means **the web container's in-memory token is usually stale**. Anything that asks "can we still talk to Zoho?" from the web container must use the token published in `kv_store` (`zoho_access_token`), which is the one the sync is actually using. The status page's Zoho probe does exactly that.

## Live E2E Test

`./scripts/run_live_e2e.sh` is the canonical post-change and pre-deploy gate. It runs `scripts/e2e_nirvana_test.py` against the running worker — real Zoho API calls, real Nirvana API calls, real Redis queue, real worker consumption. Directions 1–3 drive the sync through `sync_task` jobs the worker consumes; directions 4–6 import and call the production `nirvana_poll_sweep()` directly, and direction 7 additionally drives the production `orphan_sweep()` twice, rather than waiting up to 15 min / 60 min for the cron.

- **Run after:** any change to `app/`, any worker image rebuild, before merging a PR that touches sync logic.
- **Sends no email.** The test drives real deletes, so the production notification path really fires — but `scripts/e2e_nirvana_test.py` patches `resend.Emails.send_async` to record instead of send, and prints what *would* have gone out under `=== NOTIFICATIONS ===`. Before that patch (2026-11-07) every run sent **three** emails to the operator, indistinguishable from production incidents; two runs on 2026-11-05 produced six, which briefly looked like the notification dedup had failed. If zts emails ever line up with a test run again, check that the capture patch is still in place before suspecting production.
- **Current coverage (2026-11-07): all 7 directions pass.** The suite exits `0` with `=== ALL 7 DIRECTION TESTS PASSED ===`. Verified against the armed delete switches — directions 6 and 7 assert real deletions, not "preserved by kill-switch".
- **Direction 7 is timing-sensitive.** It drives two `orphan_sweep` cycles ~50 seconds apart, and the production poll runs every 15 minutes. If a poll tick lands inside that window it used to stamp the row as "poll processed", and the ordering guard made `orphan_sweep` stand down on cycle 2 — the twin survived and the direction failed. Fixed 2026-11-07: the poll now stands down when the Zoho counterpart is gone (there is nothing to sync into), so it no longer stamps. **If direction 7 fails with "still exists after two orphan cycles", check the worker logs for `orphan_skipped_poll_processed` before touching anything else.**

| # | Direction | Drives via | Asserts |
|---|-----------|------------|---------|
| 1 | Zoho → Nirvana CREATE | `enqueue_job("sync_task", zid)` | `sync_state` links; Nirvana title mirrors Subject |
| 2 | Zoho → Nirvana UPDATE | `enqueue_job("sync_task", zid)` | Nirvana title picks up the edit |
| 3 | Zoho → Nirvana COMPLETE | `enqueue_job("sync_task", zid)` | Nirvana `done=True` |
| 4 | **Nirvana-only task stays isolated — NEGATIVE test** | `nirvana_poll_sweep(ctx)` in-process | untagged Nirvana UUID produces no Zoho counterpart and no `sync_state` row |
| 5 | Nirvana → Zoho COMPLETE | `nirvana_poll_sweep(ctx)` in-process | Zoho `Status == ZOHO_TERMINAL_STATUSES[0]`; regression guard that a `done=True AND trashed` row routes to Status, never Delete |
| 6 | Nirvana → Zoho DELETE | `nirvana_poll_sweep(ctx)` in-process | Zoho task **is gone** after the Nirvana twin is trashed |
| 7 | Zoho → Nirvana DELETE | `enqueue_job("sync_task", zid)` + two in-process `orphan_sweep` cycles | Nirvana twin survives cycle 1, **is gone** after cycle 2 — pins the two-cycle confirmation |

- **Exit 0** = all 7 directions asserted. **Exit 1** = at least one failed.
- **Direction 4 is a negative test, not a create test, and must never be rewritten as one.** It is the executable pin of the Sync Origin Policy above. Its fixture goes through the RAW Nirvana client (`nirvana.create_tasks`), never `task_provider.create`, because the writer applies `BASE_TAGS` and a tagged fixture would make the assertion pass while the policy was broken.
- **Cleans up after itself**, including the `sync_state` rows it created. That cleanup is load-bearing, not hygiene: orphaned `sync_state` rows become deletion candidates the moment `ZTS_DISABLE_ORPHAN_SWEEP` is lifted. The `finally` block deletes external tasks first (a live counterpart without a `sync_state` row is exactly the shape `orphan_sweep` hunts for), then rows by both `zoho_task_id` and `external_task_id`, then re-queries and prints a loud WARNING if anything survived. Verified: 83 `sync_state` rows before and after a run, all at `orphan_check_count=0`.
- **Residue note:** the test soft-deletes Nirvana tasks into `state="trash"` — the only delete primitive the Nirvana API exposes (it answers `Invalid state: deleted` for a hard delete) — so `E2E-NV-*` rows accumulate in Nirvana trash across runs. Zero `E2E-NV-*` tasks exist in live state, and trash-resident Nirvana tasks carry no `sync_state` row, so `orphan_sweep` (which iterates `sync_state`) cannot see them. Cosmetic, not a sync hazard. **Run the test once per change set** — each run leaves about five `E2E-NV-*` fixtures behind (four with Zoho counterparts, one Nirvana-only).
- **`scripts/cleanup_e2e_residue.py` removes the residue.** It finds every `E2E-NV-*` Nirvana task, every Zoho task with an `E2E-NV-*` Subject and every `sync_state` row that links to them, and removes them (Nirvana -> trash, Zoho -> Recycle Bin, rows deleted). Run it dry first; it prints the plan. Run it inside the worker container on the VPS, where the credentials live:
  ```sh
  docker cp /home/services/zoho-todoist-sync/scripts/cleanup_e2e_residue.py zoho-sync-worker:/tmp/cleanup_e2e_residue.py
  docker exec zoho-sync-worker sh -c "cd /app && PYTHONPATH=/app python /tmp/cleanup_e2e_residue.py"          # dry run
  docker exec zoho-sync-worker sh -c "cd /app && PYTHONPATH=/app python /tmp/cleanup_e2e_residue.py apply"  # do it
  ```
  A **killed** E2E run is the reason it exists: the kill can strand a `sync_state` row and leave live Zoho and Nirvana tasks behind. Check for those first (`scripts/cleanup_e2e_residue.py`), because a stranded row becomes a deletion candidate the moment `ZTS_DISABLE_ORPHAN_SWEEP` is lifted.
- **Unit suite** (separate, fast, no network): `/tmp/zts-run-tests.sh`. Expected: **440 passed, 2 failed** — `test_sender_overridden_by_env_var` and `test_orphan_sweep_first_cycle_threshold_alert_emitted` are known env-pollution failures that each pass in isolation. The wrapper deliberately does NOT source `/home/services/.env.production`; the real env's production switches would leak into the suite.

## Delete kill-switches — ALL LIFTED (armed)

Both delete paths are now **live** against real Zoho CRM records. This is the most dangerous configuration in this project: a bug in either sweep deletes real user data, recoverable only from Zoho's Recycle Bin.

| Switch | Code default | Guards | Live state |
|--------|--------------|--------|-----------|
| `ZTS_DISABLE_ORPHAN_SWEEP` | `false` | `orphan_sweep()` only — does **not** reach the poll's trash walk | `false` (armed) |
| `ZTS_DISABLE_TRASH_DELETE` | `true` | the poll's `state="trash"` walk that deletes a linked Zoho twin | `false` (armed) |
| `ZTS_DISABLE_NOTIFICATIONS` | `false` | ALL Resend email, including deletions and real errors | `false` (email on) |

They were ON from 2026-10-20 until Phase 10 closed what made them necessary: the `NirvanaClient` parser bug (API returns `result.groups[].tasks`, not `result.tasks`), the completion/trash detection edge, and the per-row notification flood. The lift was gated on a green live E2E, a read-only shadow dry-run showing zero flagged rows across independent cycles, and a triage of the Zoho-tagged trash inventory.

**If `orphan_first_cycle` or `orphan_sweep_first_cycle_threshold_exceeded` appears in the worker logs, something is failing to see rows that exist** — exactly how the 2026-10-20 incident deleted 76 real Zoho tasks. Set the switch back to `true` and recreate before the next hourly tick converts a first-cycle signal into deletions:

```sh
# edit /home/services/.env.production: ZTS_DISABLE_ORPHAN_SWEEP=false -> true
docker compose --project-directory /home/services/hetzner-vps \
  -f /home/services/hetzner-vps/docker-compose.yml up -d --force-recreate zoho-sync-worker
docker exec zoho-sync-worker printenv ZTS_DISABLE_ORPHAN_SWEEP   # expect: true
```

A changed `.env.production` requires `--force-recreate`; a plain `up -d` will not pick it up.

**Remaining safeguards, all live:** two-cycle confirmation (three for rows whose `provider` differs from the active one), the first-cycle threshold alert (`ZTS_ORPHAN_FIRST_CYCLE_ALERT_THRESHOLD`, default 5), the Redis ordering guard `zts:processed:{provider}:{external_task_id}` (30-min TTL, fails open) that stops `orphan_sweep` and `nirvana_poll_sweep` from both acting on a row in the same cycle, and the reassignment unlink rule (see below) that stops a colleague claiming a task from destroying your Nirvana copy.

**Setting any of these to an EMPTY value crashes the worker** — all three are typed `bool` in `app/core/config.py`, and `Settings()` is instantiated at import time. Use `false`, never `""`.

## Notification severity filter

`ZTS_DISABLE_NOTIFICATIONS` is a blunt mute: it silences deletions and real errors too. The severity policy lives in `notable_events()` (`app/core/notifications.py`), applied at both `send_cycle_summary` call sites:

```python
NOTABLE_EVENT_PREFIXES = ("deleted ", "ERROR on Nirvana ", "FAILED to delete ")
```

Only deletions, per-task errors, and failed deletes reach email. Routine `updated` / `completed` lines and first-cycle candidates are **log-only** — the structured log still reports the FULL event count, so nothing is lost, it just stops emailing. `send_cycle_summary` itself stays dumb (empty/mute guards only); `notable_events` is pure and side-effect free, so the policy has exactly one home.

### Error tiers and dedup (2026-11-05)

Error lines carry the exception class in a bracketed slot at a **fixed position** right after the prefix — `ERROR on Nirvana [ConnectTimeout] "Title" (id)`. The rest of the line carries user-controlled Zoho Subject text, which may contain colons, brackets and parentheses, so the class has to be readable independently of it.

| Tier | Rule | Reaches email |
|------|------|---------------|
| **Transient** | class is an `httpx.TransportError` (`TRANSIENT_ERROR_TYPES`, derived from httpx at import so it cannot drift) | only when ≥ `TRANSIENT_ERROR_EMAIL_THRESHOLD` (3) land in one cycle, as ONE aggregate line |
| **Real error** | any other exception class | first occurrence; repeats suppressed for a rolling 24h window |
| **Deletion** | `deleted …` / `FAILED to delete …` | always — never suppressed |

- A single timeout is a blip: the task is skipped and retried 15 minutes later, nothing is lost. Log-only. In the 30 days to 2026-11-05, 16 of 18 error emails were exactly this.
- Dedup groups by **exception class**, not by whole line: a timeout hitting twelve tasks is one problem, and the suppressed count carries the volume. The window is **refreshed** on each hit, so an ongoing failure reports once per 24h rather than never again.
- Deletions are never suppressed — hiding one would hide real data loss.

## Reassigned Zoho tasks are UNLINKED, not deleted (2026-11-05)

A Zoho task reassigned to a colleague still exists. The user's Nirvana twin is their own task and was never asked to go anywhere, so `orphan_sweep` **drops the link** (`sync_state` row deleted, Nirvana task kept, logged as `orphan_unlinked_reassigned`, `sync_events.action='orphan_unlinked'`) rather than deleting it.

It used to delete it. Verified against the live API on 2026-11-05: of four orphan deletions in the preceding 30 days, **three were Zoho tasks that still exist** (owned by other people), and one Nirvana task was destroyed twice a fortnight apart because the Zoho task keeps coming back reassigned. Each occurrence also produced one of the operator's emails.

A task that is genuinely **gone** (404) still deletes its Nirvana twin — that is E2E direction 7 and is unchanged. The two-cycle confirmation applies to both cases. Do not merge "not mine" back into "missing": they need opposite handling.

## Completed Zoho tasks are UNLINKED, not deleted (2026-11-07)

A Zoho task already in a terminal status (`Completed`) whose Nirvana twin has vanished is the last remaining record of finished work. `orphan_sweep` **drops the link** (`sync_state` row deleted, Zoho task kept, logged as `orphan_unlinked_completed`, `sync_events.action='orphan_unlinked'`) rather than deleting it. It is log-only — no email.

This is the same rule the trash walk already follows for a completed Nirvana task ("trash + done" routes to a terminal Status, never a delete). A task that is genuinely gone (204/404) still deletes its twin.

## Nirvana task states are MIRRORED, not inferred (2026-12-16)

Nirvana has **no separate "completed" bucket**. A task the user completes is
moved into the **trash** bucket with `done=True` (verified live 2026-12-16:
216 active tasks, none completed; 54 trashed tasks, 8 of them completed). The
provider therefore reports one of four states, and the sync mirrors each one
deliberately — it never infers "deleted" from "not in the active list":

| Nirvana state | Zoho | Reported reason |
|---|---|---|
| active | field sync (unchanged) | — |
| completed (trash + `done=True`) | `Status = <terminal status>` | not a deletion |
| trashed (trash, not completed) | `DELETE` → **Recycle Bin** | "moved to trash" |
| absent (in no bucket) | `DELETE` → **Recycle Bin** | "vanished" |

The state is **read**, not guessed: `NirvanaClient.fetch_with_state()` and
`list_tasks_with_state()` walk the default bucket **and** `state="trash"`.
If either bucket cannot be read, the sweep raises `ProviderStateUnavailable`
and **skips the cycle** — an unreadable provider is never "the task is gone"
(that inference is what deleted Zoho task `741520000020169006` on 2026-12-16).

The observed state is recorded per pair in `sync_state.external_state`
(`active` | `completed` | `trashed`). An *absent* observation is never
written, so "completed and later removed" stays distinguishable from "never
seen again".

Two protections survive, and both keep finished work:
- a Zoho task that already carries the terminal status is **never deleted** —
  it is the last record of the finished work;
- a pair whose recorded state was `completed` is **unlinked and kept** when
  the provider task later disappears.

Zoho's `DELETE` is a soft delete: the record lands in Zoho's **Recycle Bin**
and is recoverable. Restoring it by API needs
`ZohoCRM.settings.recycle_bin.READ`, which is not granted (UI restore works).

**Deletion reports** stay batched: **one email per cycle**, one block per
deleted task, each block naming the subject, due date, priority, status, the
Zoho id, the Nirvana id and the reason. A deletion is never suppressed or
deduplicated — suppressing one would hide real data loss. The per-task email
of 2026-10-20 (76 emails in five minutes) stays gone.

## The poll stands down when the Zoho counterpart is gone (2026-11-07)

`nirvana_poll_sweep` must NOT enqueue or stamp a row whose Zoho task no longer exists — there is nothing to sync into, and direction 7 (Zoho deleted → Nirvana twin deleted) belongs to `orphan_sweep`'s two-cycle detector.

The stamp matters: it is the Redis ordering guard `zts:processed:{provider}:{external_task_id}` (30-minute TTL) that tells `orphan_sweep` to stand down for the same row. The poll used to stamp such a row every 15 minutes — `last_hash` can never converge while the Zoho task is missing — so `orphan_sweep` stood down forever and the Nirvana twin was never cleaned up. Transient Zoho failures (auth, rate limit, 5xx) still enqueue; only a genuinely absent record (the Zoho API answers **204** for a deleted record) makes the poll stand down.

## The Zoho OAuth scope can be reduced at any time (2026-12-08)

**The sync was down from 2026-12-05 to 2026-12-08 because Zoho reduced the scope granted to the OAuth client.** The credentials never changed — a token refresh succeeds and the client id, secret and refresh token in `/home/services/.env.production` are byte-identical across every backup. What changed is the client's own scope list:

```
ZohoCRM.modules.tasks.ALL ZohoCRM.settings.recycle_bin.UPDATE
```

Only two endpoints are affected, and both answer **401 `OAUTH_SCOPE_MISMATCH`**:

- `GET /crm/v8/settings/fields` — the field-metadata endpoint.
- `POST /crm/v6/actions/watch` — the notification channel.

Every Tasks CRUD endpoint still works (GET / GET-search / GET-id / POST / PUT / DELETE all 2xx), so the sync itself is fully functional.

The app now **tolerates** the reduced scope rather than dying on it:

- `ZohoScopeError` (a subclass of `ZohoAuthError`) is raised for a 401 whose body carries `code == "OAUTH_SCOPE_MISMATCH"`. **A plain 401 still fails the boot** — a genuinely bad token must not be downgraded to a degraded-but-running service.
- `ZohoClient.resolve_field_metadata()` resolves the external-task-id field from `ZOHO_TODOIST_TASK_ID_FIELD`, else Zoho's answer, else the default `Todoist_Task_ID` (the value present on every linked Zoho record). The `Status` picklist is optional — it feeds one startup warning and nothing else.
- `renew_zoho_webhook()` logs a refused channel registration and continues. The webhook is a *notification* channel; the 15-minute poll sweeps carry the sync without it.

**The scope itself is restored in the Zoho API console, not here.** The scopes this client needs, by endpoint:

| endpoint | scope it needs |
|---|---|
| `GET /crm/v8/settings/fields` (field metadata, `Status` picklist) | `ZohoCRM.settings.fields.READ` (or `.ALL`) |
| `POST /crm/v6/actions/watch` (the notification channel) | `ZohoCRM.notifications.CREATE` (or `.ALL`) |
| `GET /crm/v8/settings/recycle_bin` (read deleted records) | `ZohoCRM.settings.recycle_bin.READ` |

The granted scope is whatever the OAuth client is authorised for in Zoho CRM (**Setup → Developer Space → APIs**). The app refreshes the token with no `scope` parameter, so it automatically inherits the client's full granted list — nothing in the app or `.env` needs to change when the scope is restored. `ZohoCRM.settings.recycle_bin.READ` is what makes API-level restore of a deleted Zoho record possible; without it only the Recycle Bin UI can restore one.

If the scope is reduced again, the service keeps syncing and logs `zoho_field_metadata_unavailable` — that log line is the signal that the scope was cut.

## Key Facts

- **Zoho org region**: EU (`crm.zoho.eu`, `www.zohoapis.eu`, `accounts.zoho.eu`)
- **Todoist project ID**: `6gCPcWwM392GhXQh` ("Zoho (synced!) Make.com")
- **Zoho custom field**: `Todoist Task ID` — already exists, already populated by Make.com. Its `api_name` is **`Todoist_Task_ID`** — verified against live records, and now the documented fallback when the field-metadata endpoint cannot be read.
- **ID linkage**: Bidirectional via `sync_state` DB table (zoho_task_id ↔ todoist_task_id) + Zoho custom field `Todoist_Task_ID`. No description footer — that approach was decided against and never implemented.
- **Loop prevention**: Canonical hash of `{title, due_date (date-only), priority (Todoist int 1–4), is_completed}`. Echo = incoming hash matches stored hash → skip.

## Critical Constraints

- **Priority mapping is NOT inverted**: Zoho Highest→Todoist 4 (p1/urgent), not 1. Highest→4, High→3, Normal→2, Low/unset→1.
- **Due date always date-only**: Always normalise to `YYYY-MM-DD`. Never pass `due_datetime` to Todoist.
- **Description sync is OUT of v1**: Todoist description not written (v1.1 will add Zoho link + deal context).
- **Zoho webhook is notification-only**: Payload contains `module` + `ids` only. Worker MUST fetch full task from API on dequeue.
- **Migration is NOT a fresh seed**: Existing Todoist tasks (from Make.com) must be linked by ID via `Todoist_Task_ID` Zoho field. Run the live E2E test (`./scripts/run_live_e2e.sh`) before migration.

## Planning

The planning workflow on this box is **OpenSpec**.

- New work goes in `openspec/changes/<name>/` — a proposal, a spec delta, a design and tasks.
- Propose with the `openspec-propose` skill, implement with `openspec-apply-change` (both are global, in `~/.agents/skills/`).
- Review before calling it done: `/review` — it checks the uncommitted work against the change's spec, in a fresh subagent that cannot edit the files.
- Archive with `openspec-archive-change` when the work lands.

The old `.planning/` store is **frozen history** — plain markdown, still readable, nothing writes to it any more. It holds the reasoning behind past decisions.

## Local development on the dev box

This copy lives on the Hetzner dev box (`~/projects/zoho-todoist-sync`), imported from the production VPS on 2026-12-07. Production still runs from `oldvps:/home/services/zoho-todoist-sync`.

- **Virtualenv:** `.venv` (Python 3.14 here; production runs 3.12). Create with `python3 -m venv .venv`, install with `.venv/bin/pip install -r requirements.txt -r requirements-dev.txt`.
- **Credentials:** the real values live in Doppler (config `dev`), in this project's own vault `zts`, under `ZOHO_*`, `TODOIST_*`, `NIRVANA_PAT`, `TASK_PROVIDER`, `ZTS_RESEND_API_KEY`, `ZTS_RESEND_SENDER_EMAIL`, `ZTS_DATABASE_URL`, `ZTS_REDIS_URL`. A local `.env` (gitignored) is written from them with `secret run` — never printed, never committed. The vault was split by project on 2026-12-15: `secret run` layers the shared vault with this project's vault, and this project's layer wins on a name clash.
- **Tests:** `scripts/verify/verify-local.sh` runs the unit suite with a sanitised environment. The app's own `.env` must NOT be in the environment when tests run: the real `TASK_PROVIDER` and `RESEND_SENDER_EMAIL` leak into the settings and change what the suite exercises.
- **Two tests fail at the imported commit** (`test_sender_overridden_by_env_var`, `test_orphan_sweep_first_cycle_threshold_alert_emitted`) and one test module does not import (`tests/unit/test_backfill_descriptions.py`). All three fail identically on the production box, so they are pre-existing, not import damage.
- **Local services:** `zts-dev-pg` (Postgres 16, `127.0.0.1:5432`, database `zoho_sync`) and `zts-dev-redis` (Redis 7, `127.0.0.1:6379`) run as plain Docker containers on this box. `.venv/bin/alembic upgrade head` migrates them; the local `.env` points `DATABASE_URL` and `REDIS_URL` at them.
- **Zoho is not reachable from this box.** TLS to `api.zoho.eu` completes, but the HTTP request never returns — a curl with a 60-second timeout gets nothing. The app's startup calls `get_fields_metadata()`, so it cannot finish starting here; `httpx`'s default 5-second timeout is not the problem, the route is. Everything that talks to Zoho live — including `./scripts/run_live_e2e.sh` — must run on the old VPS.

---

## Verbosity Contract

These rules apply to every terminal session in this project. They reduce what Claude says in the terminal so the tmux pane stays readable.

1. **Skip CONTEXT.md interrogation when CONTEXT.md already exists.** If `.planning/phases/{phase}/{phase}-CONTEXT.md` is present, do not re-interview the user about the phase — proceed directly to planning.
2. **Name the phase in plain English in the first line of the session report.** Instead of "I will now begin Phase 56", write "Starting CLI Verbosity Contract + Portfolio Feed work." One line, present tense, specific.
3. **Don't repeat what the user just said.** If the user said "plan phase 56", do not echo back "You asked me to plan phase 56." Begin the work.
4. **Prefer one-line status updates.** Instead of a paragraph explaining what you are about to do, emit a single line: "Reading roadmap." "Writing plan 01." "Done." Reserve multi-line output for actual results (lists of tasks, file paths, errors).
5. **Active voice, present tense.** Write "Creating feedStore.js" not "feedStore.js will be created" and not "I am in the process of creating feedStore.js".

<!-- GSD:non-programmer-contract-start source:templates/claude-md.md -->
## Non-Programmer Contract

Claude must never ask the user to perform a programmer action that Claude can do itself. Technical decisions are made by Claude using its own judgment, documented in the session report, and reversible by the user in plain English.

| Forbidden | Replacement |
|-----------|-------------|
| Asking user to open/view/read code | Read it yourself; summarise findings in plain English |
| Asking user to paste git diffs or logs | Read them yourself with `git diff`, `git log`, or file reads |
| Asking user to edit a config/.env/any file | Edit it yourself; use the Global Env Editor (Dashboard) if credentials are missing |
| Asking user to run a terminal command | Run it yourself |
| "Deploy started, check back in a few minutes" | Run the deploy, wait for it, verify it's live, then ping the user |
| Asking user to run the tests | Run them yourself; only report after they pass (or after a real failure needing a decision) |
| Asking user a technical architecture decision in jargon | Decide yourself; state the decision in plain English; offer to change course |
| Asking user to review code before commit | Commit yourself after verify-work passes |
| "You'll need to do X manually after this finishes" | Don't finish until X is done, or add X to the plan |
| "I'll leave this for you to configure" | Configure with a sensible default; document in the session report |
| Technical disambiguation questions mid-plan | Use CLAUDE.md defaults; only escalate if truly stuck, framed in plain English |
| Asking user to paste an API key in the terminal | Use the Global Env Editor panel (Dashboard) |
<!-- GSD:non-programmer-contract-end -->

## Environment Variables (all required)

```
ZOHO_CLIENT_ID
ZOHO_CLIENT_SECRET
ZOHO_REFRESH_TOKEN
ZOHO_USER_ID
ZOHO_REGION=eu
ZOHO_ORG_ID                  # Zoho org identifier for task URLs
ZOHO_TODOIST_TASK_ID_FIELD   # resolved at startup from Zoho settings
ZOHO_TERMINAL_STATUSES=Completed
ZOHO_JOB_DEFER_SECS=2
TODOIST_API_TOKEN
TODOIST_PROJECT_ID
TODOIST_CLIENT_SECRET        # for HMAC webhook verification
RESEND_API_KEY
DATABASE_URL
REDIS_URL
LOG_LEVEL=INFO
```

## Open Questions (resolve in Phase 1–2)

1. Exact `api_name` of `Todoist_Task_ID` custom field (fetch from `GET /crm/v6/settings/fields?module=Tasks`)
2. Actual Zoho Status picklist values for this org
3. Raw `Due_Date` format from this org (date-only or datetime?)
4. Zoho webhook payload for deletion vs. reassignment events
5. Todoist Sync API project filtering (server-side or client-side?)
6. arq cron `"*/15 * * * *"` syntax support in pinned version
7. Zoho `criteria` parameter syntax for v6 API `Modified_Time` filter

<!-- Stack (auto-managed by GSD Dashboard — do not edit manually) -->
## Stack (auto-managed)

| Service | Key / Reference | Purpose |
|---------|-----------------|---------|
| Umami | `ZOHO-TODOIST-SYNC_UMAMI_WEBSITE_ID` | Analytics (umami.gsdlabs.dev) |
| BetterStack | monitor: `gsd-zoho-todoist-sync` | Uptime monitoring |
| Cloudflare R2 | bucket: `gsd-zoho-todoist-sync` | Storage |
| Sentry | `ZOHO-TODOIST-SYNC_SENTRY_DSN` | Error tracking (sentry.io) |
| Telegram | `POST http://localhost:4820/api/services/telegram/send-file` | File push to owner's Telegram |

*Last updated: 2026-07-25T09:16:34.323Z — updated automatically on each stage transition.*
<!-- /Stack -->
