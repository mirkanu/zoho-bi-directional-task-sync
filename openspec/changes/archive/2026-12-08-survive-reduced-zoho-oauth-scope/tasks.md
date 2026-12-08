# Tasks

## 1. Scope-aware Zoho client

- [x] 1.1 Add a distinct exception for a Zoho 401 whose response body carries `code == "OAUTH_SCOPE_MISMATCH"`, and verify a unit test asserts that body yields the scope exception while a body-less 401 still yields the generic auth error
- [x] 1.2 Add a tolerant field-metadata method to `app/zoho/client.py` that returns the resolved api_name and the `Status` picklist, falling back to the `Todoist_Task_ID` default when the endpoint denies access, and verify unit tests cover the readable case, the scope-denied case and the empty-picklist case
- [x] 1.3 Verify the tolerant method logs a warning naming the endpoint and the scope cause when metadata is unavailable, and that the warning is absent on a successful read

## 2. Startup uses the tolerant path

- [x] 2.1 Make `app/main.py`'s startup use the tolerant field-metadata method instead of raising on a denied read, and verify the unit test asserts the lifespan completes with the api_name resolved to the default and the picklist empty
- [x] 2.2 Make `app/worker/settings.py`'s startup use the tolerant field-metadata method, and verify the unit test asserts `on_startup` completes with the api_name resolved
- [x] 2.3 Honour `ZOHO_TODOIST_TASK_ID_FIELD` as an override ahead of the default, and verify a unit test asserts the override wins when set and the default is used when it is empty
- [x] 2.4 Make the "terminal status missing from picklist" warning fire only when the picklist was actually read, and verify a unit test asserts the warning is absent when the picklist is unavailable

## 3. Webhook renewal failure is non-fatal

- [x] 3.1 Make `renew_zoho_webhook` in `app/worker/reconciler.py` log a refused channel registration and continue instead of propagating, and verify a unit test asserts the function returns without raising on a refused registration and that the refusal is logged

## 4. Unit suite

- [x] 4.1 Run `scripts/verify/verify-local.sh` and verify the suite is green apart from the two failures already documented as pre-existing (`test_sender_overridden_by_env_var`, `test_orphan_sweep_first_cycle_threshold_alert_emitted`) and that `tests/unit/test_backfill_descriptions.py` still does not import

## 5. Deployment and outage recovery

- [x] 5.1 Rebuild both `zoho-sync-web` and `zoho-sync-worker` images on the VPS from the merged checkout, and verify the image build dates are current and that the worker image contains the changed `app/` files
- [x] 5.2 Resolve the two orphaned `sync_state` rows (`741520000019689071`, `741520000019630001`) before the worker restarts, and verify no `sync_state` row remains whose Nirvana twin is absent while the Zoho task still exists
- [x] 5.3 Backfill the outage gap by enqueuing the ordinary `sync_task` job for the Zoho tasks created during the outage that have no `sync_state` row, and verify each gains a `sync_state` row and an external counterpart
- [x] 5.4 Restart `zoho-sync-web` and then `zoho-sync-worker` with both delete paths armed as before, and verify the worker container exists and is running, that `docker logs` shows no `ZohoAuthError` at startup, and that the health endpoint reports healthy
- [x] 5.5 Run `./scripts/run_live_e2e.sh` on the VPS and verify it exits 0 with all seven direction tests passed
- [x] 5.6 Verify the deployed checkout is at the merged commit and that `grep -rn "zoho-todoist-sync" README.md` shows only the intended remaining identifiers

## Workflow follow-up

- Sync the specs and archive this change once the review requirements are satisfied.
- Report the outcome — including the scope reduction and the fact that restoring the Zoho scope is an action for the account owner — on the tracker issue for this change.
