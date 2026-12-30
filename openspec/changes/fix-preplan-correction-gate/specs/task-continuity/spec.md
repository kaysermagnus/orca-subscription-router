# Spec Delta

## ADDED Requirements

### Requirement: Initial planning correction approval boundary
Before the first successful plan revision, correction of initial planning SHALL NOT be blocked solely because plan approval is absent when no implementation attempt exists. Implementation, and correction after a plan revision or implementation attempt, SHALL remain approval-gated.

#### Scenario: Failed initial critical plan can be corrected
- **WHEN** a critical initial planning attempt fails before any plan revision and no implementation attempt exists
- **THEN** the coordinator may dispatch the correction without waiting for approval of a nonexistent plan revision

#### Scenario: Implementation evidence fails closed
- **WHEN** a critical task has no plan revision but durable evidence shows an implementation attempt exists
- **THEN** correction remains approval-gated rather than inferring initial-planning status

#### Scenario: Post-plan correction remains gated
- **WHEN** a critical plan revision exists and its approval is absent or stale
- **THEN** implementation and correction edits wait for approval of the current plan revision
