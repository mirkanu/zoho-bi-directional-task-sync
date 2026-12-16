# task-state-mirroring Specification

## Purpose

Defines how the sync observes the provider-side state of a linked task pair
(active, completed, trashed or absent), records that state durably, and
mirrors each state into Zoho instead of treating every non-active provider
task as a deletion.

## Requirements

### Requirement: Provider task state is observed, not inferred from absence
The service SHALL determine the provider-side state of a linked task from the
provider's own reads, and SHALL NOT treat a task as deleted merely because it
is absent from the provider's active state. The observable states SHALL be
active, completed, trashed and absent.

A task the provider marks completed SHALL be observed as completed wherever
it sits; a trashed task that is not completed SHALL be observed as trashed.

#### Scenario: A completed task is still listed as active
- **WHEN** a linked provider task is completed and the provider still lists
  it in its default state
- **THEN** the service observes it as completed rather than as active

#### Scenario: A completed task is in the provider's trash state
- **WHEN** a linked provider task is completed and the provider lists it in
  its trash state
- **THEN** the service observes it as completed

#### Scenario: A trashed task is not completed
- **WHEN** a linked provider task is trashed without being completed
- **THEN** the service observes it as trashed

#### Scenario: A task is in no provider state
- **WHEN** a linked provider task is present in no state at all
- **THEN** the service observes it as absent

#### Scenario: The provider's trash state cannot be read
- **WHEN** the provider's trash state cannot be read
- **THEN** the service does not observe the task as absent
- **AND** it retains the last previously observed state for that task

#### Scenario: The provider's active state cannot be read
- **WHEN** the provider's active state cannot be read
- **THEN** the service does not observe any task as absent
- **AND** it retains the last previously observed state for every task

### Requirement: Observed provider state is recorded per linked pair
The service SHALL persist the last observed provider state for every linked
task pair, so that a state learned in one cycle survives a later cycle in
which the provider cannot be read, and so that a task that was completed and
later removed can be distinguished from a task that was never seen again.

#### Scenario: A state is observed for a linked pair
- **WHEN** the service observes the state of a linked provider task
- **THEN** it records that state against the linked pair
- **AND** the recorded state replaces the previous recorded state

#### Scenario: The provider cannot be read in a later cycle
- **WHEN** the provider's state cannot be read for a linked pair
- **THEN** the previously recorded state for that pair is retained

### Requirement: A completed provider task is mirrored as a completed Zoho task
The service SHALL mirror a provider task observed as completed by setting the
Zoho task's Status to the configured terminal status, and SHALL NOT delete the
Zoho task.

#### Scenario: A completed provider task is observed
- **WHEN** the service observes a linked provider task as completed
- **THEN** the Zoho task's Status is set to the configured terminal status
- **AND** the Zoho task is not deleted

#### Scenario: The Zoho task already carries the terminal status
- **WHEN** the service observes a linked provider task as completed and the
  Zoho task already carries the configured terminal status
- **THEN** the service makes no further write to that Zoho task
- **AND** the service records no new completion event for it

### Requirement: A trashed provider task is mirrored as a deleted Zoho task
The service SHALL mirror a provider task observed as trashed by deleting the
linked Zoho task, so that the Zoho record moves into Zoho's Recycle Bin and
remains recoverable.

#### Scenario: A trashed provider task is observed
- **WHEN** the service observes a linked provider task as trashed
- **THEN** the Zoho task is deleted
- **AND** the deletion is reported as a deletion whose reason is that the
  provider task was trashed

#### Scenario: The trashed provider task is also completed
- **WHEN** the service observes a linked provider task as both trashed and
  completed
- **THEN** the Zoho task's Status is set to the configured terminal status
- **AND** the Zoho task is not deleted

### Requirement: An absent provider task is mirrored as a deleted Zoho task
The service SHALL mirror a linked provider task observed as absent by deleting
the linked Zoho task, and SHALL report that deletion with the full detail of
the Zoho task. It SHALL NOT delete a Zoho task whose recorded provider state
was completed, and SHALL NOT delete a Zoho task that already carries the
configured terminal status.

#### Scenario: An absent provider task is observed
- **WHEN** the service observes a linked provider task as absent and the
  recorded state for that pair was not completed
- **THEN** the Zoho task is deleted
- **AND** the deletion is reported as a deletion whose reason is that the
  provider task vanished

#### Scenario: A completed provider task is later removed
- **WHEN** the service observes a linked provider task as absent and the
  recorded state for that pair was completed
- **THEN** the Zoho task's Status is set to the configured terminal status if
  it does not already carry it
- **AND** the Zoho task is not deleted
- **AND** the pair is unlinked

#### Scenario: The Zoho task already carries the terminal status
- **WHEN** the service would mirror an absent provider task and the Zoho task
  already carries the configured terminal status
- **THEN** the Zoho task is not deleted
- **AND** the pair is unlinked
- **AND** no deletion is reported

### Requirement: A deletion is reported once per cycle with full task detail
The service SHALL report deletions in a single notification per deletion
cycle, listing every deleted task with its subject, due date, priority,
status, Zoho id, provider task id and the reason for the deletion. It SHALL
NOT send one notification per deleted task, and SHALL NOT suppress,
deduplicate or delay a deletion report.

#### Scenario: Several tasks are deleted in one cycle
- **WHEN** several linked Zoho tasks are deleted in one cycle
- **THEN** exactly one notification is sent for that cycle
- **AND** that notification contains one entry per deleted task with the
  task's subject, due date, priority, status, Zoho id, provider task id and
  the reason for the deletion

#### Scenario: A deletion repeats across cycles
- **WHEN** the same deletion is reported again in a later cycle
- **THEN** the later report is still sent
- **AND** it is not suppressed as a duplicate

### Requirement: The orphan sweep acts on the recorded state, not on absence
The orphan sweep SHALL resolve a pair whose provider task is not found in the
provider's active state using the recorded provider state, and SHALL NOT
delete the Zoho task on the basis of that absence alone.

#### Scenario: The provider task was recorded as completed and is now absent
- **WHEN** the orphan sweep finds a linked provider task absent from the
  provider's active state and the recorded state for that pair is completed
- **THEN** the sweep does not treat the pair as a deletion candidate on that
  basis alone
- **AND** the pair is resolved by the absent-state rule

#### Scenario: The provider task was recorded as trashed and is now absent
- **WHEN** the orphan sweep finds a linked provider task absent from the
  provider's active state and the recorded state for that pair is trashed
- **THEN** the sweep does not treat the pair as a deletion candidate on that
  basis alone
- **AND** the pair is resolved by the absent-state rule

#### Scenario: The provider state could not be read
- **WHEN** the orphan sweep cannot read the provider's state for a linked pair
- **THEN** the sweep does not count that pair as a missing cycle
- **AND** the pair is retried on a later sweep
