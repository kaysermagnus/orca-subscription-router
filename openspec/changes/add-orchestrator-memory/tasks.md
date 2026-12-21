## 1. Scopes and schema

- [x] 1.1 Add versioned memory tables (scopes, lessons, promotions, retention config) to the coordinator database migration chain. Test upgrade from the execution-only schema.
- [x] 1.2 Implement workspace association, clone association and identity resolution commands. Test same-name repositories in different workspaces and shared identity across a clone and its worktree.

## 2. Consolidation and retention

- [x] 2.1 Implement completion-time consolidation: archive, immutable expiry stamps, repository-scope promotion with provenance. Test idempotent retries and abandoned tasks.
- [x] 2.2 Implement promotion approval, rejection memory and withdrawal propagation. Test cross-scope withdrawal and re-retention minting a new ID.
- [x] 2.3 Implement fail-closed secret scanning before retention. Test detection refusal, false-positive exclusion and no silent redaction.
- [x] 2.4 Implement retention evaluation and cleanup. Test policy changes affecting only new archives and non-expiry of outcomes and decisions.

## 3. Recall integration

- [x] 3.1 Implement FTS5 indexing and ranked repository-scope recall within the 2,000-token history budget. Test relevance ordering, empty recall and missing FTS5 fallback.
- [x] 3.2 Integrate recall into the Context Builder: record selected IDs, omissions and estimates; keep recalled text advisory. Test budget overflow dropping history first.

## 4. Optional Hindsight

- [ ] 4.1 Verify local inference, embeddings and data boundaries before enabling the opt-in adapter. Provision separate banks per scope, never widened tags.
- [ ] 4.2 Implement candidate-ID recall resolved against local rows, plus idempotent publication after local commit. Test foreign results, stale versions and duplicate retries.
- [ ] 4.3 Simulate outages during recall and publication. Verify degraded-recall continuation and zero memory writes during previews.

## 5. Release checks

- [ ] 5.1 Document memory scopes, retention configuration and Hindsight setup in the router skill.
- [ ] 5.2 Run the full test suite and strict OpenSpec validation. Verify execution with memory disabled matches the pre-memory behavior exactly.
