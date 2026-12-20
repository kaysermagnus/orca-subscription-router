## ADDED Requirements

### Requirement: Capacity-governed launch admission
Every coordinator-initiated worker launch that can consume subscription or hosted
frontier capacity SHALL use the inventory/eligibility admission path before launch,
including auxiliary review, escalation and diagnosis. Admission evidence SHALL be
persisted before launch and bound to the attempt, role, model, family,
integration, quota evidence, cost estimate, alternatives and blockers. Production
metered launches without valid admission SHALL fail closed.

#### Scenario: Auxiliary review bypasses selection
- **WHEN** a coordinator helper attempts to launch an independent review directly through the low-level launcher without a prior admission record
- **THEN** no terminal or process is created and the helper reports that capacity admission is missing

#### Scenario: Admitted launch proceeds
- **WHEN** a review candidate passes inventory selection, fresh quota admission and integration pinning
- **THEN** the launch proceeds and its receipt can be traced to the persisted admission evidence

### Requirement: Fresh shared-quota evidence
Hosted frontier admission SHALL resolve the exact shared provider quota group and
use the lowest remaining fraction across applicable windows. Quota SHALL be
refreshed within a bounded interval immediately before launch, after expensive
prompt assembly. Missing, malformed or unavailable data is unverifiable capacity,
never unlimited. An exhausted group window excludes every model in that group.

#### Scenario: Shared third-party group exhausted
- **WHEN** Claude and GPT models hosted by Antigravity share a quota group whose five-hour window is exhausted but Gemini uses a separate group with eligible headroom
- **THEN** both Claude and GPT candidates are excluded and Gemini may be selected only if it independently satisfies the role constraints

#### Scenario: Probe unavailable
- **WHEN** the provider quota probe is unavailable or returns malformed data at admission time
- **THEN** the coordinator reselects another verifiable candidate or defers rather than assuming capacity exists

#### Scenario: Stale positive probe
- **WHEN** quota was probed before a large diff was assembled and the freshness interval elapsed before launch
- **THEN** the coordinator probes again and recomputes admission instead of relying on the stale snapshot

### Requirement: Cost-aware admission estimate
Before admission the coordinator SHALL estimate and record capacity cost class
from instructions, included context or diff size, output reserve, role and
optional provider cost weights. Estimates are evidence, not exact billing. Large
noncritical frontier work SHALL NOT use critical-only or opt-in capacity without
explicit approval. Unknown quota conversion SHALL be disclosed and handled
conservatively.

#### Scenario: Large review in near-exhausted band
- **WHEN** a full architectural review is estimated as large and the only eligible frontier group is in the opt-in band
- **THEN** the coordinator requires explicit per-phase approval or selects a cheaper sufficient review path instead of launching unattended

#### Scenario: Unknown provider cost conversion
- **WHEN** token counts are measurable but the provider does not expose how they convert to quota consumption
- **THEN** the admission record preserves the token estimate and marks quota conversion as unknown rather than claiming a proven fit

### Requirement: Terminal outcome reconciliation
Each integration SHALL normalize terminal outcomes as running, succeeded,
failed, capacity-exhausted or ambiguous, with usage evidence when available. The
coordinator SHALL reconcile this independently of result artifacts. Terminal
completion or failure without a valid artifact SHALL NOT remain pending
indefinitely. Ambiguous termination SHALL NOT trigger replacement.

#### Scenario: Stream error after a verified init
- **WHEN** an Antigravity stream verifies the pinned model and then ends with an ERROR result before any result artifact exists
- **THEN** the attempt is closed as the corresponding terminal failure rather than remaining in `no result artifact yet` forever

#### Scenario: Successful process without artifact
- **WHEN** terminal evidence proves a worker exited successfully but no valid result artifact appears after the artifact-settling grace period
- **THEN** the attempt is closed as missing completion evidence and the task follows the missing-evidence recovery path instead of waiting forever

#### Scenario: Worker still active
- **WHEN** terminal evidence shows the worker is still running and no artifact exists
- **THEN** the coordinator continues waiting and does not dispatch a duplicate

#### Scenario: Ambiguous terminal evidence
- **WHEN** process, stream and receipt evidence disagree about whether the worker is still alive
- **THEN** the attempt remains launch-ambiguous or blocked for reconciliation and no replacement worker is launched

### Requirement: High-confidence exhaustion classification
High-confidence structured or tightly patterned provider errors such as
`RESOURCE_EXHAUSTED`, HTTP 429 or explicit usage-limit messages SHALL be
classified as capacity exhaustion, preserving available provider, model, group,
window and reset evidence. This outcome SHALL NOT increment correction or
failure-signature counters. The affected shared group SHALL remain excluded
until reset passes or fresh authoritative evidence shows capacity.

