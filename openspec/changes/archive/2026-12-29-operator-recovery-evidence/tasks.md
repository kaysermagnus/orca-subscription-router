## 1. Devin runtime preflight (#40)

- [x] 1.1 Parse `devin --version` and `devin daemon status` version evidence strictly; inspection failure or unparsable output fails closed.
- [x] 1.2 Block dispatch pre-launch on version mismatch with operator-actionable detail; zero reservation charge, no worker attempt counted. Regression tests for mismatch, match, daemon-not-running and inspection failure.

## 2. Operator reactivation (#41)

- [x] 2.1 Implement `reactivate_terminal_failure` with machine-verified zero-effect evidence: artifact absence, empty mutation scan, unchanged checkout fingerprint; explicit `--confirm-zero-effect` and a recorded rationale note are mandatory.
- [x] 2.2 Wire `subr reactivate` through the CLI with actor="user" transition recording and immediate redispatch. Tests cover positive re-entry, missing confirmation, mutating-action evidence, late artifact, checkout drift and wrong-state refusal.

## 3. Operator artifact acceptance (#42)

- [x] 3.1 Implement `accept_invalid_artifact`: verdict-contradiction-only admissibility, sha256 binding of inspected bytes, actor="user" event before reconcile in one write unit, faithful correction-cycle bookkeeping.
- [x] 3.2 Feed accepted content through `collect_evidence` exactly as validated failure content; stale (post-acceptance modified) bytes never flow. Original artifact files remain byte-for-byte untouched.
- [x] 3.3 Wire `subr accept-artifact` through the CLI; strengthen worker instruction status semantics. End-to-end and negative tests.
