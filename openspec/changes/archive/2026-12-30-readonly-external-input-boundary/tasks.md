# Tasks

## 1. Regression coverage

- [x] 1.1 Add a focused test proving read-only instructions state the checkout/coordinator-input boundary, forbid unsupplied sibling/outside probes, and require an artifact after permission denial.

## 2. Implementation

- [x] 2.1 Update read-only worker instructions with the explicit external-input boundary and artifact-after-denial obligation.

## 3. Verification

- [x] 3.1 Run the focused regression test, the full unittest suite, strict validation for active changes, and canonical spec validation.

## 4. Recovery evidence hardening

- [x] 4.1 Add regression coverage that pre-execution permission-denied Antigravity tool steps are non-effect evidence while generic errors, unknown future tools, malformed step identities, completed steps and unanchored denial-shaped text remain effect-ambiguous.
- [x] 4.2 Add regression coverage that missing-completion-evidence tasks can be explicitly reactivated only with the same zero-effect machine/operator proof as terminal failures.
- [x] 4.3 Implement the denied-action scan and missing-completion reactivation behavior.
