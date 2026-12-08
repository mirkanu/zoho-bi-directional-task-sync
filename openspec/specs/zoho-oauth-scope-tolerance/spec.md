# zoho-oauth-scope-tolerance Specification

## Purpose

Lets the sync service start, keep syncing, and keep its delete paths armed
when Zoho's granted OAuth scope is narrower than the set of endpoints the
application calls.

## Requirements

### Requirement: Service starts when Zoho field metadata cannot be read
The service SHALL start successfully when Zoho's field-metadata endpoint
cannot be read, and SHALL resolve the external-task-id field from a
configured override or a documented default. A failed *read* of that
endpoint SHALL NOT stop the service; a failed *authentication* SHALL.

#### Scenario: Field metadata endpoint denies access
- **WHEN** the service starts and the Zoho field-metadata endpoint answers
  an authorization error
- **THEN** the service starts successfully instead of failing its startup
- **AND** the external-task-id field resolves to the configured override if
  one is set, otherwise to the documented default field name

#### Scenario: Field metadata cannot be read for any other reason
- **WHEN** the service starts and the Zoho field-metadata endpoint cannot
  be read — refused, missing, rate-limited, failing, or unreachable
- **THEN** the service starts successfully instead of failing its startup
- **AND** the external-task-id field resolves to the configured override if
  one is set, otherwise to the documented default field name

#### Scenario: The access token itself is invalid
- **WHEN** the service starts and Zoho rejects the access token itself
  rather than refusing the endpoint
- **THEN** the service does not start
- **AND** the authentication failure is not downgraded to a
  degraded-but-running service

#### Scenario: Override is configured and metadata is readable
- **WHEN** the service starts, an override is configured, and the Zoho
  field-metadata endpoint responds successfully
- **THEN** the external-task-id field resolves to the configured override

#### Scenario: Field metadata is readable
- **WHEN** the service starts, the Zoho field-metadata endpoint responds
  successfully, and no override is configured
- **THEN** the external-task-id field resolves to the value reported by
  Zoho, or to the documented default field name when Zoho reports no such
  field

#### Scenario: Field metadata cannot be read
- **WHEN** the service starts and the Zoho field-metadata endpoint cannot be
  read
- **THEN** the service records a warning naming the endpoint and the
  likely cause of an authorization error

### Requirement: Status picklist is optional
The service SHALL treat the Zoho `Status` picklist as optional, and SHALL
distinguish an unreadable picklist from a picklist that lacks a configured
terminal status.

#### Scenario: Picklist cannot be read
- **WHEN** the service starts and the Zoho `Status` picklist is unavailable
- **THEN** the service starts successfully
- **AND** it does not warn that a terminal status is missing from the
  picklist

#### Scenario: Picklist is readable and lacks a terminal status
- **WHEN** the service starts, the Zoho `Status` picklist is available, and a
  configured terminal status is absent from it
- **THEN** the service warns that the configured terminal status is missing
  from the picklist

### Requirement: Webhook renewal failure does not stop the sync
The service SHALL continue syncing when Zoho refuses to register the
notification channel, and SHALL record the refusal.

#### Scenario: Webhook registration is refused
- **WHEN** the service attempts to renew the Zoho notification channel and
  Zoho refuses the request
- **THEN** the periodic sweep continues and the service keeps syncing
- **AND** the refusal is recorded in the service's logs

#### Scenario: Webhook registration succeeds
- **WHEN** the service renews the Zoho notification channel successfully
- **THEN** the service records that the channel was renewed

### Requirement: Delete paths stay armed under a reduced scope
The service SHALL keep its orphan-sweep and trash-walk delete paths armed
when Zoho's granted scope is reduced, so that a scope reduction does not
change which records the sync is permitted to delete.

#### Scenario: Scope reduction leaves delete paths unchanged
- **WHEN** the service starts with a reduced Zoho scope and the configured
  kill-switches leave both delete paths enabled
- **THEN** the orphan sweep and the trash walk both remain enabled
