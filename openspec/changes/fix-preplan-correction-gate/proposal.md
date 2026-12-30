# Proposal

## Why

A critical task whose initial planning attempt fails before producing a plan
revision can become unwedgeable: recovery historically targeted the
post-implementation correction role, but the critical edit gate requires
approval of a plan revision that does not yet exist. `subr approve` records
revision zero in that state and cannot satisfy the gate. Simply ungating that
correction would be worse: mutable edits could bypass accepted planning and
approval entirely.

## What Changes

- Route failed initial research or planning back into the phase whose
  completion evidence is missing, carrying the failure evidence into the
  replacement brief; failed status, failed validation checks and blocking
  findings all count as failure evidence. Failed pre-plan diagnosis or legacy
  pre-plan correction follows the same research/planning re-entry path rather
  than creating a mutable correction cycle.
- Keep a narrow legacy exception only for an already-created pre-plan
  correction with durable evidence of a failed/invalidated plan attempt and no
  implementation, validation, review, or prior correction cycle.
- Route any pre-plan correction completion back to research/planning rather
  than validation, so the first successful plan still produces a revision and
  implementation still waits for explicit approval.
- Fail closed to the ordinary approval gate when the evidence is missing or
  inconsistent, and preserve changed-plan invalidation.
- Ensure operator recovery commands redispatch a research/planning phase
  re-entered through acceptance or correction-cap continuation.

## Capabilities

### New Capabilities

- None.

### Modified Capabilities

- `task-continuity`: critical approval gating and pre-implementation recovery
  preserve the accepted-plan/approval boundary instead of routing initial
  planning repair through post-implementation correction.

## Impact

Affected code is expected in `subr/execute.py`, `subr/contexts.py`,
`subr/cli.py` and execution state-machine tests. Out of scope: weakening
changed-plan invalidation, capacity admission, failover evidence, review
independence, or any operator approval required after a plan revision exists.
