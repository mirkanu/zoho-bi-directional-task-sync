#!/usr/bin/env bash
# Run the live E2E sync test against the running Hetzner worker.
#
# Exercises the Zoho <-> Nirvana pipeline end-to-end using the actual
# production code path. Directions 1-3 enqueue sync_task into Redis and
# the running zoho-sync-worker consumes them. Directions 4-6 import and
# call nirvana_poll_sweep() directly (the cron runs every 15 min, which
# is not waitable inside a 600s wrapper) — same function, same ctx.
# Cleans up after itself, including the sync_state rows it created.
#
# Direction 4 is a negative test (sync-origin policy, 2026-10-21): a
# Nirvana-only task must stay isolated — no Zoho counterpart, no
# sync_state row. It is not a create test.
#
# This is the canonical "is the sync working?" sanity check. Run after
# any change to app/ and after rebuilding the worker image.
#
# IMPORTANT — what this does NOT cover: orphan_sweep. Passing this test
# does NOT by itself justify lifting ZTS_DISABLE_ORPHAN_SWEEP;
# orphan_sweep needs its own dry-run against a non-empty sync_state,
# observed across two consecutive cycles (Plan 10-08).
#
# Exit 0 = all 7 propagation directions asserted.
# Exit 1 = at least one direction failed (assertion or error printed).
#
# NOTIFICATIONS: the test sends NO email. It drives real deletes, so the
# production notification path really fires — the test patches
# resend.Emails.send_async to record instead of send, and prints what
# would have gone out under "=== NOTIFICATIONS ===". Before that patch
# (2026-11-07) each run sent three emails to the operator that were
# indistinguishable from production incidents.
#
# Usage:
#   ./scripts/run_live_e2e.sh
#
# No flags, no env overrides — uses whatever's in
# /home/services/.env.production at run time.

set -euo pipefail

cd /home/services/hetzner-vps

# 900s, not 600s: direction 7 now drives TWO full in-process orphan_sweep
# cycles once ZTS_DISABLE_ORPHAN_SWEEP is lifted, and each sweeps all ~83
# sync_state rows. A `timeout` kill lands mid-try/finally and strands
# sync_state rows this exact plan exists to eliminate — orphaned rows become
# deletion candidates the moment the sweep is armed.
timeout 900 docker compose run --rm --no-deps \
  -e PYTHONPATH=/app \
  -v /home/services/zoho-todoist-sync/scripts:/work \
  zoho-sync-worker \
  python /work/e2e_nirvana_test.py
