## 1. Capacity evidence and admission schema

- [x] 1.1 Add versioned capacity-admission, capacity-reservation, quota-observation/quarantine and failover-lineage persistence to the coordinator state migration chain. Test upgrade from the current execution schema and preservation of in-flight tasks.
- [x] 1.2 Define and validate capacity-admission records: identity, task/attempt/role, agent/model/family/integration, quota group/windows, probe timestamp, cost-estimate inputs, alternatives, blockers and instruction fingerprint. Test malformed and unbound records failing closed.
- [x] 1.3 Add bounded configuration for quota freshness (default 30s, range 0-120), probe timeout (default 10s, range 1-30), failover count (default 1, range 0-3 per task/phase), artifact-settling grace (default 30s, range 1-300), cost-estimate weights, unknown-conversion fraction estimates capped at 25% per window/attempt, and review-conservation policy defaulting to full review without exact coverage. Test missing keys using safe defaults and invalid/out-of-range values failing validation.

## 2. Shared-quota admission

- [x] 2.1 Normalize Antigravity `agy usage` groups into `(integration, group, window)` capacity evidence and bind configured models to exact shared groups. Test Claude/GPT group sharing, Gemini group separation, malformed fractions, missing groups and unmapped models failing closed rather than becoming model-scoped fallback groups.
- [x] 2.2 Refresh quota evidence immediately before launch after prompt/diff assembly, within the configured freshness interval and bounded probe timeout. Test stale positive evidence forcing a reprobe, unavailable or timed-out probes deferring or reselecting without holding group serialization open, and preview probes remaining memory-only.
- [x] 2.3 Require valid final admission evidence in production metered frontier launch paths, including auxiliary independent review and escalation helpers. Test direct low-level invocation refusal, launch-time supersession of provisional admission, receipt binding to the final version and explicit fake-admission test seams.
- [x] 2.4 Implement cost-class estimation from instruction/diff size, output reserve and optional provider weights, feeding existing eligibility/shortfall decisions. Test large noncritical work in opt-in bands, unknown conversion disclosure and no false exact-fit claims.
- [x] 2.5 Implement group-level serialized admission decisions across all applicable windows, backed by bounded reservations after instruction assembly. Test concurrent same-group admissions, terminal reservation reconciliation exactly once against usage/probe evidence, release only on proved zero consumption, conservative conversion when usage is missing, live-probe cache invalidation after consumed termination, conservative deduction supersession by post-termination probe/reset, unknown-conversion bounded-fraction validation or group-exclusive behavior, active/ambiguous attempts retaining headroom without time-only expiry, recorded human resolution, crash-stale reservation visibility/reconciliation and no silent reservation loss.

## 3. Terminal outcome reconciliation

- [x] 3.1 Implement the normalized terminal-outcome contract for Antigravity stream-json, including terminal result events after init, mutating-action evidence, usage counters, malformed events and high-confidence `RESOURCE_EXHAUSTED`/429/usage-limit classification. Regression-test the observed failure shape: verified init followed by ERROR and no artifact must not wait forever.
- [x] 3.2 Implement the strongest available Devin terminal/process/session reconciliation and preserve ambiguous outcomes when evidence disagrees. Test live-process, exited-process, missing-artifact and contradictory-evidence cases with fake evidence.
- [x] 3.3 Integrate terminal outcomes into resume before the `no result artifact yet` path. Test terminal success without artifact after a bounded configured grace period blocking without replacement, terminal failure without artifact, active worker without artifact, and ambiguous termination never dispatching a duplicate.

## 4. Capacity failure classification and failover

- [x] 4.1 Add distinct capacity-exhausted/missing-evidence attempt outcomes and prevent capacity exhaustion from incrementing correction or failure-signature counters. Test correction-count invariance.
- [x] 4.2 Quarantine high-confidence exhausted shared groups. With reset evidence, require reset passage plus a post-reset authoritative probe; without reset evidence, require a probe-observed recovery transition or recorded human resolution. Test lagging positive probes cannot lift early, same-group family exclusion and no override by stale positive cache.
- [x] 4.3 Implement bounded failover for read-only research/review only when termination is unambiguous, no valid artifact exists, action evidence shows no externally visible mutation and the coordinator checkout fingerprint is unchanged. Test new attempt IDs, family independence preservation, exhausted-group exclusion, lost-receipt ambiguity and lineage/count persistence across resume.
- [x] 4.4 Guard mutable implementation failover behind authoritative zero-effect action plus checkout evidence; otherwise use checkpointed handoff or human review. Test edited-checkout exhaustion never silently duplicating a writer.
- [x] 4.5 Surface capacity-deferred tasks and active/stale reservation blocks in status/next-action with model, family, group, reset evidence, estimate, alternatives, recorded human-resolution identity/evidence and explicit per-phase opt-in. Test opt-in never becoming standing authorization and task abandonment not releasing active or ambiguous reservations.

## 5. Usage accounting

- [ ] 5.1 Extract raw usage counters from Antigravity terminal streams and Devin session evidence for successful and failed attempts. Test init-then-error usage capture and artifactless failure capture.
- [ ] 5.2 Persist usage idempotently keyed by attempt plus provider conversation/session identity, preserving raw counters separately from normalized estimates. Test repeated resume does not double-count, terminal cumulative counters supersede partial observations, understood units update the ledger used for window admission, and unknown quota conversion is labelled unconverted.

## 6. Frontier review conservation

- [ ] 6.1 Implement review-scope classification (full, focused delta, lower-cost independent) using exact machine-readable prior artifacts, commit/range binding, findings, selected-file coverage, limitations and the configured assurance floor. Test missing or malformed prior coverage escalating rather than being trusted, same-family lower-cost critical review remaining ineligible and below-frontier lower-cost review not satisfying high/critical tier requirements.
- [ ] 6.2 Ensure focused delta reviews are bound to the final revision and verify the new production delta plus interactions without claiming full coverage. Test a small production change and a tests-only amendment after exact architectural review.
- [ ] 6.3 Codify OCR/local review coverage semantics: zero comments with empty selection or excluded production files are not clean coverage. Test coverage-manifest validation before evidence is accepted.

## 7. Release checks

- [ ] 7.1 Document capacity admission, terminal outcomes, failover safety, quota groups, usage accounting and review conservation in README, AGENTS and the router skill.
- [ ] 7.2 Run the full test matrix and strict OpenSpec validation. Perform a fake-provider end-to-end drill of verified init followed by quota exhaustion, automatic read-only failover, usage dedupe, concurrent admission serialization and deferred same-group alternatives without launching live workers in tests.
