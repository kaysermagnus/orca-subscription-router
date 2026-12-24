## ADDED Requirements

### Requirement: Governed Devin-hosted frontier inventory
The scheduler MAY treat a non-free Devin-hosted variant as frontier only when
operator configuration explicitly enables its hosted family, the live Devin
catalog verifies the exact model and context, the variant is an ordinary
effort variant, and fresh quota evidence binds it to the account-wide group.
It SHALL NOT be reclassified as `swe`; its family remains the underlying
vendor family for independence decisions.

#### Scenario: Configured Claude or GPT frontier candidate
- **WHEN** the operator enables a current Claude or GPT hosted family and live catalog plus fresh quota evidence verify an ordinary medium-effort variant
- **THEN** inventory may offer that exact model as a frontier candidate with family anthropic or openai respectively

#### Scenario: Unconfigured metered variant
- **WHEN** the live Devin catalog contains a costly model whose family is not explicitly enabled in operator configuration
- **THEN** inventory does not expose it as a routable candidate

#### Scenario: Missing quota evidence
- **WHEN** the catalog verifies a configured frontier variant but the self-serve quota probe is unavailable or malformed
- **THEN** the metered frontier variant is excluded while verified-free SWE variants remain available

### Requirement: Devin frontier capacity is included quota only
Devin-hosted frontier eligibility SHALL use only included self-serve daily and
weekly quota windows. On-demand credit balance, credit purchases, paid API
fallback and automatic overage SHALL NOT count as capacity or be suggested as
a substitute. Free SWE variants SHALL remain exempt from metered quota
admission exactly as before.

#### Scenario: Overage balance exists
- **WHEN** the account response reports any on-demand credit balance in addition to included quota
- **THEN** only the included daily/weekly quota fractions affect eligibility and the balance never adds headroom

#### Scenario: Free SWE remains free
- **WHEN** governed Devin frontier inventory is enabled and Devin SWE-2.1 Max remains marked Free in the live catalog
- **THEN** the SWE variant keeps `tier="swe"`, does not bind to the shared quota group and does not require metered final admission
