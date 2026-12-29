# Proposal

## Why

Production incidents on 2026-12-25 (task-db6b40a7) exposed three operator-recovery
gaps (issues #40, #41, #42):

- A blocking "Daemon update available" TUI modal freezes freshly launched Devin
  workers pre-prompt when the daemon and CLI versions diverge; the launch
  pipeline had no version-consistency preflight.
- A terminal-close transition carries no `return_phase`, so a worker whose
  process died with provably zero effect blocks the task forever with no CLI
  path to re-enter the phase; operators hand-crafted state transitions twice.
- An operator-accepted invalid review artifact (a self-contradictory but
  substantively sound request-changes verdict) never reached downstream
  correction briefs, because evidence collection excludes invalid-artifact
  attempts unconditionally.

## What Changes

- Add a fail-closed Devin runtime preflight to launch-time pin verification:
  the daemon and CLI versions must match before any Devin worker dispatches,
  and a mismatch or inspection failure blocks pre-launch with
  operator-actionable detail, never counting as a worker attempt and never
  charging capacity reservations.
- Add `subr reactivate`: an explicit, never-automatic operator reactivation
  for tasks blocked on terminal process death. It requires positive
  zero-effect confirmation plus a recorded evidence note, machine-verifies
  artifact absence, mutation-scan cleanliness and an unchanged checkout
  fingerprint, and records the transition with actor="user".
- Add `subr accept-artifact`: an operator reinterpretation of a
  verdict-contradictory invalid artifact as a failure outcome, recorded with
  rationale and actor="user", sha256-bound to the exact inspected bytes.
  Accepted content feeds downstream evidence exactly as validated failure
  content would; the original artifact file is never modified and validation
  is never weakened. Faithful bookkeeping (failure signatures,
  corrections_total, caps) runs through the ordinary reconcile path.
- Strengthen worker instructions on status semantics: a review requesting
  changes is never a success outcome.

## Capabilities

### New Capabilities

- None.

### Modified Capabilities

- `task-continuity`: launch pin verification gains the runtime preflight;
  completion evidence gains the operator-acceptance reinterpretation path.
- `capacity-aware-failover`: zero-effect recovery gains the explicit operator
  reactivation path mirroring the failover evidence standard.
