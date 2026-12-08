# readme-content Specification

## Purpose

Defines what the GitHub README must contain so that a reader arriving at the
repository understands that the service syncs Zoho CRM Tasks with two task
managers, and understands the echo-suppression problem that makes
bidirectional sync hard.

## Requirements

### Requirement: README documents both providers
The README SHALL present the service as provider-agnostic and SHALL document
both Todoist and NirvanaHQ: the provider selection variable, the credentials
each needs, and the behaviour differences between them.

#### Scenario: Reader chooses a provider
- **WHEN** a reader reaches the setup section
- **THEN** the provider selector accepts `todoist` and `nirvana`, and each
  provider's required credentials are listed

#### Scenario: Reader learns the differences
- **WHEN** a reader compares the two providers
- **THEN** the README states that Todoist carries a priority mapping while
  NirvanaHQ ignores Zoho priority entirely, that both write a link back to
  Zoho at creation (a Todoist description, a NirvanaHQ note) which is never
  synced back, and that NirvanaHQ's only delete primitive is `state="trash"`

### Requirement: README names the echo-suppression problem
The README SHALL name the feedback-loop problem in bidirectional sync and
SHALL explain, by technical name, each de-duplication mechanism the service
implements.

#### Scenario: Reader understands the core difficulty
- **WHEN** a reader reads the introduction
- **THEN** it explains that a change in one system triggers a change in the
  other, which triggers a change back

#### Scenario: Reader sees the four mechanisms
- **WHEN** a reader looks for how the loop is prevented
- **THEN** the README names canonical-hash echo suppression, `sync_state`
  identity linking, the Redis same-cycle ordering guard, and two-cycle orphan
  confirmation

#### Scenario: Distinguishing echo suppression from the other mechanisms
- **WHEN** a reader asks what drops the echoed update
- **THEN** the README states that an incoming change whose canonical hash
  matches the hash last written is dropped before it fans out

### Requirement: README states the origin policy
The README SHALL state that only Zoho-created tasks propagate to the task
manager, and that tasks created in the task manager never auto-create a Zoho
counterpart.

#### Scenario: Reader understands directionality
- **WHEN** a reader reads the behaviour section
- **THEN** the one-way creation rule is stated explicitly, with a note that
  state changes on already-linked tasks still sync both ways

### Requirement: README setup instructions are executable
The README's setup steps SHALL cover the Zoho OAuth app, the chosen
provider's credentials, the Resend key, the environment file, the Docker
services and the Zoho webhook registration, in an order a reader can follow
from a clone.

#### Scenario: Reader completes setup
- **WHEN** a reader follows the numbered steps from a fresh clone
- **THEN** each step yields a working configuration with no reference to a
  variable or credential the README never introduced

#### Scenario: Environment variable table is complete
- **WHEN** a reader compares the environment variable table against the
  settings the service requires
- **THEN** every variable the service requires appears, including the
  provider selector and the provider-specific credentials for both providers

### Requirement: README keeps its existing caveats
The README SHALL retain the personal-project and 100%-AI-generated notices,
and SHALL retain the statement that the project is not tested for general
deployment and is not actively maintained.

#### Scenario: Reader sees the caveats
- **WHEN** a reader opens the README
- **THEN** both notices appear above the main content, unaltered in meaning
