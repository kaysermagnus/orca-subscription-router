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

## Impact

This is a prompt/contract hardening change only. It does not weaken the
checkout-write boundary, permit shell commands, or grant broader filesystem
read access. It reduces avoidable artifactless metered retries and makes
review coverage honest when external evidence is genuinely unavailable.
