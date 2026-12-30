# Proposal

## Why

Workers may validly report findings as plain strings because the result-artifact
contract does not require a structured object shape. Correction evidence
currently drops those strings silently, so a worker can lose the exact
diagnostic guidance it needs even though the prior artifact carried it.

## What Changes

- Preserve plain-string findings as advisory failed-attempt evidence for
  downstream correction and implementation briefs.
- Keep blocking-finding semantics unchanged: plain strings do not become
  blocking findings merely because their text is preserved.
- Add regression coverage for string findings reaching the correction prompt.

## Capabilities

### New Capabilities

- None.

### Modified Capabilities

- `task-continuity`: failed-attempt evidence propagation covers the plain-string
  finding shape already admitted by the artifact contract.

## Impact

Affected code is expected in `subr/execute.py` and execution evidence tests.
Out of scope: changing blocking-finding detection, review coverage rules,
artifact identity validation, or correction-loop accounting.
