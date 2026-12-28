# Proposal

## Why

The issue #418 orchestration run exposed operational defects in the router
itself. The most serious defect launched a correction worker whose brief had
silently omitted the failed-review findings because accumulated mandatory
context consumed the brief budget and `failed-attempts` was treated as
optional. The same run also required fragile manual orchestration because
review reconciliation happened in a read-only patched worktree while the next
mutable correction had to dispatch in the implementation checkout. Validation
commands written to the machine-local overlay were silently ineffective,
terminal liveness could remain stuck behind Orca's keep-open shell after the
worker died, and a stale `return_phase` blocked the intended zero-effect
operator reactivation path.

## What Changes

- Make failed-attempt evidence mandatory for implementation, correction and
  diagnosis briefs when present, and propagate structured finding details in a
  compact machine-generated form. If required evidence cannot fit, the launch
  must block with a size explanation rather than start a worker missing the
  very defect it exists to fix.
- Keep brief overflow pre-launch but make it a recoverable deferral rather
  than a permanent blocked wedge, so operators can adjust capacity or required
  context and resume without database surgery.
- Clarify review-worker instructions so historical phase-scoped constraints do
  not masquerade as a ban on reading files during review, while preserving the
  checkout-write prohibition.
- Add an explicit `orchestration.validation_commands` configuration shape and
  validate it strictly instead of allowing machine-local overlays to be
  silently ignored or malformed values to become accidental command strings.
- Add a reconcile-only mode to `subr resume` so artifact reconciliation can
  happen in the exact checkout bound at dispatch without automatically
  launching the next phase there; a later resume in the implementation
  checkout performs validation or dispatch.
- Bind review diffs to the task's initial recorded checkout head rather than
  the current HEAD, so implementation workers that commit their changes still
  receive an exact non-empty review target in a clean checkout.
- Make worker terminal liveness track the worker rather than an Orca
  keep-open shell, including print-and-exit mode for noninteractive mutable
  Devin workers, or fail closed when liveness cannot be proven.
- Add an audited correction-cap continuation that reconciles the exact capped
  failure artifact instead of blindly repeating the capped phase.
- Clear stale return-phase state when a correction or terminal-failure
  transition supersedes it, preserving the explicit zero-effect operator
  reactivation path.

## Capabilities

### New Capabilities

- None.

### Modified Capabilities

- `task-continuity`: correction briefs, reconciliation control flow, terminal
  recovery and operator reactivation become fail-closed rather than dependent
  on manual workaround knowledge.
- `capacity-aware-failover`: terminal-liveness evidence becomes a trustworthy
  precondition for failover and zero-effect recovery decisions.

## Impact

Affected code is expected in `subr/contexts.py`, `subr/execute.py`,
`subr/cli.py`, `subr/launch.py`, `subr/policy.py`, configuration and tests.
The change remains stdlib-only. Out of scope: weakening independent-review coverage or review
conservation floors, automatic cross-checkout deduction, or retrying workers
whose effect evidence is ambiguous.
