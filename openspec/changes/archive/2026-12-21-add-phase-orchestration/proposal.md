## Why

`subr route` chooses one model for a whole task. A difficult migration may need
frontier judgment for its plan and review, but not for writing every test.
Switching models also risks losing decisions or repeating work. Route each
phase separately and keep the evidence needed to resume outside the chat.

## What Changes

- Preview a risk-based workflow before launching any agent.
- Prefer verified free SWE workers for research, implementation and fixes.
  Reserve eligible frontier subscriptions for hard decisions and independent review.
- Keep task state in SQLite across Orca worktrees, with checkpoints that
  survive agent replacement and interruption.
- Build role-specific briefs from checkpoints, requirements and current code.
  Require passing checks and the appropriate independent review on the current
  revision before declaring success.
- Deliver in order: preview, durable state, task-scoped context, supervised
  execution and escalation. Long-term cross-task memory is the follow-on
  change `add-orchestrator-memory`.

## Capabilities

### New Capabilities

- `phase-routing`: Classify work, select a worker per phase and explain quota decisions.
- `task-continuity`: Preserve context, coordinate ownership and recover interrupted tasks.

### Modified Capabilities

None. The existing single-task `route` command remains available unchanged.

## Impact

Future changes touch the Python CLI, routing policy, model configuration,
provider discovery, local state, Orca integration, tests and installed skill.
No required daemon, paid API, automatic purchase, automatic merge or model
training. This proposal describes future behavior; it does not enable execution.
