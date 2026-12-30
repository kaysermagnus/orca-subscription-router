# capacity-aware-failover Specification

## Purpose

Capacity-governed dispatch: every metered launch admits against probed
shared-quota evidence with serialized, cost-aware reservations that reconcile
exactly-once — usage is never dropped and never double-counted — while
observed exhaustion quarantines groups honestly and read-only phases fail
over safely instead of dying with the quota.

## Requirements

### Requirement: Capacity-governed launch admission
Every coordinator-initiated metered or hosted-frontier worker launch,
including auxiliary review, escalation and diagnosis, SHALL use capacity
admission before launch. Final admission evidence SHALL be persisted after
instruction assembly and launch-time quota evaluation, bound to attempt, role,
model, family, integration, quota evidence, cost estimate, alternatives,
blockers and instruction fingerprint. Production metered launches without valid
final admission SHALL fail closed.

#### Scenario: Auxiliary review bypasses selection
- **WHEN** a coordinator helper attempts to launch an independent review directly through the low-level launcher without a prior admission record
- **THEN** no terminal or process is created and the helper reports that capacity admission is missing

#### Scenario: Admitted launch proceeds
- **WHEN** a review candidate passes inventory selection, fresh quota admission and integration pinning
- **THEN** the launch proceeds and its receipt can be traced to the persisted admission evidence

#### Scenario: Refresh supersedes provisional admission
- **WHEN** launch-time quota evaluation after final instruction assembly disagrees with earlier admission evidence
- **THEN** the coordinator supersedes the provisional record, re-evaluates eligibility and reservation, persists the final admission version, and binds the receipt to that version or does not launch

### Requirement: Fresh shared-quota evidence
Hosted frontier admission SHALL resolve the exact shared provider quota group
and use the lowest remaining fraction across applicable windows. Quota evidence
SHALL be refreshed within a bounded interval immediately before launch, after
expensive prompt assembly, using a bounded probe timeout. Timeout, missing,
malformed, unavailable or unmapped data is unverifiable capacity, never
unlimited or a model-scoped fallback. An exhausted group window excludes every
model in that group.

#### Scenario: Shared third-party group exhausted
- **WHEN** Claude and GPT models hosted by Antigravity share a quota group whose five-hour window is exhausted but Gemini uses a separate group with eligible headroom
- **THEN** both Claude and GPT candidates are excluded and Gemini may be selected only if it independently satisfies the role constraints

#### Scenario: Probe unavailable
- **WHEN** the provider quota probe is unavailable or returns malformed data at admission time
- **THEN** the coordinator reselects another verifiable candidate or defers rather than assuming capacity exists

#### Scenario: Probe timeout during serialized admission
- **WHEN** the launch-time provider probe exceeds the configured timeout while admission for a group is serialized
- **THEN** the probe is treated as unavailable, the serialized decision is abandoned and reselects or defers, and the group lock is not held open indefinitely

#### Scenario: Model group mapping unavailable
- **WHEN** a configured model lacks a resolvable shared quota-group binding
- **THEN** it is excluded or deferred rather than admitted as its own group

#### Scenario: Stale positive probe
- **WHEN** quota was probed before a large diff was assembled and the freshness interval elapsed before launch
- **THEN** the coordinator probes again and recomputes admission instead of relying on the stale snapshot

#### Scenario: Preview probes remain memory-only
- **WHEN** `subr plan` reads or probes shared-quota evidence without launching a worker
- **THEN** it does not persist admission, quarantine, usage or ledger mutations

### Requirement: Cost-aware admission estimate
Before admission the coordinator SHALL estimate and record capacity cost class
from instructions, included context or diff size, output reserve, role and
optional provider cost weights. Estimates are evidence, not exact billing, and
SHALL feed eligibility/shortfall decisions. Large noncritical frontier work
SHALL remain ineligible in critical-only capacity and SHALL use opt-in capacity
only with explicit per-phase approval. Unknown quota conversion SHALL be
disclosed and handled conservatively.

#### Scenario: Large review in near-exhausted band
- **WHEN** a full architectural review is estimated as large and the only eligible frontier group is in the opt-in band
- **THEN** the coordinator requires explicit per-phase approval or selects a cheaper sufficient review path instead of launching unattended

#### Scenario: Unknown provider cost conversion
- **WHEN** token counts are measurable but the provider does not expose how they convert to quota consumption
- **THEN** the admission record preserves the token estimate and marks quota conversion as unknown rather than claiming a proven fit

