# Spec Delta

## ADDED Requirements

### Requirement: Plain-string finding evidence
When a failed artifact represents findings as plain strings, downstream correction evidence SHALL preserve their text as advisory evidence. Plain strings SHALL NOT become blocking findings merely because they are preserved.

#### Scenario: Diagnosis string reaches correction
- **WHEN** a failed diagnosis or review artifact carries a plain-string finding and correction is dispatched
- **THEN** the correction brief includes that finding text

#### Scenario: String shape does not escalate severity
- **WHEN** an artifact carries a plain-string finding without structured blocking metadata
- **THEN** the coordinator does not treat the string alone as a blocking finding
