## ADDED Requirements

### Requirement: Permission-denied tool invocations are non-effect evidence
Antigravity stream mutation scanning SHALL distinguish a tool invocation that
the permission engine denied before execution from an invocation whose effect
is unknown or completed. A step whose terminal evidence is the integration's
pre-execution permission denial, with no completed execution for that step,
SHALL NOT count as a mutating action. Generic errors, active steps, completed
steps, malformed evidence and unknown future tools SHALL remain mutating or
ambiguous evidence.

#### Scenario: Denied command does not block zero-effect proof
- **WHEN** a read-only Antigravity worker invokes a shell command and the stream records the integration's permission-check denial before execution
- **THEN** the mutation scan does not count that denied invocation as a mutating action

#### Scenario: Generic tool error remains effect-ambiguous
- **WHEN** a non-readonly tool step ends with an error other than pre-execution permission denial
- **THEN** the mutation scan continues to count it as mutating or effect-ambiguous evidence

### Requirement: Zero-effect missing-completion reactivation
A task blocked on missing completion evidence after a terminal worker result
MAY re-enter the failed phase only through the same explicit operator
zero-effect reactivation contract as terminal process death. Reactivation
SHALL require positive operator confirmation and rationale, artifact absence,
a clean mutation scan and an unchanged checkout fingerprint.

#### Scenario: Successful artifactless worker is reactivatable after proof
- **WHEN** terminal evidence proves a worker completed without an artifact, machine evidence shows no mutation or checkout drift, and the operator confirms zero externally visible effect with a rationale note
- **THEN** the task re-enters the failed phase's active state and the phase redispatches

#### Scenario: Missing-completion reactivation remains evidence-bound
- **WHEN** mutation evidence, a late-arriving artifact or checkout drift exists for the artifactless terminal attempt
- **THEN** reactivation is refused as effect-ambiguous regardless of operator attestation
