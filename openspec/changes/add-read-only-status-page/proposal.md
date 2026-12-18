# Proposal

## Why

The sync service is invisible from the outside. When it stalls, the only signals are the Resend emails (deletions and errors only — routine syncs are log-only) and a `docker logs` session on the production VPS. There is no page that answers "is this thing actually working right now, and when did it last move a task?". A read-only status page, reachable in a browser behind Cloudflare Access, gives the operator that answer without touching anything.

## What Changes

- Add a read-only `GET /status` route to the existing FastAPI web container (`zoho-sync-web`), rendered as a server-side HTML page with a `GET /status.json` payload for the auto-refresh.
- The page shows: a single LIVE / DEGRADED / DOWN banner, the last sync time and its source, the last poll-sweep and orphan-sweep run times, 24-hour counters, the arq queue depth, the current kill-switch state, and the most recent changes taken from `sync_events`.
- The LIVE verdict is computed from live checks: Postgres, Redis, a fresh worker heartbeat, a read-only Zoho API probe, an undrained queue, and no recent failed syncs.
- Serve the page on a new hostname `status.gsdlabs.dev`, fronted by a Cloudflare Access application that allows only `manuelkuhs@gmail.com` with a 730-hour session duration (the pattern already used by the account's other Access apps).
- `zoho.gsdlabs.dev` is left untouched and stays public, because `https://zoho.gsdlabs.dev/webhooks/zoho` is Zoho's callback and an Access policy on that host would break the webhook.

Non-goals: no editing, no configuration, no controls of any kind on the page; no new service or container; no change to the sync, sweep or notification paths.

## Capabilities

### New Capabilities
- `status-page`: A browser-reachable, read-only operational view of the sync service — its health verdict, the recency of its background activity, its counters, and a recent-change feed — served behind Cloudflare Access with no way to act on it.

### Modified Capabilities
<!-- None. No existing spec's requirements change: this adds a capability
     rather than altering the sync, mirroring or scope-tolerance contracts. -->

## Impact

- **Code**: new `app/status/` package (router, template) mounted from `app/main.py`; a read-only Zoho probe helper. No new Python dependency (plain HTML, no template engine).
- **Deployment**: the existing `zoho-sync-web` image is rebuilt; no new container, port or compose service.
- **Cloudflare**: one DNS CNAME (`status.gsdlabs.dev`), one ingress rule on the `gsdlabs-production` tunnel, one Access application plus one allow policy. Done through the Cloudflare API using the shared `CLOUDFLARE_API_TOKEN` from Doppler; no credential is written to the repository.
- **Data**: reads only. `sync_events`, `sync_state`, `kv_store` and the arq Redis queue are queried; nothing is written, so no task, link or sweep state can be changed by looking at the page.
- **Risks**: the page must not make the Zoho probe expensive (one `GET /crm/v6/Tasks` with `limit=1` per load, read-only) and must not leak task subjects — `sync_events.detail` holds ids, hashes and reasons, and the page renders ids only.
