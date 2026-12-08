# Proposal

## Why

The project syncs Zoho CRM Tasks with **two** task managers — Todoist and
NirvanaHQ — but the public face of the project says otherwise. The GitHub
repository is still `zoho-todoist-sync`, the README documents only the Todoist
path (it never mentions Nirvana, `TASK_PROVIDER`, or `NIRVANA_PAT`), and the
README does not name the hard problem the service actually solves.

That hard problem has a precise name that the README currently describes only
in prose: **echo suppression**, i.e. loop prevention in a bidirectional sync.
A change in system A triggers a change in system B, which triggers a change
back in system A. This project defeats that with four distinct mechanisms —
canonical-hash echo suppression, `sync_state` identity linking, the Redis
same-cycle ordering guard, and two-cycle orphan confirmation — and that
engineering is the most interesting thing about the repository. A reader who
arrives today concludes it is a narrow one-provider script.

Renaming the project to **Zoho Bi-directional task sync** and rewriting the
README around both providers and around echo suppression fixes the mismatch
between what the code does and what the documentation claims.

## What Changes

- **Rename the project.** Display name becomes "Zoho Bi-directional task
  sync" (repo slug `zoho-bi-directional-task-sync`). The GitHub repository is
  renamed via the GitHub API (`PATCH /repos/{owner}/{repo}` with `new_name`);
  GitHub redirects the old URL, and the README's clone URL is updated to the
  new one.
- **Rewrite the README** as a provider-agnostic document:
  - `TASK_PROVIDER=todoist|nirvana` becomes the organising idea; both
    providers are documented side by side (credentials, env vars, what each
    provider does and does not support — e.g. Nirvana has no priority mapping
    and no description field).
  - The setup steps cover both providers (Zoho OAuth, Todoist token,
    NirvanaHQ PAT, Resend key) rather than Todoist only.
  - A provider comparison states the real differences: Todoist carries the
    priority mapping, NirvanaHQ ignores Zoho priority entirely; both write a
    link back to Zoho at creation and neither writes it back on update;
    NirvanaHQ's only delete primitive is `state="trash"`.
  - The feature list is rewritten around the bidirectional guarantees
    (Zoho→provider push, provider→Zoho poll, origin policy) instead of around
    Todoist-specific vocabulary.
- **Document the de-duplication problem and its four mechanisms**, with the
  technical names: canonical-hash echo suppression, `sync_state` identity
  linking, the Redis same-cycle ordering guard (`zts:processed:{provider}:{external_task_id}`),
  and two-cycle (three for mixed-provider rows) orphan confirmation.
- **Non-code scope, deliberately.** Environment variable names
  (`TODOIST_*`, `NIRVANA_PAT`, `ZTS_*`), the `TASK_PROVIDER` value set, the
  Docker service names, the production path
  `/home/services/zoho-todoist-sync`, the Python package name in
  `pyproject.toml`, the email subject prefixes `[zoho-todoist-sync]`, and the
  local checkout path are **unchanged**. Renaming those would be a deploy
  change to a live service with armed deletion paths; it is out of scope here
  and recorded in the design as a deliberate decision, not an oversight.

## Capabilities

### New Capabilities

- `project-identity`: how the project presents itself publicly — display
  name, GitHub repository name and URL, and the naming of the code artefacts
  that carry the old name so that a future rename knows what it must touch.
- `readme-content`: the contract the GitHub README must satisfy — that it
  documents both task providers, that it explains the echo-suppression
  problem and each de-duplication mechanism by name, and that its setup
  instructions are executable for either provider.

### Modified Capabilities

- None. The project has no established `openspec/specs/` capabilities yet;
  the sync engine's existing behaviour is unchanged by this change.

## Impact

- **Documentation:** `README.md` is rewritten in full. The repo's only
  English-language entry point.
- **Repository metadata:** the GitHub repository is renamed
  `mirkanu/zoho-todoist-sync` → `mirkanu/zoho-bi-directional-task-sync`.
  GitHub redirects the old path and issues a redirect notice to old clones;
  `git remote set-url` on any existing clone must be updated separately.
- **No code, schema, dependency, runtime or production impact.** `app/` is
  untouched, so `./scripts/run_live_e2e.sh` is not required by this change
  (it is the gate for changes under `app/`, and there are none here).
- **Not touched:** the armed delete paths, the Resend notification layer, the
  kill-switches, the production Docker compose file, and every secret.
- **Tooling note:** `gh` is not installed on the dev box. The rename is
  performed with the GitHub REST API using the account-wide `GITHUB_TOKEN`
  from Doppler via the `secret` wrapper, so no token value is ever printed.
