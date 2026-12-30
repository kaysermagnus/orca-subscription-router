## ADDED Requirements

### Requirement: Read-only external input boundary is explicit
Unattended read-only worker instructions SHALL define the readable input
boundary as the checkout plus coordinator-protected input references. Workers
SHALL be instructed not to probe sibling repositories or other outside paths
unless those paths are explicitly supplied as coordinator inputs.

#### Scenario: Sibling path is outside the input boundary
- **WHEN** a read-only review brief quotes historical task text mentioning a sibling repository but no sibling files are supplied as coordinator inputs
- **THEN** the worker instructions direct the reviewer not to probe that outside path

### Requirement: Permission denial does not erase completion evidence
When outside evidence is needed but unavailable inside the explicit input
boundary, the worker SHALL record the limitation or exclusion in its result
artifact and SHALL still write that artifact. A permission denial SHALL NOT be
treated as a reason to finish artifactless.

#### Scenario: Denied read still produces an artifact
- **WHEN** an unattended read-only worker encounters a denied read outside the explicit input boundary
- **THEN** the instructions require a success, failed, or blocked result artifact rather than ending without completion evidence
