# Tasks

## 1. Repository rename

- [x] 1.1 Rename the GitHub repository to `zoho-bi-directional-task-sync` via `secret run -- curl -X PATCH https://api.github.com/repos/mirkanu/zoho-todoist-sync -d '{"new_name":"zoho-bi-directional-task-sync"}'` and verify the response reports `name: zoho-bi-directional-task-sync` (no token value printed)
- [x] 1.2 Update the local remote with `git remote set-url origin https://github.com/mirkanu/zoho-bi-directional-task-sync.git` and verify with `git remote -v` that no old URL remains
- [x] 1.3 Verify the old URL `https://api.github.com/repos/mirkanu/zoho-todoist-sync` still resolves after the rename (GitHub redirect) and that the new URL serves the repository

## 2. README rewrite — identity and framing

- [x] 2.1 Retitle the README to "Zoho Bi-directional task sync" with a subtitle naming Zoho CRM Tasks ↔ Todoist / NirvanaHQ, and verify the first heading renders as the new display name
- [x] 2.2 Update the clone URL and directory to the new repository name, and verify the URL in the README matches `git remote get-url origin`
- [x] 2.3 Carry over the personal-project and 100%-AI-generated notices above the main content unchanged in meaning, and verify both appear before the first section

## 3. README rewrite — provider-agnostic content

- [x] 3.1 Replace the Todoist-only intro and feature list with a bidirectional framing covering both providers, including the origin policy (only Zoho-created tasks propagate; provider-created tasks never auto-create a Zoho counterpart, while state changes on linked tasks still sync both ways), and verify no sentence claims a provider-created task is mirrored into Zoho
- [x] 3.2 Add a provider comparison section stating that Todoist carries the priority mapping while NirvanaHQ ignores Zoho priority entirely, that both write a link back to Zoho at creation (Todoist description / NirvanaHQ note) which is never synced back, and that NirvanaHQ's only delete primitive is `state="trash"`, and verify each claim against `app/core/priority.py`, `app/nirvana/writer.py` and `app/nirvana/description.py`
- [x] 3.3 Rewrite the setup steps to cover Zoho OAuth, the provider selector, both providers' credentials, the Resend key, the env file, `docker compose up -d` and Zoho webhook registration, and verify each step yields a working configuration with no variable the README never introduced
- [x] 3.4 Rewrite the environment variable table from `app/core/config.py::Settings` fields so every required variable appears, including `TASK_PROVIDER`, `TODOIST_API_TOKEN`, `TODOIST_PROJECT_ID`, `TODOIST_CLIENT_SECRET`, `NIRVANA_PAT` and the `ZTS_*` kill-switches, and verify the table against the class field list with no required variable missing

## 4. README rewrite — the de-duplication problem

- [x] 4.1 Rewrite the intro paragraph to name the feedback-loop problem in bidirectional sync (a change in one system triggers a change in the other, which triggers a change back) and verify the wording appears before the mechanisms section
- [x] 4.2 Add a section naming the four de-duplication mechanisms with their technical names — canonical-hash echo suppression, `sync_state` identity linking, the Redis same-cycle ordering guard `zts:processed:{provider}:{external_task_id}`, and two-cycle orphan confirmation — and verify all four names appear
- [x] 4.3 State that an incoming change whose canonical hash matches the hash last written is dropped before it fans out, that the hash covers `{title, due_date, priority, is_completed}`, and that due dates are date-only and Zoho Highest maps to Todoist 4 — and verify each against `app/core/hash.py` and `app/core/priority.py`
- [x] 4.4 State the safety rules that guard real deletions — two-cycle confirmation (three for mixed-provider rows), the first-cycle threshold alert, and the `ZTS_DISABLE_ORPHAN_SWEEP` / `ZTS_DISABLE_TRASH_DELETE` kill-switches — and verify the described defaults match `app/core/config.py`

## 5. Verification and commit

- [x] 5.1 Run `grep -rn "zoho-todoist-sync" README.md` and verify the only remaining hits are intentional (if any), and record the surviving old-name identifiers outside the README — the `[zoho-todoist-sync]` email subject prefixes in `app/zoho/writer.py`, `app/nirvana/writer.py` and `app/todoist/writer.py`, the `pyproject.toml` package name, the production path `/home/services/zoho-todoist-sync`, the dev checkout path, the script mount paths, and the incident-recovery scripts
- [x] 5.2 Confirm no file under `app/` was modified (`git diff --stat -- app/`) and that no env var name, Docker service name or production path changed, and verify `git diff --name-only` lists only `README.md` and the OpenSpec change artefacts
- [x] 5.3 Commit and push the README rewrite, then verify the renamed repository's README renders with the new title, both providers documented and the four mechanisms present (`git push` succeeds against the new remote)

## Workflow follow-up

- Archive the change after the project's review requirements are satisfied.
- Verify the archived result.
