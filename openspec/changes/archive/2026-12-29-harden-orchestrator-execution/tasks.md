# Tasks

## 1. Correction-brief evidence guarantee

- [x] 1.1 Treat failed-attempt findings as mandatory brief content for implementation, correction and diagnosis roles when present; overflow must block before launch rather than omit them.
- [x] 1.2 Preserve structured failure/finding details from result artifacts in downstream evidence without relying on worker-only summaries.
- [x] 1.3 Add regression coverage proving a correction worker cannot launch with failed-review findings silently omitted.
- [x] 1.4 Clarify review instructions so read-only shell inspection remains available when no file-reading tool exists, without weakening checkout-write denial.
- [x] 1.5 Make brief overflow a recoverable deferred state with regression coverage for correcting after capacity/context adjustment.
- [x] 1.6 Bind review diffs to the task's initial recorded checkout head and prove committed implementation work reaches the reviewer in a clean checkout.

## 2. Validation command configuration

- [x] 2.1 Add the explicit `orchestration.validation_commands` shape so machine-local overlays can replace it intentionally.
- [x] 2.2 Validate command entries strictly and fail closed on malformed configuration.
- [x] 2.3 Regression-test overlay effectiveness and malformed configuration rejection.

## 3. Split-checkout reconciliation control

- [x] 3.1 Add a reconcile-only path through the execution engine and `subr resume --reconcile-only`.
- [x] 3.2 Ensure reconcile-only performs artifact validation/reconciliation but never validation-side effects or next-phase dispatch.
- [x] 3.3 Regression-test reconcile-in-review-worktree followed by dispatch-in-implementation-checkout.

## 4. Terminal liveness and recovery

- [x] 4.1 Make Orca terminal liveness represent the worker command rather than a lingering keep-open shell, or fail closed when that cannot be proven.
- [x] 4.2 Clear stale return-phase state on superseding correction/terminal transitions and cover the operator reactivation path.
- [x] 4.3 Add regression tests for artifactless worker exit and reactivation after a correction-phase terminal failure.
- [x] 4.4 Launch mutable Devin workers with print-and-exit mode while preserving interactive supervised read-only sessions.

## 5. Verification and review

- [x] 5.1 Run the full unittest suite and strict OpenSpec validation.
- [x] 5.2 Produce the required independent review artifact before publication.

## 6. Correction-cap operator continuation

- [x] 6.1 Add an explicit audited continuation that revalidates and reconciles the exact capped failure artifact under the current policy.
- [x] 6.2 Prevent ordinary resume from blindly replaying the capped phase after the cap checkpoint.
- [x] 6.3 Regression-test exactly-once accounting, cap enforcement, and the plain-resume hold.
