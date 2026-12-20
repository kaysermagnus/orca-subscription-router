# Proposal

## Why

The safety gates added for phase orchestration correctly prevented a quota-exhausted
review from being accepted as complete, but they did not prevent the waste: a large
Claude Opus review through Antigravity consumed substantial shared third-party
capacity and then died with `RESOURCE_EXHAUSTED` before writing its result. The
launch path can bypass capacity-aware selection, terminal provider errors are not
normalized as capacity failures, failed attempts are not usage-accounted, and
repeated reviews can reread more context than necessary.

## What Changes

- Require capacity admission evidence for every coordinator-initiated worker launch
  that can consume metered subscription or hosted frontier capacity, including
  review, escalation and other auxiliary launches.
- Treat provider quota as shared-group, volatile evidence: refresh it close to
  launch, serialize and reserve concurrent admission against shared windows,
  exclude every model in an exhausted group, and let a high-confidence provider
  exhaustion error override stale positive probe evidence.
- Reconcile terminal worker outcomes independently of result artifacts so a dead
  worker never leaves a task waiting forever and never triggers a blind duplicate.
- Classify provider quota exhaustion separately from implementation failure, avoid
  correction-count inflation, account for consumed usage, and reselect or defer
  without weakening independence, read-only enforcement, or checkout safety.
- Conserve frontier review capacity by choosing the smallest review scope that
  still has exact-commit independent coverage, instead of defaulting every retry
  to a full architectural rereview.

## Capabilities

### New Capabilities

- `capacity-aware-failover`: Admission, shared-quota evidence, terminal-outcome
  reconciliation, exhaustion classification, safe failover, usage accounting and
  review-capacity conservation for orchestrated worker launches.

### Modified Capabilities

- None. This adds a new enforcement/evidence capability alongside the active
  phase-routing and task-continuity changes rather than rewriting their core
  requirements. It supplies additional evidence and narrower recovery semantics;
  existing independence, review, preview-immutability and checkpoint gates remain
  minimum requirements.

## Impact

Affected code is expected in `subr/inventory.py`, `subr/providers.py`,
`subr/policy.py`, `subr/plan.py`, `subr/execute.py`, `subr/launch.py`,
`subr/taskstore.py`, `subr/cli.py`, configuration, tests and user-facing docs.
The change must remain stdlib-only and must never introduce paid API fallback,
automatic overage, credit purchase suggestions, or a bypass around independent
review requirements. Perfect prediction of provider capacity is out of scope;
the contract is fresh evidence, fail-closed admission, safe recovery and bounded
reselection when reality differs from the probe.
