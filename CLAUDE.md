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

## Live E2E Test

`./scripts/run_live_e2e.sh` is the canonical post-change and pre-deploy gate. It runs `scripts/e2e_nirvana_test.py` against the running worker — real Zoho API calls, real Nirvana API calls, real Redis queue, real worker consumption. Directions 1–3 drive the sync through `sync_task` jobs the worker consumes; directions 4–6 import and call the production `nirvana_poll_sweep()` directly rather than waiting up to 15 minutes for the cron.

- **Run after:** any change to `app/`, any worker image rebuild, before merging a PR that touches sync logic.
- **Directions 1–3** — Zoho-initiated `create`, `update`, `complete` propagating to Nirvana.
- **Direction 4** — **negative test.** A Nirvana-only task (created untagged, via the raw client) must stay isolated: no Zoho counterpart, no `sync_state` row. This enforces the Sync Origin Policy above. It is not a create test and must never be rewritten as one.
- **Directions 5–7** — Nirvana `complete` → Zoho terminal Status, Nirvana `trash` → Zoho delete, Zoho delete → Nirvana delete, all through the real poll or the real `sync_task`.
- **Exit 0** = all 7 directions asserted. **Exit 1** = at least one failed.
- **Cleans up after itself**, including the `sync_state` rows it created. That cleanup is load-bearing, not hygiene: orphaned `sync_state` rows become deletion candidates the moment `ZTS_DISABLE_ORPHAN_SWEEP` is lifted.
- **What it does NOT cover:** `orphan_sweep`. Passing this test does NOT justify lifting `ZTS_DISABLE_ORPHAN_SWEEP` — the kill-switch protects against `orphan_sweep` regression, which this test does not exercise. Lifting it additionally requires a dry-run of `orphan_sweep` observing a clean cycle twice in a row (Plan 10-08).

## Key Facts

- **Zoho org region**: EU (`crm.zoho.eu`, `www.zohoapis.eu`, `accounts.zoho.eu`)
- **Todoist project ID**: `6gCPcWwM392GhXQh` ("Zoho (synced!) Make.com")
- **Zoho custom field**: `Todoist Task ID` — already exists, already populated by Make.com. Exact `api_name` must be fetched from Zoho settings at startup (likely `Todoist_Task_ID` but verify).
- **ID linkage**: Bidirectional via `sync_state` DB table (zoho_task_id ↔ todoist_task_id) + Zoho custom field `Todoist_Task_ID`. No description footer — that approach was decided against and never implemented.
- **Loop prevention**: Canonical hash of `{title, due_date (date-only), priority (Todoist int 1–4), is_completed}`. Echo = incoming hash matches stored hash → skip.

## Critical Constraints

- **Priority mapping is NOT inverted**: Zoho Highest→Todoist 4 (p1/urgent), not 1. Highest→4, High→3, Normal→2, Low/unset→1.
- **Due date always date-only**: Always normalise to `YYYY-MM-DD`. Never pass `due_datetime` to Todoist.
- **Description sync is OUT of v1**: Todoist description not written (v1.1 will add Zoho link + deal context).
- **Zoho webhook is notification-only**: Payload contains `module` + `ids` only. Worker MUST fetch full task from API on dequeue.
- **Migration is NOT a fresh seed**: Existing Todoist tasks (from Make.com) must be linked by ID via `Todoist_Task_ID` Zoho field. Run the live E2E test (`./scripts/run_live_e2e.sh`) before migration.

## Planning

All planning artifacts in `.planning/`. Workflow: `/gsd-plan-phase`, `/gsd-execute-phase`.

After every plan execution completes, run `/gsd-verify-work` before reporting done — do not wait for a dashboard trigger.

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
