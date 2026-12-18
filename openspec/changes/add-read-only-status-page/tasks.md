# Tasks

## 1. Data layer for the status page

- [x] 1.1 Add `app/status/` package with a read-only data module that queries `sync_events` (latest 25 rows, `ORDER BY created_at DESC`), `sync_state` (linked-pair count), `kv_store` (the `reconciler_last_run`, `nirvana_poll_sweep_last_run` and `orphan_sweep_last_run` stamps) and the arq queue depth, using the session factory and Redis pool already on `app.state`. Verify with a unit test that the module returns the expected shapes and that it issues no INSERT, UPDATE or DELETE.
- [x] 1.2 Add a 24-hour counter query (syncs, errors, `echo_suppressed`) alongside the feed, and verify with a unit test that a seeded event set produces the expected counts.

## 2. Health verdict and the Zoho probe

- [x] 2.1 Implement the health checks — database reachable, Redis reachable, worker heartbeat fresh, queue below the backlog threshold, no failed sync in the last hour — and the rule that maps them to LIVE / DEGRADED / DOWN, with the failing check named. Verify with unit tests covering: all checks pass (LIVE), one check fails (DEGRADED, failing check named), database unreachable (DOWN).
- [x] 2.2 Implement the read-only Zoho probe as a single `GET /crm/v6/Tasks` with `limit=1`, treating a failed request as a failed check, and reporting "unknown" rather than "failed" when the container holds no access token. Verify with unit tests that a successful response passes, an error response fails, a missing token is "unknown", and that the request method is GET with no write parameters.
- [x] 2.3 Implement the activity-freshness rule — stale when a sweep stamp is older than twice its cron cadence (15-minute sweeps, hourly orphan sweep) — and verify with unit tests using a freshly stamped and an expired stamp.
- [x] 2.4 Implement the kill-switch readout from `Settings`, labelled by effect ("deletes: armed" when `zts_disable_orphan_sweep` is false, "deletes: disarmed" when true) and never as a bare boolean. Verify with unit tests for each of the three switches.

## 3. HTTP surface

- [x] 3.1 Add `GET /status` rendering server-side HTML from a template file with no template-engine dependency, and `GET /status.json` returning the same data as JSON for the auto-refresh. Verify with a test client that both routes answer 200, that the HTML contains the verdict and the feed, and that the JSON payload has the same verdict value as the HTML.
- [x] 3.2 Mount the status router from `app/main.py` and verify that the pre-existing `GET /health` route is unchanged in shape, status code and payload, and that the webhook routes are untouched.

## 4. Page content

- [x] 4.1 Build the page layout: the verdict banner with its green/amber/red state, the activity timestamps with stale markers, the counters, the kill-switch states and the recent-changes feed with action, source, Zoho task id, reason and time. Verify by rendering the page with seeded data and asserting each section appears.
- [x] 4.2 Add the 30-second auto-refresh against `/status.json` and the empty-feed message for the no-changes case. Verify with a test that a page rendered with no change records shows the empty message rather than an error, and that the refresh script is present and points at `/status.json`.

## 5. Verification

- [x] 5.1 Run the full unit suite on the dev box with a sanitised environment (`scripts/verify/verify-local.sh`) and confirm the only failures are the two known pre-existing ones (`test_sender_overridden_by_env_var`, `test_orphan_sweep_first_cycle_threshold_alert_emitted`).
- [x] 5.2 Run `./scripts/run_live_e2e.sh` on the production VPS and confirm all 7 directions still pass, and that no email was sent by the run.
- [x] 5.3 Deploy to the production VPS (sync the source tree, rebuild `zoho-sync-web`, `docker compose up -d zoho-sync-worker zoho-sync-web`), then confirm `GET /health` still answers 200 and `curl 127.0.0.1:3003/status` returns the page with a LIVE verdict.

## 6. Edge exposure

- [x] 6.1 Add the tunnel ingress rule for `status.gsdlabs.dev` to `http://localhost:3003` on the `gsdlabs-production` tunnel, leaving the `zoho.gsdlabs.dev` rule byte-identical, and add the `status.gsdlabs.dev` CNAME to the tunnel origin. Verify the tunnel configuration still lists the original hostnames unchanged.
- [x] 6.2 Create the Cloudflare Access application for `status.gsdlabs.dev` (self-hosted, `session_duration: 730h`) with one allow policy for `manuelkuhs@gmail.com`. Verify that an unauthenticated request to the hostname returns the Access login and that no other email is included in the policy.
- [ ] 6.3 Verify end to end: the allowed email reaches the page through the tunnel, the Zoho webhook callback hostname still answers without an Access challenge, and `GET /health` is still reachable on its own hostname. **Machine-verified 2026-12-18:** `https://status.gsdlabs.dev/status` answers 302 to the Access login; `POST https://zoho.gsdlabs.dev/webhooks/zoho` answers 200; `GET https://zoho.gsdlabs.dev/health` answers 200; `GET https://zoho.gsdlabs.dev/status` answers 404 (the routes answer only on the status hostname). **Still open:** the authenticated view itself — the one-time PIN goes to the operator's inbox and no browser is paired on the build box, so a human has to open the page once.

## Workflow follow-up

- Review the change with `/review` before archiving.
- Archive the change with `openspec-archive-change` after the implementation lands and the verification tasks are complete.
