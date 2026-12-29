## ADDED Requirements

### Requirement: Devin runtime version preflight
Before any Devin worker launch, the coordinator SHALL verify that the Devin
CLI and the running Devin daemon report consistent versions. A mismatch, a
stopped or unreachable daemon, or unparsable version evidence SHALL block the
launch pre-dispatch with operator-actionable detail. A preflight failure SHALL
NOT count as a worker attempt, SHALL NOT charge capacity reservations, and
SHALL NOT create any worker process or terminal.

#### Scenario: Version mismatch blocks pre-launch
- **WHEN** the Devin CLI reports version 3000.18.13 but the running daemon reports 3000.18.2
- **THEN** no worker is launched, the failure detail names the mismatch and the operator remedy, and no capacity reservation is charged

#### Scenario: Daemon inspection failure fails closed
- **WHEN** daemon status evidence cannot be obtained or parsed at launch time
- **THEN** the launch is refused pre-dispatch rather than risking a blocking update modal inside the worker session

#### Scenario: Matching versions proceed
- **WHEN** the CLI and daemon versions match
- **THEN** launch proceeds and the preflight evidence is recorded in the launch verification chain

### Requirement: Operator acceptance of verdict-contradictory artifacts
The human checkpoint MAY reinterpret a purely verdict-contradictory invalid
artifact as a failure outcome. Acceptance SHALL require a recorded rationale,
SHALL be recorded with actor="user", and SHALL bind the sha256 of the exact
bytes inspected. Validation SHALL NOT be weakened, identity or shape problems
SHALL never be acceptable, the original file SHALL remain unmodified, and
bookkeeping SHALL follow the ordinary failure reconcile path.

#### Scenario: Accepted content reaches correction briefs
- **WHEN** an invalid review artifact carrying blocking findings is operator-accepted with rationale and a correction worker is dispatched
- **THEN** the correction brief contains the finding content through the normal evidence chain with no manual messaging

#### Scenario: Unaccepted invalid content never flows
- **WHEN** an invalid artifact carries no operator acceptance
- **THEN** downstream briefs exclude its content exactly as before

#### Scenario: Stale acceptance never flows modified bytes
- **WHEN** the artifact file differs from the sha256 recorded at acceptance time
- **THEN** the accepted content no longer feeds downstream evidence

#### Scenario: Identity problems are not acceptable
- **WHEN** an invalid artifact has task, attempt, phase or role binding problems rather than a pure verdict contradiction
- **THEN** operator acceptance is refused because there is no trustworthy content to reinterpret
