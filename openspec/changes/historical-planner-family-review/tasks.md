# Tasks

## 1. Regression coverage

- [x] 1.1 Add a dispatch regression test where the durable planner is Anthropic, current inventory would choose Google for a fresh plan, and review correctly remains eligible on Google.
- [x] 1.2 Add a dispatch regression test proving that, when no plan attempt exists, review does not exclude the family a hypothetical fresh preview planner would choose.

## 2. Routing implementation

- [x] 2.1 Thread historical planner-family evidence into existing-task review/diagnosis preview selection while preserving new-task preview behavior.
- [x] 2.2 Fail closed when a plan attempt exists but its family cannot be determined, matching capacity reselection behavior.
- [x] 2.3 Prevent existing-task review/diagnosis dispatch from falling back to hypothetical preview-planner exclusion when no historical planner exists.

## 3. Verification

- [x] 3.1 Run the focused regression test, the full unittest suite, strict validation for active changes, and canonical spec validation.
