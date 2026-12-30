# Tasks

## 1. Regression coverage

- [x] 1.1 Add a critical-task regression test where research succeeds, the initial plan attempt fails, the replacement planning attempt carries the failure evidence, and implementation still waits for approval of the first accepted plan revision.
- [x] 1.2 Add coverage proving that implementation remains approval-gated and that correction fails closed when implementation attempt evidence exists without a plan revision.
- [x] 1.3 Add coverage proving a legacy pre-plan correction cannot complete directly into validation/review with `plan_revision` still zero.
- [x] 1.4 Add coverage proving blocking findings on a failed initial planning artifact also re-enter planning rather than post-implementation correction.
- [x] 1.5 Add coverage proving failed pre-plan diagnosis and failed legacy pre-plan correction re-enter the missing research/planning phase rather than dispatching unapproved mutable correction or wedging on revision-zero approval.

## 2. Gate implementation

- [x] 2.1 Implement the evidence-bound correction exception in `subr/execute.py` and thread durable attempt evidence into both gate callers.
- [x] 2.2 Route failed research/planning attempts back into the phase whose evidence is missing, carry failure evidence into those replacement briefs, and route pre-plan correction completion back to research/planning rather than validation.
- [x] 2.3 Ensure operator recovery commands immediately redispatch an active research/planning phase re-entered through that recovery path instead of silently leaving it idle.

## 3. Verification

- [x] 3.1 Run `python3 -m unittest discover -s tests` and strict OpenSpec validation for this change and canonical specs.
