# Design

## Context

See proposal.md — Why.

What shapes the implementation:

- The web container (`zoho-sync-web`) already holds an async SQLAlchemy session factory and an arq Redis pool in `app.state`, and already serves `GET /health` from exactly those. The status page is a second read-only route on the same container — no new service, no new port, no new compose entry.
- `GET /health` deliberately makes **no live Zoho calls**, and its status rules were written for a machine consumer. The status page needs a different verdict (it must prove Zoho answers) and a different output (HTML), so it is a separate router rather than a widening of `/health`. `/health` keeps its current shape and its current consumer.
- The worker writes its last-run stamps into `kv_store`: `reconciler_last_run` (15 min), `nirvana_poll_sweep_last_run` (15 min), `orphan_sweep_last_run` (hourly). These are the cheapest available evidence that the worker is alive; the worker container itself has no health endpoint.
- `sync_events` is the change feed and already holds action, source, `zoho_task_id`, a JSON `detail` and `created_at`. It holds ids, hashes and reasons — never task subjects. Subjects would need extra Zoho calls, so they are not shown.
- The kill-switch states are already parsed into `Settings` (`zts_disable_orphan_sweep`, `zts_disable_trash_delete`, `zts_disable_notifications`), so the page reads them from configuration rather than re-parsing the environment.
- The `gsdlabs-production` tunnel is **remote-configured**; its ingress rules live in the Cloudflare API, not in a file on the box. The account already holds ten Access applications with the same shape this one needs: self-hosted, one email rule, `session_duration: 730h`.
- `zoho.gsdlabs.dev` carries the Zoho webhook callback. Putting an Access application on that host would make Zoho's POST receive a login page.

## Goals / Non-Goals

**Goals:**
- One browser page that answers "is the sync working, and when did it last work".
- Zero write paths: nothing in the request handling can change service state.
- Zero new infrastructure: no container, no port, no dependency, no migration.
- No change to `zoho.gsdlabs.dev`'s public behaviour.

**Non-Goals:**
- Not a monitoring system: no alerting, no history beyond what the service already records, no uptime series.
- Not a dashboard of task content: no subjects, no descriptions, no per-task detail.
- Not a second sync surface: the page cannot trigger, retry or cancel a sync.
- Not a general-purpose auth mechanism: access control is entirely Cloudflare Access's job.

## Decisions

**D1 — A new hostname, `status.gsdlabs.dev`, rather than a path on the existing one.**
The webhook callback must stay publicly reachable, so an Access application cannot cover `zoho.gsdlabs.dev` wholesale. A path-scoped Access application (`zoho.gsdlabs.dev/status`) would technically work, but it puts an authenticated surface and an unauthenticated callback on one host, where a later rule change can silently break one or the other.
*Alternative considered:* path-scoped Access on the existing host — rejected; the failure mode (a webhook receiving a login page) is exactly the outage this project has already suffered once (the 2026-12-05 scope reduction).
*Cost:* one DNS CNAME, one tunnel ingress rule, one Access app. All three are reversible by deleting the same objects.

**D2 — The status page is served by the existing `zoho-sync-web` container on port 3003.**
The tunnel already routes `zoho.gsdlabs.dev` to `http://localhost:3003`; a second hostname to the same origin needs no new container, no new compose service and no new published port.
*Alternative considered:* a separate lightweight container for the page — rejected; it would need its own image, its own database credentials and its own health story, and would duplicate the DB/Redis plumbing the web container already has.

**D3 — Server-rendered HTML from one template, with a JSON endpoint for refresh.**
The page polls a JSON payload (`GET /status.json`) every 30 seconds and re-renders the banner and counters. Server-rendered HTML keeps the first paint meaningful without JavaScript, and the JSON endpoint keeps the refresh cheap. No Jinja2 dependency: the template is a single file read and `str.format`-style substitution, which is enough for a fixed card layout.
*Alternative considered:* a JS front-end framework — rejected; it would add a build step to a service that currently ships one Python image.

**D4 — The health verdict is computed from independent checks, each of which can fail on its own.**
Checks: database reachable; Redis reachable; worker heartbeat fresh (the newest of the sweep stamps within its window); Zoho answers a read-only probe; queue depth below the backlog threshold; no `failed` event in the last hour. LIVE requires all of them; a single failure is DEGRADED; an unreachable database or Redis is DOWN. The page names the failing check rather than only showing a colour.
*Alternative considered:* reuse `/health`'s status computation — rejected; it is scoped to the worker's reconciler and treats "errors in 24h" as an error signal, which would make the page red on a single transient failure from a day ago.

