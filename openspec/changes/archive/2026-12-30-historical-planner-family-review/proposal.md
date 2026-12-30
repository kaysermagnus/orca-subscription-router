# Proposal

## Why

Independent review selection for an existing task can use the family of the
planner a fresh preview would choose under current quota inventory, rather
than the planner that actually produced the task's plan. When quota drift
changes that hypothetical planner, review can be blocked incorrectly or lose
the intended independence constraint.

## What Changes

- Bind independence-constrained review and escalation selection for an
  existing task to durable evidence for the planner attempt whose artifact
  feeds the pipeline.
- Prefer the latest successful plan attempt, fall back to the latest plan
  attempt with worker evidence when no success exists, ignore pre-launch
  admission/pin/launcher dispositions as planner evidence, treat ambiguous
  pin-unverified evidence conservatively as possible worker evidence, and fail
  closed when a required planner family cannot be determined.
- Add regression coverage for quota drift after an admitted Anthropic plan:
  review must remain eligible on an independent Google family instead of
  excluding the hypothetical current Google planning choice.

## Capabilities

### New Capabilities

- None.

### Modified Capabilities

- `phase-routing`: model independence is bound to the historical planner for
  existing tasks rather than a hypothetical replan.

## Impact

Affected code is expected in `subr/plan.py`, `subr/execute.py` and execution
state-machine tests. Out of scope: weakening family independence, changing
review conservation scope, capacity admission, or the artifact contract.
