# Tasks

## 1. Regression coverage

- [x] 1.1 Add a critical-task regression test where research succeeds, the initial plan attempt fails, and recovery dispatches a correction without requiring approval of a nonexistent plan revision.
- [x] 1.2 Add coverage proving that implementation remains approval-gated and that correction fails closed when implementation attempt evidence exists without a plan revision.

## 2. Gate implementation

- [x] 2.1 Implement the evidence-bound correction exception in `subr/execute.py` and thread durable attempt evidence into both gate callers.

## 3. Verification

- [x] 3.1 Run `python3 -m unittest discover -s tests` and strict OpenSpec validation for this change and canonical specs.
