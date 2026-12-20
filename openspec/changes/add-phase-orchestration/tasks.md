## 1. Model metadata and read-only planning

- [x] 1.1 Extend config schema with `family`, `tier` and `max_context_tokens` per model, including hosted foreign families (Claude on Antigravity). Validate config and define ineligibility for missing fields.
- [x] 1.2 Define configurable risk floors, role preferences, quota bands and correction limits. Reject overlapping bands and invalid limits.
- [x] 1.3 Implement classification, impact rubric and `subr plan --task ... [--json]` without mutating state. Test all five levels, invalid classifier output, unclear-scope defaulting and risk overrides.
- [x] 1.4 Implement in-memory usage snapshots for session logs so preview accounts for unimported burns without writing the ledger. Test byte-identical ledger after preview.
- [x] 1.5 Implement conservation ordering: fixed-expiring first, rolling by aging-out, unknown last, idle rolling distinct from unknown. Test boundary cases and exact unrounded 0/5/20/50/80 percent bands.
- [x] 1.6 Test pricing drift, shared quotas, missing capacity, zero-limit windows, manual-evidence labelling, family independence across hosts, exit codes and preview immutability.
- [x] 1.7 Show sample previews for a typo, module feature and critical migration before enabling execution.

## 2. SQLite task records

- [x] 2.1 Implement the `orchestrator/` state subdirectory layout, versioned SQLite schema, repository identity, transactional transitions and `tasks status`. Test interrupted writes, concurrent resumes, stale owners, ledger coexistence and shared state across a clone and its Orca worktree.
- [x] 2.2 Record model, family, attempt, usage units, evidence and return phase. Verify resume neither repeats completed phases nor resets correction limits. Test missing usage recorded as unknown.
- [x] 2.3 Implement `approve`, `abandon` and `answer` commands with revision-bound recording. Test approval invalidation on plan change and terminal abandonment.

## 3. Context Builder and checkpoints

- [x] 3.1 Build role-specific briefs from checkpoints and prior-phase artifacts within the token budget, with reviewer independence. Test evidence flow and overflow reselection. (OpenSpec/CodeGraph content injection deferred.)
- [x] 3.2 Implement checkpoint fingerprints excluding gitignored and ephemeral paths. Test validation artifacts not invalidating checkpoints and cross-worktree resume blocking on missing uncommitted changes.
- [x] 3.3 Implement the worker result artifact contract: schema validation, evidence references, fingerprint verification. Test missing, malformed and self-contradicting artifacts.

## 4. Supervised execution

- [x] 4.1 Establish the per-agent read-only enforcement matrix (flags, fingerprint verification, supervised fallback) and document it. Block unattended review where no enforcement exists.
- [x] 4.2 Add opt-in `run` and `resume` with asynchronous dispatch, approval gates and pre-dispatch eligibility rechecks. Test with fake Orca and provider responses.
- [x] 4.3 Verify pinned model selection, completion evidence and recovery from lost launch receipts. Block unsupported integrations.
- [x] 4.4 Implement validation, `review`, `escalate`, normalized failure signatures, no-op detection, correction caps and revision-bound approvals. Exercise repeated failures, cap exhaustion, quota loss and stale reviews end to end.

## 5. Release checks

- [x] 5.1 Document CLI examples, fallback behavior, approval and recovery in the router skill.
- [x] 5.2 Run the standard-library test suite and strict OpenSpec validation. Verify existing one-shot commands remain compatible and automated tests launch no live workers.