**D5 — The Zoho probe is one `GET /crm/v8/Tasks` with `fields=id&per_page=1`, and is allowed to fail.**
The probe answers "can the service still talk to Zoho with the token it holds" — the failure mode that took the service down on 2026-12-05 and that no database read can detect. It is read-only and bounded to one record, and it asks for the `id` field only, so no task subject crosses the wire. A failed probe is a failed check, never a silent pass.
Two Zoho quirks shape the request: `GET /Tasks` rejects a call without a `fields` parameter (400 `REQUIRED_PARAM_MISSING`), and it ignores `limit` — the page size is `per_page`. A `limit=1` probe returns 200 records.
The probe result is cached for 60 seconds: the page refreshes every 30 seconds, and an open tab would otherwise make two Zoho calls a minute.
*Alternative considered:* infer Zoho health from the age of the last sync — rejected; the poll sweeps could be masking a broken token for a full cycle, and a stale row is exactly what the page must not report as "working".

**D6 — The probe is skipped gracefully when no access token is held.**
The web container refreshes its token at startup and every 50 minutes in a background task. If the token is missing the probe reports "unknown" rather than "failing", so a token-refresh blip is not reported as an outage.
*Alternative considered:* refresh the token inline from the probe — rejected; the page must not drive token lifecycle.

**D7 — Activity freshness windows are taken from the cron's own cadence.**
Poll and reconciler sweeps run every 15 minutes, the orphan sweep hourly, the webhook renewal every 45 minutes. The page marks an activity stale when it is older than twice its cadence, which tolerates one missed run without hiding two.
*Alternative considered:* a single global staleness threshold — rejected; it would flag the hourly orphan sweep as broken for three-quarters of every hour.

**D8 — Kill-switch state is rendered from `Settings`, and "deletion paths disarmed" is labelled unambiguously.**
`zts_disable_orphan_sweep=false` means the sweep is **armed** and can delete; `true` means it is disarmed. The page states the effective meaning ("deletes: armed") rather than echoing the raw boolean, because a raw `false` next to the word "delete" is dangerously ambiguous.

**D9 — No task subjects, and no per-row Zoho calls.**
`sync_events` carries ids, hashes and reasons only. The feed shows the Zoho task id, the action, the source, the reason and the time, and links out to Zoho rather than embedding titles. Fetching titles would mean one API call per feed row.
One field is not safe to show as-is: the `error` detail of a failed event is an arbitrary exception string, and a Zoho error body can echo task content. It is reduced to a status summary — `204 Not Found`, `400` — and anything that does not match that shape becomes `error`.
*Alternative considered:* store subjects in `sync_events` so the page can show them — rejected; that writes task content into the audit log and changes the shape of data the sync deliberately keeps minimal.

**D10 — The feed is bounded (25 rows) and rendered from a single indexed query.**
`sync_events` has an index on `created_at`; the query is `ORDER BY created_at DESC LIMIT 25`. No unbounded scans.

**D11 — The two deletion switches are labelled separately.**
`ZTS_DISABLE_ORPHAN_SWEEP` and `ZTS_DISABLE_TRASH_DELETE` are independent, and production has the sweep armed while the trash delete is disarmed. A single combined "deletes: disarmed" label would understate a live deletion path, so the page lists each switch on its own row and the combined label reads "armed", "disarmed" or "partly armed".

**D12 — The routes answer only on the status hostname.**
The tunnel sends both `status.gsdlabs.dev` and the public `zoho.gsdlabs.dev` to the same origin, so the Access application on the status hostname is not enough on its own: the same route would answer on the public hostname with no authentication at all. The status routes therefore check the request's `Host` and refuse anything that is not the status hostname, with a not-found response and no content. A loopback address is allowed, because the port is bound to `127.0.0.1` and checks run on the box itself.
*Alternative considered:* a tunnel-level path block for `zoho.gsdlabs.dev/status*` — rejected; it depends on the edge staying configured, and a silent change there would reopen the page. The application-level check travels with the code.
*Alternative considered:* the page's data as a separate container on its own port — rejected; it duplicates the database credentials and the Redis plumbing, and the route would still be mounted on the same app for the shared origin.

**D13 — Error text never reaches the page.**
The message of a database exception carries the host, the port, the database and the user name; a provider error body can echo task content. The page shows the exception class only ("ConnectionError", "ZohoAPIError") and the full text goes to the log. The same rule applies to the recorded failure reason in the change feed: it is reduced to a status summary.

