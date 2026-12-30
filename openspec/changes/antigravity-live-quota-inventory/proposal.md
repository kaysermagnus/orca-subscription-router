# Proposal

## Why

Orchestrated Antigravity inventory currently dilutes exact shared provider
quota with the rolling manual token ledger. That ledger is not a provider
quota unit, does not participate in serialized capacity admission, and can
span a provider fixed-window reset; after a reset it can falsely block Gemini
for days even when fresh `agy usage` evidence shows full headroom.

## What Changes

- Use the exact live Antigravity shared-quota group windows as the only
  frontier-fraction and exhaustion evidence for admission-governed Antigravity
  inventory entries that have a valid live model-to-group binding.
- Keep the manual burn ledger unchanged for status, accounting, and the direct
  advisory `subr route` path, but stop letting it block or dilute orchestrated
  inventory eligibility for live-bound hosted models.
- Keep missing, malformed, unavailable, or unmapped live quota evidence
  fail-closed; never infer hosted capacity from manual token burns.
- Update tests and operator-facing configuration text so the boundary between
  advisory manual budgets and orchestrated live-quota admission is explicit.

## Capabilities

### New Capabilities

- None.

### Modified Capabilities

- `phase-routing`: Orchestrated inventory eligibility for admission-governed
  Antigravity hosted models is derived from exact live shared-quota evidence
  rather than the manual rolling burn ledger.

## Impact

Affected code is expected in `subr/inventory.py`, inventory/planning tests,
configuration comments, and user-facing routing documentation. Out of scope:
editing or deleting burn-ledger records, changing direct advisory `subr route`
manual budget enforcement, bypassing fresh serialized capacity admission, or
weakening exhaustion/quarantine behavior.
