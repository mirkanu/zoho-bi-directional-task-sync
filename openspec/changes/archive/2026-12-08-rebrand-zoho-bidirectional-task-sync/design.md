# Design

## Context

See proposal.md for motivation.

Current state relevant to the approach:

- `README.md` is 3.9 KB and written entirely around Todoist: it names the
  repo `zoho-todoist-sync`, documents `TODOIST_API_TOKEN` / `TODOIST_PROJECT_ID`
  / `TODOIST_CLIENT_SECRET`, and never mentions `TASK_PROVIDER`, `NIRVANA_PAT`
  or NirvanaHQ — even though the shipped code has a full Nirvana provider
  (`app/nirvana/`, `app/providers/base.py::get_provider`) and the production
  deployment runs with `TASK_PROVIDER` selecting it.
- The repository name is `mirkanu/zoho-todoist-sync` (remote origin).
- `gh` is **not installed** on the dev box, so the rename cannot use
  `gh repo rename`. `GITHUB_TOKEN` (account-wide, in Doppler under
  `pi-gsdlabs-dev`/`dev`) is available through the `secret` wrapper.
- The old name also lives in identifiers that must NOT move in this change:
  email subject prefixes in `app/zoho/writer.py`, `app/nirvana/writer.py`,
  `app/todoist/writer.py`; the package name in `pyproject.toml`; the
  production path `/home/services/zoho-todoist-sync`; the dev checkout path
  `~/projects/zoho-todoist-sync`; script mount paths in
  `scripts/run_live_e2e.sh` and `scripts/e2e_nirvana_test.py`; and two
  incident-recovery scripts under `scripts/incident_2026_10_20/`.

## Goals / Non-Goals

**Goals:**

- The repository's public identity matches what the code does.
- The README is accurate enough that a reader can pick a provider and set the
  service up from it.
- The README names the de-duplication mechanisms precisely.

**Non-Goals:**

- Renaming anything inside `app/`, the environment variable namespace, the
  Docker service names, the Python package name, or the production path.
  These are deploy-coupled and touch a live service whose delete paths are
  armed; they are a separate change.
- Any change to sync behaviour. `app/` is untouched.
- Re-running `./scripts/run_live_e2e.sh` — the gate applies to changes under
  `app/`, and there are none.

## Decisions

### Rename the repository through the REST API, not `gh`

`gh` is not installed. `PATCH /repos/mirkanu/zoho-todoist-sync` with
`{"new_name": "zoho-bi-directional-task-sync"}` performs the rename, run
through `secret run -- curl` so the token value never reaches a transcript.
GitHub redirects the old path automatically.

*Alternative considered:* installing `gh` via apt. Rejected — it adds a
toolchain dependency to the box for a one-shot call, and the REST API is
already reachable.

*Alternative considered:* leaving the repository name alone and only
retitling the README. Rejected by the user: the repository name is the
project's identity on GitHub, and a reader who lands on
`zoho-todoist-sync.git` gets a signal the README then contradicts.

### Order: rename the repository first, then rewrite the README

The README's clone URL must be the new one. Renaming first means the README
is written once against the final URL, and any commit made between the two
steps is self-consistent.

*Alternative considered:* write the README first with the old URL and fix it
after. Rejected — it guarantees a commit in the history pointing at a
redirect.

### Use `git remote set-url` locally after the API rename

The API rename does not rewrite the local remote. The remote URL must be
updated explicitly, otherwise the next push goes to a redirect.

### Preserve the caveats verbatim

The two notices at the top of the README (personal project, 100% AI-generated,
not tested for general deployment) are load-bearing for a non-programmer
audience: they set the reader's expectation that this is a working personal
tool and not a supported product. They are carried over unchanged in meaning.

### Describe the de-duplication mechanisms by their real names

The README's prose already described the loop problem but not its solution by
name. The four mechanisms that actually exist in the code are:

1. **Canonical-hash echo suppression** — `app/core/hash.py::canonical_hash`
   over `{title, due_date, priority, is_completed}`; an incoming change whose
   hash equals `sync_state.last_hash` is dropped before it fans out. This is
   the one that answers "what stops the infinite loop".
2. **`sync_state` identity linking** — `app/db/models.py`; the
   zoho↔external task-id pairing, with a `provider` column so a row knows
   which side it points at, and `last_hash` as the echo-suppression anchor.
3. **Redis same-cycle ordering guard** — `zts:processed:{provider}:{external_task_id}`,
   30-minute TTL, fails open; stops the 15-minute poll and the hourly orphan
   sweep acting on the same row in the same cycle.
4. **Two-cycle orphan confirmation** — `orphan_check_count`; a missing task
   must be seen missing twice before its counterpart is deleted (three cycles
   for rows whose `provider` differs from the active one).

The README will name all four, with the first as the headline answer to the
loop problem and the rest as the supporting safety net.

*Alternative considered:* keep the README's existing one-paragraph prose and
only add a heading. Rejected — the existing prose describes the mechanism
without naming it, which is exactly the problem the user asked to fix.

### Keep the README provider-agnostic, with Todoist first

`TASK_PROVIDER` is the switch the code already exposes; the README should
organise around it rather than around Todoist, with Todoist documented first
because it is the simpler of the two. Differences that must be stated:
Nirvana's API response nests tasks under `result.groups[].tasks`; Nirvana has
no priority mapping (Zoho priority is deliberately ignored for Nirvana);
Nirvana's soft delete is `state="trash"`.

One correction to the earlier framing, found while reading the code: the
`TaskProvider` protocol docstring in `app/providers/base.py` claims "Nirvana
implementations accept and ignore it (Nirvana has no description field)", but
that comment is stale. `app/nirvana/description.py` builds a note and
`app/nirvana/writer.py` writes `item["note"]` at creation, exactly as Todoist
writes a description at creation. Both providers therefore write a link back
to Zoho at creation time, and neither writes it back on update. The README
states the real behaviour, not the stale comment.

### Enumerate, but do not change, the surviving old-name identifiers

`grep -rn "zoho-todoist-sync"` currently returns hits in the email subject
prefixes, `pyproject.toml`, the production path, the dev checkout path, the
script mount paths, and the incident-recovery scripts. The README's new
content plus the change documentation will name these, so the next rename
does not rediscover them from scratch. The rename itself leaves them alone.

## Risks / Trade-offs

- **[GitHub redirect breaks existing clones' `origin` URL]** → `git remote
  set-url origin` is part of this change's tasks, and the old URL still
  resolves for anyone who has not updated.
- **[README drifts from the code again]** → the README's provider section is
  written against `app/providers/base.py::get_provider` and
  `app/core/config.py`, and the env-var table is derived from the `Settings`
  fields, not from memory.
- **[A future reader assumes a code rename happened]** → the surviving
  old-name identifiers are enumerated in the change documentation and in the
  design's context section, so the gap between the public name and the
  internal names is explicit rather than surprising.
- **[The old repo name is embedded in the production path]** → renaming that
  path means moving a running service; it is deliberately out of scope and is
  recorded here as a known, accepted mismatch.

## Migration Plan

1. Rename the repository via the GitHub API (`PATCH /repos/.../new_name`).
2. Update the local `origin` remote URL.
3. Rewrite `README.md` against the new name and new clone URL; commit and
   push.
4. Verify the old URL still resolves and that the new one serves the README.

Rollback: the repository can be renamed back through the same API call, and
the README is a single file whose previous content is in git history.

## Open Questions

None. The display name, the repository slug, the provider presentation and
the emphasis on the four mechanisms were all settled with the user before
this design was written.
