# Proposal: readonly-external-input-boundary

## Why

Unattended read-only workers can infer sibling-repository or other outside
paths from historical task text, probe them, and have the headless integration
auto-deny the read. In Antigravity this can terminate the turn before the
worker writes its result artifact, burning metered capacity while leaving the
coordinator with artifactless terminal evidence.

## What changes

- Make read-only worker instructions explicit about the readable input
  boundary: the checkout plus coordinator-protected input references.
- Instruct workers not to probe sibling repositories or other outside paths
  unless those paths are explicitly supplied as coordinator inputs.
- Require workers to record unavailable outside evidence as a limitation or
  exclusion and still write a success/failed/blocked result artifact; a
  permission denial is never a reason to finish artifactless.
- Treat Antigravity permission-check denials as non-effect evidence only when
  the stream proves the integration denied the tool before execution, while
  keeping generic errors, unknown tools and malformed evidence fail-closed.
- Allow explicit operator zero-effect reactivation of terminal artifactless
  workers blocked on missing completion evidence under the same machine and
  operator proof required for terminal process death.

## Capabilities

### New Capabilities

- None.

### Modified Capabilities

- `task-continuity`: read-only worker instructions define the external input
  boundary and artifact-after-denial obligation.
- `capacity-aware-failover`: Antigravity terminal mutation scanning and
  missing-completion reactivation distinguish proven pre-execution permission
  denials from effect-ambiguous evidence.

## Impact

This change hardens prompts/contracts and terminal-evidence recovery. It does
not weaken the checkout-write boundary, permit shell commands, or grant broader
filesystem read access. Unknown tools, malformed stream evidence, completed or
generic-error tool steps remain mutating or ambiguous. It reduces avoidable
artifactless metered retries and makes review coverage honest when external
evidence is genuinely unavailable.