**D14 — A test run's failures are attributed, not counted as a fault.**
The live E2E drives failures on purpose — a deleted Zoho task, a 404, a trash cascade. Those land in `sync_events` like any other failure, so a test run left the page reading DEGRADED for an hour, which is how a healthy service ends up looking broken. The E2E now records the window it ran in (`kv_store` key `test_run_last_window`), and the page excludes failures inside that window from the verdict. They are still counted, still listed in the feed, and marked "(test run)" there — a test never hides a real failure that happened next to it.
*Alternative considered:* deleting the test's audit rows after the run — rejected; the audit log is a record of what happened, and a test should not rewrite it. A window marker says "this was a test" without erasing anything.

**D15 — The browser renders the times.**
Every timestamp is emitted as a `<time>` element carrying the instant, and the page's script renders it with `Intl.DateTimeFormat` in the reader's locale and timezone, naming the zone. The server's own timezone never appears. Doing it in the browser is the only way to know the reader's timezone, and it needs no configuration.
*Alternative considered:* a configured server-side timezone — rejected; the reader may not be in the server's timezone, and the page has exactly one reader.

**D16 — The operational switches are states, not alarms.**
"Orphan sweep: armed" is the normal state of a live deletion path, and rendering it in a warning colour made a healthy page look alarming. The switches are rendered in the ordinary text colour, with an off switch quieter still. Colour on this page means a failed check and nothing else.

**D17 — The error counter counts the service, not the tests.**
The 24-hour error counter counted every failure in the audit log, including the ones the live E2E drove on purpose, so it read "5 errors" on a service that had never failed. The counter now excludes failures inside a recorded test window and states how many it excluded. The raw rows are still in the feed, marked "(test run)".

**D18 — The probe uses the shared token, not the container's private copy.**
The web and the worker share one OAuth client, and Zoho invalidates the previous token when a new one is issued. Whichever container refreshed last holds the live token; the other's private copy is dead until its next refresh — up to 50 minutes. The web container's copy was therefore usually stale, and the probe reported a broken service while the sync was running fine. The probe now asks with the token published in `kv_store`, which is the token the sync actually uses. The question the page answers is "can the service still talk to Zoho?", and the shared token is the honest answer to it.
*Alternative considered:* giving each container its own OAuth client — rejected; a second client in the Zoho console is an operational thing the page cannot own, and the shared token already answers the question correctly.

## Risks / Trade-offs

- **A Zoho probe per page load costs an API call** → one `GET` with `limit=1` per load, read-only, and the page is a handful of views a day. The probe is rate-limited by the page's own refresh interval.
- **The page renders a green banner while the poll path is silently broken** → the Zoho probe covers the credential path, the sweep stamps cover the cron path, and the banner names every individual check, so a partial failure is visible rather than averaged away.
- **The verdict could flap** → a failed check turns DEGRADED, not DOWN, unless the database or the queue backend is unreachable; only those two are DOWN.
- **Adding a hostname to a shared tunnel touches production routing** → the change is additive (a new hostname and a new rule), the existing `zoho.gsdlabs.dev` rule is left byte-identical, and rollback is deleting the CNAME, the ingress rule and the Access app.
- **The Access policy is the only thing between the page and the public internet** → the policy allows exactly one email, and the page contains no secrets: task ids, hashes and reasons only.
- **Serving the status page from the same process that serves the webhook** → a status-page bug that throws would sit in the web container; the page is therefore read-only and isolated in its own router, and the webhook path is untouched.
- **Rollback of the code alone leaves the hostname in place** → the tunnel rule and DNS entry are separate, reversible steps, and a 502 from a missing route is a visible failure rather than a silent one.

## Migration Plan

1. Land the code on the dev box, review it, and run the unit suite.
2. Deploy to the production VPS: sync the source tree, rebuild `zoho-sync-web`, `docker compose up -d zoho-sync-web`, and confirm `GET /health` still answers 200 (the healthcheck in compose gates on it).
3. Verify `GET /status` answers locally on the VPS (`curl 127.0.0.1:3003/status`) before any DNS change — an unreachable page behind a new hostname is a confusing failure.
4. Add the tunnel ingress rule, then the DNS CNAME, then the Access application and its allow policy — in that order, so no moment exists where a hostname resolves to an unprotected page.
5. Verify through the tunnel: unauthenticated request gets the Access login, the allowed email reaches the page, and `zoho.gsdlabs.dev/webhooks/zoho` still answers as before.
6. Rollback: delete the Access app, the CNAME and the ingress rule; the code change is a separate revert and is not required for the hostname to stop working.

## Open Questions

None. The hostname, the access rule and its session duration, the read-only nature of the page and the contents of the health verdict were all settled before this document was written.
