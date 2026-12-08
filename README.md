# Zoho Bi-directional task sync

> Zoho CRM Tasks ↔ Todoist **or** NirvanaHQ

> **Personal project:** This was built to solve a specific problem for the author. It works for that purpose. It has not been tested for general deployment and is not actively maintained — use it as inspiration or a starting point, not a supported tool.

> **100% AI-generated:** No code was written by hand. Every file was produced by [Claude Code](https://claude.ai/claude-code) via the [GSD workflow](https://github.com/open-gsd/gsd-core). The author is a non-programmer building personal tools with AI. PRs are welcome — if one arrives, Claude Code will review and merge it. Issues are unlikely to receive a response.

A two-way sync service between Zoho CRM tasks (assigned to you) and a single
task manager — **Todoist** or **NirvanaHQ**, chosen by one environment
variable. New Zoho tasks appear in the task manager within about a minute;
completions, title changes, and due date changes flow in both directions.

## The hard problem: echo suppression

The hard problem with any two-way sync is the feedback loop. A change in
system A triggers an update in system B, which triggers an update back in
system A, indefinitely — an update ping-pong that never settles and, in the
worst case, a delete that propagates both ways until there is nothing left.

This service defeats that with four mechanisms, each doing a different job:

1. **Canonical-hash echo suppression** — the core answer. For each task the
   service computes a canonical hash over exactly four fields —
   `{title, due_date, priority, is_completed}` — and stores it. When an
   incoming change arrives whose hash matches the hash it last wrote, the
   change is **dropped before it fans out**, not after. The echo never
   reaches the other system, so it cannot come back.
2. **`sync_state` identity linking** — a Postgres table holding the
   Zoho-task-id ↔ external-task-id pairing, which provider each row points
   at, the last hash written, and a missing-cycle counter. Identity comes
   from this table, not from titles, so two tasks with the same name are
   still two distinct tasks.
3. **The same-cycle ordering guard** — a Redis key
   `zts:processed:{provider}:{external_task_id}` with a 30-minute TTL. The
   15-minute poll and the hourly orphan sweep both fire at `:00`, so without
   this a single row could be acted on twice in the same cycle. The guard
   fails open: if Redis is unavailable, syncing continues.
4. **Two-cycle orphan confirmation** — a task that has vanished is not deleted
   on the first sighting. It must be seen missing on two consecutive cycles
   before its counterpart is deleted (three for rows whose stored provider
   differs from the active one, because those are more likely to be an
   API-shape problem than a real deletion).

## Behaviour

- **Zoho → provider:** new tasks and updates appear within ~60 seconds via
  Zoho webhook.
- **Provider → Zoho:** completions, title edits, and due date changes sync
  back on a 15-minute poll.
- **Loop-safe:** every task carries a canonical hash; echoed changes are
  dropped silently.
- **Origin policy — one-way creation.** Only **Zoho-created** tasks propagate
  to the task manager. A task you create *in* Todoist or NirvanaHQ never
  auto-creates a Zoho counterpart. This is deliberate: the sync exists to
  surface Zoho work, not to mirror the other way round. State changes on
  tasks that are *already linked* still sync in both directions.
- **Priority mapping:** Zoho Highest/High/Normal/Low maps to Todoist p1–p4
  correctly (Highest → p1, i.e. priority 4 — the mapping is deliberately
  **not** inverted).
- **Due dates are always date-only**, normalised to `YYYY-MM-DD` in both
  directions.
- **Email notifications:** Resend delivers a digest when tasks are created or
  deleted, and alerts on real errors. Routine "updated"/"completed" events
  are log-only, so the notification quota is not spent on noise.
- **Self-hosted:** runs as Docker containers (web + worker) with Postgres and
  Redis.

## Providers

One environment variable selects the task manager: `TASK_PROVIDER=todoist` or
`TASK_PROVIDER=nirvana`. Both are fully supported; the differences are real
and worth knowing before you pick:

| | Todoist | NirvanaHQ |
|---|---|---|
| Priority | Full mapping — Zoho Highest/High/Normal/Low ↔ p1–p4 | **Ignored.** Zoho priority is not written and not read; it is neutralised so it can never trigger a spurious overwrite |
| Link back to Zoho | Written as the task **description** at creation | Written as the task **note** at creation |
| Written back on update | No — the description is set once | No — the note is set once |
| Delete primitive | Task deletion | Soft delete only: `state="trash"`. NirvanaHQ's API exposes no hard delete |
| Credentials | `TODOIST_API_TOKEN`, `TODOIST_PROJECT_ID`, `TODOIST_CLIENT_SECRET` | `NIRVANA_PAT` |

Both providers are reached through the same `TaskProvider` interface, so the
sync engine, the hash, the sweep and the notifications are provider-agnostic.

> Note: the `TaskProvider` interface's own docstring says NirvanaHQ has "no
> description field". That comment is stale — NirvanaHQ notes are written at
> creation, same as Todoist descriptions.

## Stack

Python 3.12 · FastAPI · arq · SQLAlchemy · PostgreSQL · Redis · Zoho CRM API
· Todoist REST API · NirvanaHQ MCP REST API · Resend

> **Tip:** Not sure where to start? Paste the link to this page into [Claude](https://claude.ai), [ChatGPT](https://chat.openai.com), or any AI assistant and ask it to walk you through the setup. These tools can read GitHub pages and guide you step by step.

## Quick Setup

1. **Clone the repo**
   ```bash
   git clone https://github.com/mirkanu/zoho-bi-directional-task-sync.git
   cd zoho-bi-directional-task-sync
   ```

2. **Create a Zoho OAuth app** at [api-console.zoho.eu](https://api-console.zoho.eu)
   (Server-based Apps). Note the Client ID and Client Secret, and generate a
   Refresh Token with `ZohoCRM.modules.tasks` + `ZohoCRM.settings.fields` scopes.

3. **Choose your task manager and get its credentials**

   *For Todoist:* get an API token from Todoist Settings → Integrations →
   Developer, and note the ID of the project to sync into.

   *For NirvanaHQ:* get a Personal API Token (PAT) from your NirvanaHQ
   account settings.

4. **Get a Resend API key** at [resend.com](https://resend.com) for email
   notifications (free tier is fine).

5. **Copy and fill in the env file**
   ```bash
   cp .env.example .env
   # Set TASK_PROVIDER=todoist or TASK_PROVIDER=nirvana, then fill in the
   # credentials for that provider — see the table below.
   ```

6. **Start the services**
   ```bash
   docker compose up -d
   ```

7. **Register the Zoho webhook** pointing at `https://your-domain/webhooks/zoho`
   for the Tasks module (create/edit/delete events).

### Environment variables

| Variable | Description |
|---|---|
| `TASK_PROVIDER` | Which task manager to sync with: `todoist` or `nirvana` |
| `ZOHO_CLIENT_ID` | OAuth app Client ID |
| `ZOHO_CLIENT_SECRET` | OAuth app Client Secret |
| `ZOHO_REFRESH_TOKEN` | OAuth Refresh Token (long-lived) |
| `ZOHO_USER_ID` | Your Zoho user ID |
| `ZOHO_REGION` | `eu` or `com` depending on your Zoho account region |
| `ZOHO_ORG_ID` | Your Zoho organisation ID (for task URL generation) |
| `ZOHO_TODOIST_TASK_ID_FIELD` | API name of the Zoho custom field holding the external task ID. Left empty, it is resolved at startup from Zoho's field metadata, falling back to `Todoist_Task_ID` if that cannot be read. Set, it **overrides** both — use it when the field is named something else |
| `ZOHO_TERMINAL_STATUSES` | Comma-separated Zoho statuses treated as completed (default `Completed`) |
| `ZOHO_JOB_DEFER_SECS` | Seconds to defer a webhook job (default `2`) |
| `TODOIST_API_TOKEN` | Todoist personal API token |
| `TODOIST_PROJECT_ID` | ID of the Todoist project to sync into |
| `TODOIST_CLIENT_SECRET` | Todoist app secret (used for webhook HMAC verification) |
| `NIRVANA_PAT` | NirvanaHQ Personal API Token |
| `RESEND_API_KEY` | Resend API key for email notifications |
| `RESEND_SENDER_EMAIL` | From-address for notification emails (default `sync-alerts@resend.dev`) |
| `DATABASE_URL` | Postgres connection string |
| `REDIS_URL` | Redis connection string |
| `LOG_LEVEL` | Log level (default `INFO`) |

### Delete kill-switches

The orphan sweep and the trash walk delete **real** Zoho records. Both are
armed in production and both have a switch that stops them:

| Variable | Default | Effect when `true` |
|---|---|---|
| `ZTS_DISABLE_ORPHAN_SWEEP` | `false` | Stops the orphan sweep (which deletes a provider twin whose Zoho task has gone) |
| `ZTS_DISABLE_TRASH_DELETE` | `true` | Stops the provider-trash → Zoho delete path. **Note:** the code default is `true` (OFF); production runs with it set to `false` (armed) |
| `ZTS_DISABLE_NOTIFICATIONS` | `false` | Mutes all outbound email, including deletions and real errors |

> These are booleans. Set them to `true` or `false` — never to an empty
> value, which crashes the worker on startup.

`ZTS_ORPHAN_FIRST_CYCLE_ALERT_THRESHOLD` (default `5`) raises an alert when a
single sweep flags more than that many rows for the first time. A large
first-cycle count is an incident signal, not normal behaviour.

`ZTS_ORPHAN_MIXED_PROVIDER_CONFIRM_CYCLES` (default `3`) sets how many
missing cycles a row whose stored provider differs from the active one needs
before its counterpart is deleted.

## Development

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt -r requirements-dev.txt
.venv/bin/pytest          # unit suite, no network
```

The live end-to-end suite (`./scripts/run_live_e2e.sh`) drives real Zoho,
provider and Redis calls and is the gate before deploying any change under
`app/`. It sends no email — notifications are captured rather than sent.
