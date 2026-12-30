# Spec Delta

## ADDED Requirements

### Requirement: Initial planning correction approval boundary
Before the first successful plan revision, repair of failed initial research or planning SHALL re-enter the phase whose completion evidence is missing rather than routing through the post-implementation correction path. That pre-implementation repair SHALL NOT be blocked solely because plan approval is absent when no implementation, validation, review, or prior correction attempt exists. Implementation, and correction after a plan revision or implementation attempt, SHALL remain approval-gated.

#### Scenario: Failed initial critical plan can be repaired
- **WHEN** a critical initial planning attempt fails before any plan revision and no implementation attempt exists
- **THEN** the coordinator may dispatch another planning attempt carrying the failure evidence without waiting for approval of a nonexistent plan revision

#### Scenario: Repaired plan still gates implementation
- **WHEN** the replacement planning attempt succeeds and produces the first plan revision
- **THEN** implementation waits for approval of that plan revision before any implementation worker dispatches

#### Scenario: Pre-implementation correction cannot skip planning
- **WHEN** a legacy correction completes while no plan revision exists for a task whose level requires planning
- **THEN** the task re-enters the first unproven research or planning phase rather than advancing directly to validation or review

#### Scenario: Post-planning evidence fails closed
- **WHEN** a critical task has no plan revision but durable evidence shows an implementation, validation, review, or prior correction attempt exists
- **THEN** correction remains approval-gated rather than inferring initial-planning status

#### Scenario: Post-plan correction remains gated
- **WHEN** a critical plan revision exists and its approval is absent or stale
- **THEN** implementation and correction edits wait for approval of the current plan revision
