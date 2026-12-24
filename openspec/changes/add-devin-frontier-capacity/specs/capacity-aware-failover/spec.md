## ADDED Requirements

### Requirement: Devin self-serve quota probe
Metered Devin frontier admission SHALL use a fresh read-only account-status
probe that validates quota billing evidence, daily/weekly remaining fractions,
reset timestamps and exact model bindings. Credentials SHALL be read locally,
sent only to the validated HTTPS service endpoint, never logged or persisted
by the router. Missing, malformed, unauthenticated, non-quota or timed-out
evidence SHALL fail closed. Overage balance SHALL be diagnostic only.

#### Scenario: Pro quota evidence
- **WHEN** the probe returns a quota-billing Pro response with valid daily and weekly remaining percentages and reset timestamps
- **THEN** the normalized evidence contains one account-wide shared group with daily and weekly windows and unrounded remaining fractions

#### Scenario: Hidden daily window
- **WHEN** a plan explicitly hides the daily quota window but returns valid weekly evidence
- **THEN** weekly evidence may be used alone; omitted or malformed weekly evidence fails closed

#### Scenario: Probe schema changes
- **WHEN** the account-status response lacks required percent or reset evidence or has an unexpected billing strategy
- **THEN** metered Devin frontier candidates are unverifiable and no launch assumes capacity

### Requirement: Metered Devin frontier admission
A coordinator or low-level launch of a non-free Devin frontier model SHALL
require valid final capacity admission bound to the exact attempt, model,
prompt fingerprint, integration, account-wide group and fresh windows.
Verified-free Devin SWE variants SHALL NOT require admission. Unknown
token-to-quota conversion SHALL follow the existing bounded/group-exclusive
reservation contract rather than becoming zero cost.

#### Scenario: Direct metered launch without admission
- **WHEN** a caller invokes the low-level Devin launcher for a live catalog frontier model without final admission
- **THEN** no worker process or terminal is created and the launcher reports missing capacity admission

#### Scenario: Free SWE launch remains exempt
- **WHEN** a caller launches an exact verified-free standard SWE variant
- **THEN** the existing no-admission Devin launch path remains valid

#### Scenario: Shared account group contention
- **WHEN** one Devin frontier attempt holds an active unknown-conversion reservation and another admission seeks the same account quota group
- **THEN** the second admission reselects or defers until the first reservation reconciles or a bounded measured conversion exists

### Requirement: Devin session usage counters
Terminal reconciliation SHALL extract Devin token usage from distinct logical
messages in the local session journal when available. Duplicate journal rows
for one `message_id` SHALL count once; conflicting duplicate metrics SHALL
degrade usage evidence rather than inventing totals. Missing or malformed
metrics SHALL remain absent rather than zero cost. Raw counters SHALL pass
through the existing exactly-once usage-observation accounting path.

#### Scenario: Duplicated assistant metrics
- **WHEN** the journal stores the same assistant `message_id` twice with identical token metrics
- **THEN** the extracted session counters include that message once

#### Scenario: Missing usage schema
- **WHEN** the journal schema or rows do not expose token metrics for a closed Devin session
- **THEN** usage evidence is absent and the reservation estimate stands instead of recording zero consumption

### Requirement: Devin quota exhaustion classification
When an unattended Devin launch captures stdout or stderr outside the
checkout, terminal reconciliation SHALL scan a bounded tail for explicit
usage-limit or quota exhaustion evidence and classify matches as
capacity-exhausted with any available reset evidence. Bare HTTP 429,
rate-limit text without quota evidence, or an ordinary process exit SHALL NOT
be relabelled as quota exhaustion.

#### Scenario: Explicit quota exhaustion in stderr
- **WHEN** the Devin worker exits without an artifact and the captured stderr tail says the usage limit or quota was exhausted
- **THEN** the attempt is classified as capacity-exhausted and the account-wide quota group is quarantined under the existing rules

#### Scenario: Bare rate limit
- **WHEN** the captured log contains only HTTP 429 or generic rate-limit text
- **THEN** the outcome remains a generic failure and no exhaustion quarantine is recorded
