# Proposal

## Why

A critical task whose initial planning attempt fails before producing a plan
revision can become unwedgeable: recovery correctly targets a correction, but
the critical edit gate requires approval of a plan revision that does not yet
exist. `subr approve` records revision zero in that state and cannot satisfy
the gate, so the operator has no supported path forward.

## What Changes

- Treat correction work before the first successful plan revision as part of
  producing the initial plan when durable attempt evidence shows that
  implementation has not begun.
- Preserve the approval gate for implementation, for corrections after a plan
  revision exists, and for inconsistent states where implementation evidence
  exists without a plan revision.
- Add regression coverage for the initially failing critical plan path and
  the fail-closed inconsistent-evidence path.

## Capabilities

### New Capabilities

- None.

### Modified Capabilities

- `task-continuity`: critical approval gating distinguishes correction of
  initial planning from implementation or post-plan correction.

## Impact

Affected code is expected in `subr/execute.py` and execution state-machine
tests. Out of scope: weakening changed-plan invalidation, capacity admission,
failover evidence, review independence, or any operator approval required
after a plan revision exists.
