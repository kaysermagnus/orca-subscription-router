## Why

`add-phase-orchestration` gives tasks durable state and task-scoped briefs, but
nothing survives across tasks: agents rediscover provider quirks, past
decisions and project conventions on every new task. Long-term memory must not
become a second source of truth, so it needs its own isolation, provenance and
retirement rules.

## What Changes

- Add a four-scope knowledge hierarchy (task, repository, workspace, global)
  with narrow-scope precedence and strict cross-workspace isolation.
- Consolidate completed tasks: archive execution records, expire transient
  artifacts and promote only approved, verified lessons with provenance.
- Extend the Context Builder with bounded historical recall from repository
  scope, using SQLite FTS5 locally and an optional, opt-in Hindsight adapter.
- Add configurable retention, withdrawal that propagates across scopes, and
  fail-closed secret detection before any retention.
- Depends on `add-phase-orchestration`: it uses real task outcomes as input
  and is implemented after supervised execution works.

## Capabilities

### New Capabilities

- `orchestrator-memory`: Scoped long-term knowledge, consolidation, retention
  policies and optional semantic recall with provenance-based verification.

### Modified Capabilities

- `task-continuity` (planned in `add-phase-orchestration`): the Context
  Builder gains an optional historical-recall section within its existing
  token budget. No change to authoritative state or checkpoint rules.

## Impact

Adds memory tables to the coordinator database, FTS5 indexing, retention
configuration, memory management commands and an optional Hindsight adapter.
The default path remains stdlib-only and works with no external service. No
memory content ever authorizes actions, proves completion or replaces
checkpoints. Nothing is shared across workspaces without explicit approval.