### Requirement: Serialized capacity admission
Capacity admission for the same integration and quota group SHALL serialize
decisions across all applicable windows and reserve estimated cost in each
until the worker terminates, preventing concurrent coordinators from spending
the same headroom twice. Reservations SHALL be bounded, attempt-scoped, durable
across coordinator restart and counted as consumed headroom while active.
Instruction assembly SHALL complete before the serialized admission decision
opens.

#### Scenario: Concurrent same-group admissions
- **WHEN** two tasks concurrently seek frontier launches from the same near-empty shared group and window
- **THEN** the second admission is serialized behind or charged against the first reservation and reselects or defers if insufficient headroom remains

#### Scenario: Crash during admission
- **WHEN** the coordinator crashes after persisting a reservation but before worker outcome is known
- **THEN** the reservation remains visible and is reconciled from terminal evidence rather than silently disappearing, expiring while active or ambiguous, or lacking a recorded human resolution path

### Requirement: Unknown-conversion reservation
When token-to-quota conversion is unknown, admission SHALL NOT create a
zero-cost or unbounded reservation. The coordinator SHALL use a configured
bounded quota-fraction estimate, make the reservation exclusive for the
integration/group until terminal reconciliation, or defer. Large noncritical
work SHALL defer when no bounded estimate exists. Configured estimates SHALL
be at most 25 percent of a window per attempt and invalid values SHALL fail
validation.

#### Scenario: Unknown conversion already reserved
- **WHEN** a group has an active unknown-conversion reservation and no bounded quota-fraction estimate is configured
- **THEN** another admission for that group reselects or defers until the first reservation reconciles

#### Scenario: Large noncritical unknown conversion
- **WHEN** large noncritical work has unknown token-to-quota conversion and no bounded estimate
- **THEN** it defers instead of reserving zero, an unbounded amount or the whole group by default

#### Scenario: Excessive unknown-conversion estimate
- **WHEN** a configured unknown-conversion estimate exceeds 25 percent of a window per attempt or is malformed
- **THEN** configuration validation fails rather than silently reserving that amount

### Requirement: Reservation outcome reconciliation
Reservations SHALL reconcile exactly once at proven terminal outcome or
recorded human resolution. Release requires proof of no consumption; otherwise
reconcile against actual usage/probe evidence or a conservative reserved
estimate. Running, ambiguous or unproven attempts SHALL NOT free headroom;
time alone SHALL NOT expire them. No-consumption proof requires terminal
zero-usage evidence, host proof or human resolution. Stale or malformed
reservations SHALL remain visible and fail closed.

#### Scenario: Terminated launch reconciles reservation
- **WHEN** a launch using reserved estimated capacity reaches a proven terminal outcome
- **THEN** the reservation is released only when evidence proves no consumption, otherwise it is reconciled exactly once against usage/probe evidence or a conservative estimate before later admission

#### Scenario: Ambiguous worker retains reservation
- **WHEN** terminal evidence is ambiguous or the worker may still be alive
- **THEN** the reservation remains counted as consumed headroom and no later admission may reuse that headroom

#### Scenario: Unproven attempt cannot time out
- **WHEN** terminal evidence remains ambiguous and no terminal zero-usage evidence, authoritative host proof or recorded human resolution exists
- **THEN** time-based expiry alone cannot free the reservation headroom

### Requirement: Live-probe reservation reconciliation
When a consumed reservation reconciles on a live-probe group, cached probe
evidence predating termination SHALL NOT admit later work. The coordinator
SHALL require authoritative post-termination probe evidence before reuse.
Conservative local deductions on such groups SHALL be superseded by
post-termination probe evidence or window reset.

#### Scenario: Fast consecutive admissions
- **WHEN** a worker terminates within the probe freshness interval after consuming capacity whose conversion is unknown
- **THEN** a cached pre-termination probe cannot admit the next launch; fresh post-termination evidence or the reconciled deduction governs admission

#### Scenario: Post-termination probe supersedes deduction
- **WHEN** a conservative reconciled deduction exists and authoritative post-termination probe evidence or window reset becomes available
- **THEN** the deduction is superseded exactly once rather than accumulating indefinitely

### Requirement: Terminal outcome reconciliation
Each integration SHALL normalize terminal outcomes as running, succeeded,
failed, capacity-exhausted or ambiguous, with usage evidence when available. The
coordinator SHALL reconcile this independently of result artifacts. Terminal
completion or failure without a valid artifact SHALL NOT remain pending
indefinitely. Ambiguous termination SHALL NOT trigger replacement. The
artifact-settling grace period SHALL be bounded, configurable and validated.

#### Scenario: Stream error after a verified init
- **WHEN** an Antigravity stream verifies the pinned model and then ends with an ERROR result before any result artifact exists
- **THEN** the attempt is closed as the corresponding terminal failure rather than remaining in `no result artifact yet` forever

