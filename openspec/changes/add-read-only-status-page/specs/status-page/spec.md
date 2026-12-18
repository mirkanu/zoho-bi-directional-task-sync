# Spec Delta

## Purpose

Gives the operator a browser-reachable, read-only view of whether the Zoho/Nirvana sync is actually working: a single health verdict, how recently each background activity ran, the service's counters, and a feed of recent changes.

## ADDED Requirements

### Requirement: Read-only status page
The system SHALL serve a status page on the existing web container that renders the service's health, its recent activity and its counters. The page SHALL expose no control, form or endpoint that changes configuration, task state, link state or sweep state.

#### Scenario: Operator loads the page
- **WHEN** the operator requests the status page in a browser
- **THEN** the system renders the health verdict, the activity timestamps, the counters and the recent-changes feed
- **AND** the page contains no control that can alter the service

#### Scenario: Repeated loads leave state untouched
- **WHEN** the status page is loaded repeatedly
- **THEN** no task, sync link, sweep state or configuration value is created, altered or deleted

### Requirement: Single health verdict
The system SHALL show one overall verdict — LIVE, DEGRADED or DOWN — derived from live checks of the database, the queue backend, the recency of the worker's background activity, a read-only Zoho API call, the queue depth and recent failures. The page SHALL state which check produced a non-LIVE verdict.

#### Scenario: Every check passes
- **WHEN** the database and queue backend answer, the worker has run its sweeps recently, the Zoho API answers a read-only request, the queue is not backing up and no sync failed recently
- **THEN** the page shows the LIVE verdict and a green indicator

#### Scenario: A check fails
- **WHEN** the Zoho API does not answer, the worker has not run its sweeps within the freshness window, the queue is backing up, or a sync failed recently
- **THEN** the page shows DEGRADED or DOWN and names the failing check

#### Scenario: A dependency cannot be reached at all
- **WHEN** the database or the queue backend cannot be reached
- **THEN** the page still renders and reports the failure as DOWN, naming the unreachable dependency

#### Scenario: A failure caused by a test run
- **WHEN** a sync failure inside the recorded window of a test run is reported
- **THEN** the verdict is not degraded by it, the count still includes it, and the change feed marks the entry as caused by a test run
- **AND** a failure outside any test window still degrades the verdict

### Requirement: Times in the reader's timezone
The page SHALL render every instant in the timezone and locale of the browser reading it. The server SHALL supply the instant itself, and the browser SHALL decide how to display it. The page SHALL name the timezone it is showing.

#### Scenario: A reader in another timezone
- **WHEN** the page is opened by a reader whose timezone differs from the server's
- **THEN** every timestamp on the page — the check time, the last sync, the sweep times and the change feed — is shown in that reader's timezone
- **AND** the timezone is named on the page

#### Scenario: The page is refreshed
- **WHEN** the auto-refresh replaces the page content
- **THEN** the new timestamps are rendered in the reader's timezone as well

### Requirement: Live Zoho probe
The system SHALL verify that the Zoho API answers by issuing a single read-only request for at most one task record, using the access token the service is currently using, and SHALL treat a failure of that request as a failed health check rather than as an absence of tasks.

#### Scenario: Zoho answers
- **WHEN** the probe is issued and Zoho responds successfully
- **THEN** the probe counts as a passing check and the page reports Zoho as reachable

#### Scenario: Zoho does not answer
- **WHEN** the probe is issued and Zoho responds with an error or does not respond within the timeout
- **THEN** the probe counts as a failed check and the page reports Zoho as unreachable

#### Scenario: The probe never deletes or modifies
- **WHEN** the probe runs
- **THEN** it issues only a read request and changes no Zoho record

#### Scenario: The probe uses the token the sync uses
- **WHEN** the web and the worker hold different access tokens
- **THEN** the probe asks with the token the service is currently using, so a stale copy in one container is not reported as a broken service

### Requirement: Activity and counter readouts
The page SHALL report the time of the most recent sync and the source that produced it, the time of the most recent poll sweep and the most recent orphan sweep, the number of linked task pairs, the number of syncs, errors and suppressed echoes in the last 24 hours, and the current queue depth. A background activity that has not run within its expected window SHALL be reported as stale.

#### Scenario: Recent activity exists
- **WHEN** the sweep and sync records exist
- **THEN** the page shows their timestamps, the sync source, the linked-pair count, the 24-hour counters and the queue depth

#### Scenario: An activity has not run recently
- **WHEN** the most recent orphan sweep is older than its expected window
- **THEN** the page marks that activity as stale rather than presenting it as current

#### Scenario: Failures caused by a test run
- **WHEN** the 24-hour window contains failures that a recorded test run caused
- **THEN** the error counter counts the failures of the service only, and the page states how many came from test runs

### Requirement: Kill-switch visibility
The page SHALL report the current state of the operational kill-switches that govern deletion and notification, so that the page cannot be read as saying "everything is fine" while the destructive paths are disarmed or the notifications are muted.

#### Scenario: Kill-switches armed
- **WHEN** the deletion kill-switches are disarmed (deletion paths active) and notifications are enabled
- **THEN** the page shows that state explicitly

#### Scenario: A kill-switch changed
- **WHEN** a kill-switch differs from that state
- **THEN** the page shows the actual current state of each switch

### Requirement: Recent-changes feed
The page SHALL show the most recent recorded changes, each with its action, the source that produced it, the Zoho task identifier, the reason where one was recorded, and the time it happened. The feed SHALL NOT display task subjects or any other task content, because those are not stored by the service and fetching them would require extra API calls.

#### Scenario: Changes exist
- **WHEN** change records exist
- **THEN** the page lists the most recent ones in reverse chronological order with action, source, identifier, reason and time

#### Scenario: No changes exist
- **WHEN** no change records exist
- **THEN** the page shows an empty-feed message rather than an error

### Requirement: Access control at the edge
The status page SHALL be reachable only through a Cloudflare Access application that allows exactly one email address, with a session duration of 730 hours. The page SHALL be served from a hostname that carries no other function of the service, so that the hostname carrying the Zoho webhook callback stays publicly reachable.

#### Scenario: Allowed email
- **WHEN** the allowed email address authenticates at the edge
- **THEN** the status page is served

#### Scenario: Any other email
- **WHEN** an email address other than the allowed one requests the status page
- **THEN** the edge denies the request and the page content is never returned

#### Scenario: The webhook host is untouched
- **WHEN** Zoho posts to the service's webhook callback hostname
- **THEN** the request is not intercepted by the status page's access policy and the callback is processed as before

#### Scenario: The status page carries no shared path
- **WHEN** the status hostname and the webhook hostname are compared
- **THEN** they are different hostnames, and neither one's access policy covers the other

#### Scenario: The page is refused on the webhook hostname
- **WHEN** the status route is requested on the service's other, public hostname — the one that carries the webhook callback
- **THEN** the request is answered with a not-found response and no page content, kill-switch state, counters or identifiers are returned