#### Scenario: Resource exhausted after launch
- **WHEN** an Antigravity stream contains a terminal `RESOURCE_EXHAUSTED` usage-limit error for a Claude-family model
- **THEN** the attempt is classified as capacity-exhausted, the shared Claude/GPT quota group is quarantined, and correction counts are unchanged

#### Scenario: Generic provider error
- **WHEN** a worker fails with an error that does not contain structured or tightly patterned capacity evidence
- **THEN** it is not relabelled as quota exhaustion merely because the model is metered

#### Scenario: Transient rate limiting
- **WHEN** a provider returns HTTP 429 without explicit usage-limit, window or quota exhaustion evidence
- **THEN** the coordinator handles it as a transient or generic provider failure and does not quarantine the shared quota group as exhausted

#### Scenario: Positive probe after reset
- **WHEN** the recorded reset time has passed and a fresh provider probe shows eligible headroom
- **THEN** the quarantine is lifted and normal admission may resume

### Requirement: Safe capacity failover
Confirmed capacity exhaustion SHALL close the attempt distinctly and trigger
fresh admission for an eligible replacement or deferral. Replacement SHALL use a
new attempt, remain bounded, exclude the exhausted group and not weaken safety
or independence. Automatic restart requires authoritative proof of no mutating
action, externally visible effect or checkout change; otherwise use checkpointed
handoff or human review.

#### Scenario: Read-only review fails before effect
- **WHEN** a read-only review dies with capacity exhaustion before writing an artifact, action evidence shows no externally visible mutation and the checkout fingerprint is unchanged
- **THEN** the coordinator may admit a different eligible model in a fresh attempt without treating the first attempt as a correction

#### Scenario: Mutable worker made no effect
- **WHEN** an implementation worker dies with capacity exhaustion and authoritative action plus checkout evidence proves no mutating action or externally visible effect occurred
- **THEN** the coordinator may admit a replacement implementation worker in a fresh bounded attempt

#### Scenario: Mutable worker made edits
- **WHEN** an implementation worker dies with capacity exhaustion after modifying the checkout
- **THEN** the coordinator preserves the checkpoint evidence and does not silently start a duplicate writer

#### Scenario: Only same-group alternatives remain
- **WHEN** every otherwise suitable alternative belongs to the same exhausted shared quota group
- **THEN** the task defers with the reset time instead of retrying that group

#### Scenario: Failover loop
- **WHEN** successive replacement candidates also fail for capacity reasons beyond the configured bounded failover count
- **THEN** the task defers or waits for user input rather than continuously consuming more quota

### Requirement: Failed-attempt usage accounting
The coordinator SHALL persist provider usage evidence for successful and failed
attempts when available, deduplicated by attempt and provider conversation or
session. Raw counters SHALL be preserved separately from normalized estimates.
Unknown provider quota conversion SHALL remain unconverted evidence rather than
zero cost.

#### Scenario: Failed review still consumed capacity
- **WHEN** a review stream ends in capacity exhaustion after reporting input, output and total token usage
- **THEN** those raw counters are recorded once for the attempt even though no result artifact exists

#### Scenario: Repeated resume
- **WHEN** reconciliation runs again for the same terminal attempt
- **THEN** usage is not appended a second time

### Requirement: Frontier review conservation
Independent review SHALL use the smallest scope that still satisfies its
assurance floor: full architectural, focused delta or lower-cost independent
review. Prior artifacts count as coverage only when machine-readable and exactly
bound to commit/range, findings, files and limitations. Delta reviews SHALL
verify the delta and interactions without overstating coverage. Zero comments
with empty or excluded production selection are not clean coverage.

#### Scenario: Test-only final amendment
- **WHEN** a final commit changes only tests after an exact architectural frontier review and execution evidence validates those tests
- **THEN** the coordinator may rely on the documented review chain plus targeted independent evidence instead of automatically paying for another full architectural rereview

#### Scenario: Small production delta
- **WHEN** a final commit changes production code after a prior exact review
- **THEN** the reviewer examines that production delta and its interactions even if the review is focused rather than full

#### Scenario: Missing prior coverage
- **WHEN** prior review artifacts are absent, malformed, unbound or do not cover the relevant production files
- **THEN** the coordinator escalates to the required full or frontier review instead of treating zero comments as approval

### Requirement: Capacity-deferred operator visibility
The coordinator SHALL expose capacity-deferred tasks and launches with the
affected model, family, provider, quota group, window, reset time when known,
estimated cost class, rejected alternatives and next safe action. User opt-in
to consume nearly exhausted capacity SHALL be explicit per phase or launch and
SHALL NOT become a standing authorization.

#### Scenario: Deferred until reset
- **WHEN** no eligible family outside an exhausted group can perform a required critical review
- **THEN** status names the exhausted group, the reset evidence and the deferred state rather than presenting the task as a generic failure

#### Scenario: Explicit near-empty opt-in
- **WHEN** the user explicitly approves one nearly exhausted frontier launch
- **THEN** the approval is recorded for that phase or launch only and future launches require a new decision