#### Scenario: Successful process without artifact
- **WHEN** terminal evidence proves a worker exited successfully but no valid result artifact appears after the artifact-settling grace period
- **THEN** the attempt is closed as missing completion evidence, the task blocks for reconciliation or human review instead of waiting forever, and no replacement launches merely because the process exited

#### Scenario: Worker still active
- **WHEN** terminal evidence shows the worker is still running and no artifact exists
- **THEN** the coordinator continues waiting and does not dispatch a duplicate

#### Scenario: Ambiguous terminal evidence
- **WHEN** process, stream and receipt evidence disagree about whether the worker is still alive
- **THEN** the attempt remains launch-ambiguous or blocked for reconciliation and no replacement worker is launched

### Requirement: High-confidence exhaustion classification
High-confidence structured or tightly patterned provider errors SHALL be
classified as capacity exhaustion when they contain `RESOURCE_EXHAUSTED` or
explicit usage-limit/quota evidence. Bare HTTP 429 is transient/generic.
Preserve available provider, model, group, window and reset evidence. This
outcome SHALL NOT increment correction or failure-signature counters.

#### Scenario: Resource exhausted after launch
- **WHEN** an Antigravity stream contains a terminal `RESOURCE_EXHAUSTED` usage-limit error for a Claude-family model
- **THEN** the attempt is classified as capacity-exhausted, the shared Claude/GPT quota group is quarantined, and correction counts are unchanged

#### Scenario: Generic provider error
- **WHEN** a worker fails with an error that does not contain structured or tightly patterned capacity evidence
- **THEN** it is not relabelled as quota exhaustion merely because the model is metered

#### Scenario: Transient rate limiting
- **WHEN** a provider returns HTTP 429 without explicit usage-limit, window or quota exhaustion evidence
- **THEN** the coordinator handles it as a transient or generic provider failure and does not quarantine the shared quota group as exhausted

### Requirement: Exhaustion quarantine lifting
When reset evidence exists, the affected shared group SHALL remain excluded
until reset passes and a post-reset authoritative probe shows capacity. Without
reset evidence, lifting requires an authoritative recovery transition or
recorded human resolution; a single positive probe is insufficient. The
transition SHALL include post-exhaustion probe evidence that the window was
exhausted before later capacity. Lifting evidence SHALL post-date the
exhaustion observation.

#### Scenario: Positive probe before recorded reset
- **WHEN** hard exhaustion evidence records a future reset but a lagging or demand-smoothed probe soon reports capacity
- **THEN** the group remains excluded until reset passes and a post-reset authoritative probe confirms capacity

#### Scenario: Positive probe without reset evidence
- **WHEN** no reset evidence exists and the first post-error probe still reports capacity
- **THEN** that single positive probe cannot lift quarantine; only a probe-observed recovery transition or recorded human resolution can

#### Scenario: Positive probe after reset
- **WHEN** the recorded reset time has passed and a fresh provider probe shows eligible headroom
- **THEN** the quarantine is lifted and normal admission may resume

### Requirement: Safe capacity failover
Confirmed capacity exhaustion SHALL close the attempt distinctly and trigger
fresh admission for an eligible replacement or deferral. Replacement SHALL use a
new attempt, remain bounded per task/phase, exclude the exhausted group and not
weaken safety or independence. Failover lineage/count SHALL survive resume.
Automatic restart requires authoritative proof that no mutating action,
externally visible effect or checkout change occurred; otherwise use
checkpointed handoff or human review.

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
- **THEN** the task defers with the reset time when known instead of retrying that group

#### Scenario: Failover loop
- **WHEN** successive replacement candidates also fail for capacity reasons beyond the configured bounded failover count
- **THEN** the task defers or waits for user input rather than continuously consuming more quota

#### Scenario: Resume during a failover chain
- **WHEN** the coordinator crashes or resumes after one or more capacity failovers for the same task and phase
- **THEN** persisted failover lineage preserves the bounded count across resume instead of resetting it

#### Scenario: Lost receipt remains ambiguous
- **WHEN** a launch receipt is lost or malformed and host evidence cannot prove exactly one matching worker reached unambiguous terminal capacity exhaustion
- **THEN** receipt recovery remains ambiguous and no failover replacement is launched

### Requirement: Failed-attempt usage accounting
Provider usage evidence SHALL be persisted for successful and failed attempts
when available. Reapplying identical terminal evidence SHALL be a no-op, and
terminal cumulative counters SHALL supersede partial observations for the same
attempt/session. Raw counters SHALL be preserved separately from normalized
estimates. Understood units SHALL update the ledger used for window admission;
unknown conversion SHALL remain unconverted evidence rather than zero cost.

