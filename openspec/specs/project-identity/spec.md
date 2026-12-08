# project-identity Specification

## Purpose

Defines how the project presents itself publicly: its display name, the GitHub
repository it lives in, and the set of in-repo identifiers that still carry the
old name so a future rename knows exactly what it must touch.

## Requirements

### Requirement: Project display name
The project SHALL be presented publicly under the display name "Zoho
Bi-directional task sync".

#### Scenario: Reader encounters the project
- **WHEN** a reader opens the project's GitHub page or README
- **THEN** the title identifies the project as "Zoho Bi-directional task sync"

#### Scenario: Name reflects the actual scope
- **WHEN** the display name is read
- **THEN** it names bidirectional syncing rather than a single task manager,
  because the service supports Todoist and NirvanaHQ

### Requirement: GitHub repository name
The GitHub repository SHALL be published as
`mirkanu/zoho-bi-directional-task-sync`, and the README's clone instructions
SHALL point at that URL.

#### Scenario: Clone instructions are correct
- **WHEN** a reader follows the README's clone step
- **THEN** the URL resolves to `zoho-bi-directional-task-sync`

#### Scenario: Old repository path still resolves
- **WHEN** the pre-rename URL `mirkanu/zoho-todoist-sync` is visited
- **THEN** GitHub serves the renamed repository through its redirect

### Requirement: Existing deployments are unaffected by the rename
Renaming the project SHALL NOT change environment variable names, Docker
service names, the production filesystem path, the Python package name, or the
email subject prefix used by the notification layer.

#### Scenario: Service starts with existing configuration
- **WHEN** the deployed service starts after the rename
- **THEN** it reads the same environment variables and mounts the same paths
  as before the rename

#### Scenario: Notification subject line
- **WHEN** a deletion notification email is sent
- **THEN** its subject prefix remains the existing `[zoho-todoist-sync]`

### Requirement: Legacy identifiers are discoverable
The project SHALL record, in its change documentation, the full set of
in-repo identifiers that retain the old `zoho-todoist-sync` name, so that a
future rename can enumerate them.

#### Scenario: Enumerating remaining occurrences
- **WHEN** a reader searches the repository for `zoho-todoist-sync`
- **THEN** every remaining occurrence is one of the recorded identifiers
  (email subject prefixes, `pyproject.toml` package name, production path,
  dev checkout path, script mount paths, `.env` example comments)
