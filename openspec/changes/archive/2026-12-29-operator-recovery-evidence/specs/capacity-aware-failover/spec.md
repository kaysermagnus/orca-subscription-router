## ADDED Requirements

### Requirement: Operator reactivation after zero-effect process death
A task blocked on terminal failure MAY re-enter the failed phase only through
an explicit operator command — never automatically. Reactivation SHALL require
positive zero-effect confirmation with a recorded evidence note, SHALL be
recorded with actor="user", and SHALL machine-verify artifact absence, a clean
mutation scan and an unchanged checkout fingerprint, refusing whenever
machine-contradicting evidence exists.

#### Scenario: Verified zero-effect reactivation re-enters the phase
- **WHEN** a worker died terminally with no artifact, an empty mutation scan and an unchanged checkout fingerprint, and the operator confirms zero effect with a rationale note
- **THEN** the task re-enters the failed phase's active state with a user-actor transition and the phase redispatches

#### Scenario: Missing confirmation or rationale refuses
- **WHEN** the operator omits the explicit zero-effect confirmation or the evidence note
- **THEN** no state transition occurs and the task remains blocked

#### Scenario: Machine-contradicted zero effect refuses
- **WHEN** mutation evidence, a late-arriving artifact or checkout drift exists for the terminal attempt
- **THEN** reactivation is refused as effect-ambiguous regardless of operator attestation

#### Scenario: Non-terminal blocks are not reactivatable
- **WHEN** a task is blocked on invalid evidence, pin failure or any non-terminal cause, or is not blocked at all
- **THEN** the reactivation command refuses without state change
