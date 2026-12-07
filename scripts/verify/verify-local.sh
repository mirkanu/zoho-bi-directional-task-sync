#!/usr/bin/env bash
# verify-local — the unit-suite gate for the dev-box copy of this project.
#
# It exists because the app's own `.env` must not be in the environment when
# the tests run: the real TASK_PROVIDER and RESEND_SENDER_EMAIL leak into the
# pydantic settings and change what the suite exercises (23 spurious failures).
#
# The env below is the same dummy set tests/conftest.py uses, exported so that
# `Settings()` can be constructed at import time. The real `.env` is moved
# aside for the duration of the run and put back afterwards.
#
# Known-failing at the imported commit (d2698a3), and identical on the
# production box — pre-existing, not import damage:
#   tests/unit/test_notifications.py::test_sender_overridden_by_env_var
#   tests/unit/test_orphan_sweep_safeguards.py::test_orphan_sweep_first_cycle_threshold_alert_emitted
#   tests/unit/test_backfill_descriptions.py (does not import)
set -uo pipefail

cd "$(dirname "$0")/../.." || exit 1

PY=".venv/bin/python"
[ -x "$PY" ] || PY="python3"

BACKED_UP=""
if [ -f ".env" ]; then
  BACKED_UP=".env.verify-local.bak"
  mv ".env" "$BACKED_UP"
fi

restore() {
  [ -n "$BACKED_UP" ] && mv "$BACKED_UP" ".env"
}
trap restore EXIT

env \
  ZOHO_CLIENT_ID=test-client-id \
  ZOHO_CLIENT_SECRET=test-client-secret \
  ZOHO_REFRESH_TOKEN=test-refresh-token \
  ZOHO_USER_ID=test-user-id \
  ZOHO_ORG_ID=test-org \
  TODOIST_API_TOKEN=test-todoist-token \
  TODOIST_CLIENT_SECRET=test-todoist-client-secret \
  TODOIST_PROJECT_ID=6gCPcWwM392GhXQh \
  NIRVANA_PAT=test-nirvana-pat \
  RESEND_API_KEY=test-resend-key \
  DATABASE_URL=postgresql+asyncpg://test:test@localhost:5432/test \
  REDIS_URL=redis://localhost:6379/0 \
  "$PY" -m pytest -q --ignore=tests/unit/test_backfill_descriptions.py "$@"
rc=$?

if [ "$rc" -eq 0 ]; then
  echo "verify-local: unit suite green"
else
  echo "verify-local: unit suite reported failures (rc=$rc)"
fi
exit "$rc"
