# Spec Delta

## ADDED Requirements

### Requirement: Initial research and planning repair routing
Before the first successful plan revision, failure of initial research or planning SHALL re-enter the phase whose completion evidence is missing rather than routing through post-implementation correction. Failure of pre-plan diagnosis or legacy pre-plan correction SHALL also re-enter that missing research or planning phase. Failed status, failed validation checks, and blocking findings all count as failure evidence.

#### Scenario: Failed initial critical plan can be repaired
- **WHEN** a critical initial planning attempt fails before any plan revision and no implementation attempt exists
- **THEN** the coordinator may dispatch another planning attempt carrying the failure evidence without waiting for approval of a nonexistent plan revision

#### Scenario: Blocking planning findings re-enter planning
- **WHEN** a failed initial planning artifact carries blocking findings before any plan revision
- **THEN** the coordinator re-enters planning with that failure evidence rather than dispatching post-implementation correction

#### Scenario: Failed pre-plan diagnosis re-enters missing pre-implementation work
- **WHEN** diagnosis fails before any plan revision
- **THEN** the coordinator re-enters the first unproven research or planning phase rather than dispatching a mutable correction worker or waiting for approval of a nonexistent plan

#### Scenario: Failed legacy pre-plan correction re-enters missing pre-implementation work
- **WHEN** a legacy correction fails before any plan revision
- **THEN** the coordinator re-enters the first unproven research or planning phase rather than treating the failed correction as post-implementation repair evidence

#### Scenario: Pre-implementation correction cannot skip planning
- **WHEN** a legacy correction completes while no plan revision exists for a task whose level requires planning
- **THEN** the task re-enters the first unproven research or planning phase rather than advancing directly to validation or review

#### Scenario: Operator recovery continues re-entered work
- **WHEN** operator recovery reconciliation re-enters an active research or planning phase
- **THEN** the operator recovery command attempts to dispatch that phase rather than silently leaving it idle

### Requirement: Initial planning correction approval boundary
Pre-implementation repair SHALL NOT be blocked solely because plan approval is absent when no implementation, validation, review, or completed prior correction cycle exists. Implementation, and correction after a plan revision or implementation attempt, SHALL remain approval-gated.

#### Scenario: Repaired plan still gates implementation
- **WHEN** the replacement planning attempt succeeds and produces the first plan revision
- **THEN** implementation waits for approval of that plan revision before any implementation worker dispatches

#### Scenario: Post-planning evidence fails closed
- **WHEN** a critical task has no plan revision but durable evidence shows an implementation, validation, review, or completed prior correction cycle exists
- **THEN** correction remains approval-gated rather than inferring initial-planning status

#### Scenario: Post-plan correction remains gated
- **WHEN** a critical plan revision exists and its approval is absent or stale
- **THEN** implementation and correction edits wait for approval of the current plan revision