#### Scenario: Failed review still consumed capacity
- **WHEN** a review stream ends in capacity exhaustion after reporting input, output and total token usage
- **THEN** those raw counters are recorded once for the attempt even though no result artifact exists

#### Scenario: Repeated resume
- **WHEN** reconciliation runs again for the same terminal attempt
- **THEN** usage is not appended a second time

#### Scenario: Failed manual-evidence attempt affects admission
- **WHEN** a failed metered worker on a manual-evidence subscription reports measurable token usage
- **THEN** one normalized ledger event is recorded and subsequent admission sees the reduced remaining capacity

#### Scenario: Partial usage before terminal cumulative usage
- **WHEN** init or partial stream usage is observed before terminal cumulative usage for the same attempt/session
- **THEN** normalized accounting uses the terminal cumulative counters and does not add the partial observations separately

### Requirement: Frontier review conservation
Independent review SHALL use the smallest scope satisfying the configured
assurance floor: required reviewer tier, family independence and final-revision
coverage. Scope reduction SHALL NOT skip re-review or weaken evidence binding
or blocking rules. Prior artifacts count only when machine-readable and exactly
bound to commit/range, findings, files and limitations. Empty or excluded
production selections are not clean coverage.

#### Scenario: Test-only final amendment
- **WHEN** a final commit changes only tests after an exact architectural frontier review and execution evidence validates those tests
- **THEN** the coordinator may rely on the documented review chain plus targeted independent review evidence bound to the final revision instead of automatically paying for another full architectural rereview

#### Scenario: Small production delta
- **WHEN** a final commit changes production code after a prior exact review
- **THEN** a new independent review bound to the final revision examines that production delta and its interactions even if the review is focused rather than full

#### Scenario: Lower-cost reviewer would weaken independence
- **WHEN** a critical task planned by one family has a lower-cost review candidate only within the same family
- **THEN** conservation does not treat that candidate as satisfying critical-review family independence

#### Scenario: Lower-cost reviewer below required tier
- **WHEN** a high or critical task requires a frontier reviewer and the lower-cost candidate is SWE or local tier
- **THEN** conservation does not treat that candidate as satisfying the required reviewer tier

#### Scenario: Missing prior coverage
- **WHEN** prior review artifacts are absent, malformed, unbound or do not cover the relevant production files
- **THEN** the coordinator escalates to the required full or frontier review instead of treating zero comments as approval

### Requirement: Bounded capacity configuration
Capacity configuration SHALL provide safe defaults when keys are absent:
freshness 30s (range 0-120), probe timeout 10s (range 1-30), failover count 1
per task/phase (range 0-3), artifact-settling grace 30s (range 1-300),
unknown-conversion estimates capped at 25% per window/attempt, and full review
scope unless exact coverage supports reduction. Invalid or out-of-range values
SHALL fail validation. Optional cost weights SHALL NOT convert unknown quota
units into proven fit.

#### Scenario: Missing capacity configuration
- **WHEN** capacity configuration keys are absent
- **THEN** the safe defaults apply instead of unlimited failover, instantaneous artifact closure or automatic reduced review scope

#### Scenario: Out-of-range capacity configuration
- **WHEN** freshness, probe timeout, failover count, artifact-settling grace or unknown-conversion estimate is outside its validated range
- **THEN** configuration validation fails rather than silently disabling the safety contract

### Requirement: Capacity-deferred operator visibility
The coordinator SHALL expose capacity-deferred tasks, launches and active or
stale reservation blocks with affected model, family, provider, quota group,
window, reset time when known, estimated cost class, rejected alternatives and
next safe action. Recorded human resolution SHALL identify the
attempt/reservation and evidence. User opt-in SHALL be per phase or explicit
launch and SHALL NOT become a standing authorization.

#### Scenario: Deferred until reset
- **WHEN** no eligible family outside an exhausted group can perform a required critical review
- **THEN** status names the exhausted group, the reset evidence and the deferred state rather than presenting the task as a generic failure

#### Scenario: Explicit near-empty opt-in
- **WHEN** the user explicitly approves one nearly exhausted frontier launch
- **THEN** the approval is recorded for that phase or launch only and future launches require a new decision

#### Scenario: Stuck reservation visible
- **WHEN** an ambiguous attempt reservation continues to block a shared group
- **THEN** the operator surface shows the reservation, attempt identity, supporting evidence and safe human-resolution action

