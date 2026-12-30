# Spec Delta

## ADDED Requirements

### Requirement: Admission-governed Antigravity inventory capacity
For an Antigravity hosted model with a valid exact live shared-quota binding,
orchestrated inventory frontier fraction and exhaustion SHALL come only from
unrounded live group windows. Manual burn-ledger windows SHALL NOT block or
reduce that eligibility. Unmapped or malformed live evidence SHALL fail closed.

#### Scenario: Provider reset supersedes stale rolling estimate
- **WHEN** a valid live probe binds Gemini to a shared group with full current-window headroom while the manual rolling token ledger is exhausted by burns from before the provider reset
- **THEN** orchestrated inventory uses the live group fraction, treats the model as unexhausted, and does not subtract the stale manual rolling estimate

#### Scenario: Live exhaustion still binds
- **WHEN** a valid live shared-quota group window is exhausted even though the manual rolling token ledger has headroom
- **THEN** orchestrated inventory treats every model bound to that group as exhausted or ineligible according to the unrounded live fraction

#### Scenario: Manual ledger is not a substitute binding
- **WHEN** an Antigravity hosted model lacks an exact valid live shared-quota binding but the manual rolling token ledger has headroom
- **THEN** orchestrated inventory does not infer hosted capacity from the manual ledger and the model remains unverifiable or ineligible
