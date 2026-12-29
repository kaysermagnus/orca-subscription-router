## ADDED Requirements

### Requirement: Terminal liveness binds the worker command
Terminal-liveness evidence used for terminal failure, capacity exhaustion and
failover decisions SHALL represent the worker command, not merely the Orca
terminal shell that hosts it. If a keep-open shell can outlive the worker, the
launcher SHALL arrange shell termination with the worker or the coordinator
SHALL treat liveness as unprovable rather than evidence that the worker is
alive.

#### Scenario: Artifactless worker exit is terminal evidence
- **WHEN** a Devin worker process exits without a result artifact while its hosting terminal remains open only for inspection
- **THEN** terminal reconciliation does not classify the worker as running merely because that shell remains open

#### Scenario: Shell death after worker death does not manufacture effects
- **WHEN** an artifactless worker has already exited and its hosting shell later closes
- **THEN** the terminal outcome remains the original worker terminal outcome and no additional worker effect is inferred

#### Scenario: Mutable Devin worker completion is terminal evidence
- **WHEN** a mutable Devin worker finishes its assigned turn without writing a result artifact
- **THEN** its noninteractive CLI exits instead of returning to an interactive prompt, so the coordinator does not wait forever behind a completed session