#### Scenario: Abandoned task reservation remains visible
- **WHEN** an operator abandons a task whose active or ambiguous attempt holds a reservation
- **THEN** abandonment ends task dispatch but does not release the reservation, which remains visible until terminal proof or explicit recorded resolution

### Requirement: Terminal liveness binds the worker command
Terminal-liveness evidence used for terminal failure, capacity exhaustion and
failover decisions SHALL represent the worker command, not merely the Orca
terminal shell that hosts it. If a keep-open shell can outlive the worker, the
launcher SHALL arrange shell termination with the worker or the coordinator
SHALL treat liveness as unprovable rather than evidence that the worker is
alive.

#### Scenario: Artifactless worker exit is terminal evidence
- **WHEN** a Devin worker process exits without a result artifact while its hosting terminal remains open only for inspection
- **THEN** terminal reconciliation does not classify the worker as running merely because that shell remains open

#### Scenario: Shell death after worker death does not manufacture effects
- **WHEN** an artifactless worker has already exited and its hosting shell later closes
- **THEN** the terminal outcome remains the original worker terminal outcome and no additional worker effect is inferred

#### Scenario: Mutable Devin worker completion is terminal evidence
- **WHEN** a mutable Devin worker finishes its assigned turn without writing a result artifact
- **THEN** its noninteractive CLI exits instead of returning to an interactive prompt, so the coordinator does not wait forever behind a completed session

### Requirement: Operator reactivation after zero-effect process death
A task blocked on terminal failure MAY re-enter the failed phase only through
an explicit operator command — never automatically. Reactivation SHALL require
positive zero-effect confirmation with a recorded evidence note, SHALL be
recorded with actor="user", and SHALL machine-verify artifact absence, a clean
mutation scan and an unchanged checkout fingerprint, refusing whenever
machine-contradicting evidence exists.

#### Scenario: Verified zero-effect reactivation re-enters the phase
- **WHEN** a worker died terminally with no artifact, an empty mutation scan and an unchanged checkout fingerprint, and the operator confirms zero effect with a rationale note
- **THEN** the task re-enters the failed phase's active state with a user-actor transition and the phase redispatches

#### Scenario: Missing confirmation or rationale refuses
- **WHEN** the operator omits the explicit zero-effect confirmation or the evidence note
- **THEN** no state transition occurs and the task remains blocked

#### Scenario: Machine-contradicted zero effect refuses
- **WHEN** mutation evidence, a late-arriving artifact or checkout drift exists for the terminal attempt
- **THEN** reactivation is refused as effect-ambiguous regardless of operator attestation

#### Scenario: Non-terminal blocks are not reactivatable
- **WHEN** a task is blocked on invalid evidence, pin failure or any non-terminal cause, or is not blocked at all
- **THEN** the reactivation command refuses without state change

### Requirement: Permission-denied tool invocations are non-effect evidence
Antigravity stream mutation scanning SHALL distinguish a tool invocation that
the permission engine denied before execution from an invocation whose effect
is unknown or completed. A step whose terminal evidence is the integration's
pre-execution permission denial, with no completed execution for that step,
SHALL NOT count as a mutating action. Generic errors, active steps, completed
steps, malformed evidence and unknown future tools SHALL remain mutating or
ambiguous evidence.

#### Scenario: Denied command does not block zero-effect proof
- **WHEN** a read-only Antigravity worker invokes a shell command and the stream records the integration's permission-check denial before execution
- **THEN** the mutation scan does not count that denied invocation as a mutating action

#### Scenario: Generic tool error remains effect-ambiguous
- **WHEN** a non-readonly tool step ends with an error other than pre-execution permission denial
- **THEN** the mutation scan continues to count it as mutating or effect-ambiguous evidence

### Requirement: Zero-effect missing-completion reactivation
A task blocked on missing completion evidence after a terminal worker result
MAY re-enter the failed phase only through the same explicit operator
zero-effect reactivation contract as terminal process death. Reactivation
SHALL require positive operator confirmation and rationale, artifact absence,
a clean mutation scan and an unchanged checkout fingerprint.

#### Scenario: Successful artifactless worker is reactivatable after proof
- **WHEN** terminal evidence proves a worker completed without an artifact, machine evidence shows no mutation or checkout drift, and the operator confirms zero externally visible effect with a rationale note
- **THEN** the task re-enters the failed phase's active state and the phase redispatches

#### Scenario: Missing-completion reactivation remains evidence-bound
- **WHEN** mutation evidence, a late-arriving artifact or checkout drift exists for the artifactless terminal attempt
- **THEN** reactivation is refused as effect-ambiguous regardless of operator attestation
