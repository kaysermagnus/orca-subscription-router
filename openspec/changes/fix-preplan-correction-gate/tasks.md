# Tasks

## 1. Regression coverage

- [x] 1.1 Add a critical-task regression test where research succeeds, the initial plan attempt fails, the replacement planning attempt carries the failure evidence, and implementation still waits for approval of the first accepted plan revision.
- [x] 1.2 Add coverage proving that implementation remains approval-gated and that correction fails closed when implementation attempt evidence exists without a plan revision.
- [x] 1.3 Add coverage proving a legacy pre-plan correction cannot complete directly into validation/review with `plan_revision` still zero.

## 2. Gate implementation

- [x] 2.1 Implement the evidence-bound correction exception in `subr/execute.py` and thread durable attempt evidence into both gate callers.
- [x] 2.2 Route failed research/planning attempts back into the phase whose evidence is missing, carry failure evidence into those replacement briefs, and route pre-plan correction completion back to research/planning rather than validation.

## 3. Verification

- [x] 3.1 Run `python3 -m unittest discover -s tests` and strict OpenSpec validation for this change and canonical specs.
