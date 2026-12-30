# phase-routing Specification

## Purpose

Multi-phase orchestrated execution: an explainable, non-executing preview
decomposes work into phases assigned across model tiers by a deterministic
impact rubric — cheap capable workers by default, frontier subscriptions
conserved by quota bands for planning, review and escalation, with every
assignment explainable and every preview immutable once created.

## Requirements

### Requirement: Explainable, non-executing preview
`subr plan --task TEXT [--json]` SHALL classify complexity and impact
separately, use the higher level, and explain the signals, assumptions and
required capabilities. Unclear scope SHALL default to medium with the
assumption surfaced. Classification MAY use the configured local model;
unavailable or invalid output SHALL fall back to deterministic rules. Local
advice SHALL NOT lower a rule-based floor. Preview SHALL NOT create or register
any repository identity in orchestrator state.

#### Scenario: A short request with large impact
- **WHEN** the task is "change production payment authorization" and the local classifier says low
- **THEN** the effective level is critical and the preview explains the impact override

### Requirement: Deterministic impact rubric
Impact SHALL be assessed from these signals: reversibility, blast radius,
data or money at risk, security surface, and external visibility. Examples:
trivial is cosmetic; low touches one module's behavior; medium changes a
user-visible feature; high crosses service boundaries or shared contracts;
critical is irreversible, financial, authentication or production data. The
highest matching signal wins.

#### Scenario: Cosmetic wording change
- **WHEN** the task fixes a typo in documentation
- **THEN** impact is trivial regardless of how many files the word appears in

#### Scenario: Ambiguous scope
- **WHEN** the task says "clean up the router" with no further detail
- **THEN** the preview reports medium with the unclear-scope assumption listed in reasons

### Requirement: Preview immutability
Preview SHALL NOT launch workers, spend quota, create a task or modify a
checkout, ledger or state. Usage evidence SHALL be gathered read-only: live
probes and session logs are scanned in memory and never written to the ledger.

#### Scenario: Unavailable reviewer
- **WHEN** a user requests a JSON preview with no eligible reviewer
- **THEN** the review phase has null agent and model IDs and a blocker, the exit code is 2 and no task is created

#### Scenario: Local classifier offline
- **WHEN** a user previews a spelling correction without a local model
- **THEN** the CLI reports the heuristic decision and schedules no frontier work

### Requirement: Preview output contract
JSON stdout SHALL be one object with `complexity`, `impact`, `level`,
`reasons` and ordered `phases`. Each phase names its role, required
capabilities, agent, model, effort allocation, selection reason and blocker.
Unavailable selections SHALL use null IDs, not invented models. Exit 0 when
all required phases assign, 2 when input is invalid or one is blocked.

#### Scenario: Preview does not mutate the ledger
- **WHEN** session logs contain burns not yet imported by `sync`
- **THEN** the preview accounts for them in memory and `burns.jsonl` is byte-identical afterwards

### Requirement: Model metadata schema
Every configured model SHALL declare `family`, `tier` and
`max_context_tokens`. `family` is the underlying vendor family (anthropic,
openai, google, swe, local), independent of the hosting provider. `tier` is
frontier, swe or local. A model missing `family` SHALL be ineligible for
independence-constrained roles; missing `tier` SHALL be ineligible for
frontier-only roles; missing `max_context_tokens` SHALL be ineligible for
phases whose estimated brief cannot be proven to fit.

#### Scenario: Hosted foreign family
- **WHEN** antigravity hosts both Gemini and Claude models
- **THEN** a Claude model hosted there counts as the anthropic family and cannot independently review an anthropic planner

#### Scenario: Small model excluded from frontier work
- **WHEN** a high task needs frontier planning and only haiku/mini-class models have capacity
- **THEN** they are ineligible regardless of family and the phase is deferred or reselected

### Requirement: Phase assignments
The scheduler SHALL use the following default policy. Every implementation
includes tests where applicable and ends in deterministic validation.
Research precedes planning for medium and above and is always read-only.
Reviewers SHALL run in fresh sessions without write access to the
implementation. Corrections use the implementation model at the same or
higher effort. Diagnosis uses a frontier family, preferring one different
from the implementer when eligible.

#### Scenario: Default phase matrix
- **WHEN** the effective level is known and all preferred models are available
- **THEN** assignments follow this matrix:

| Level | Researcher | Planner | Implementer | Reviewer |
|---|---|---|---|---|
| Trivial | None | None | SWE Flash | Checks only |
| Low | None | SWE Medium | SWE Medium | Checks only |
| Medium | SWE High | SWE High | SWE High | SWE Max |
| High | SWE Max | Frontier | SWE Max | Frontier |
| Critical | SWE Max | Frontier A | SWE Max | Frontier B |

#### Scenario: High review family preference
- **WHEN** a high task was planned by one frontier family and only that family has capacity
- **THEN** review MAY proceed in a fresh same-family session with the independence limitation recorded, unlike critical review which blocks

### Requirement: Model suitability and independence
The scheduler SHALL prefer SWE-2.1 at the indicated effort unless Flash is
specified. Equivalent verified free variants MAY substitute if capable.
Critical review SHALL use a different underlying model family from planning;
different effort levels, aliases, providers or hosts for the same family do
not count. If research raises the level, the scheduler SHALL replan before
edits.

#### Scenario: Feature within a single module
- **WHEN** free SWE High and Max are available and support the task
- **THEN** High plans and implements, checks run, and a fresh Max session reviews the diff

#### Scenario: No independent family
- **WHEN** a critical planner used Claude and only Claude variants remain eligible
- **THEN** review is blocked with an explanation and the task cannot complete

### Requirement: Frontier family evidence bootstrap
Configured frontier families SHALL be eligible from their configured priors,
including first use with empty history. Outcomes SHALL adjust preference over
time. Unconfigured or unidentified families SHALL be ineligible for mandatory
roles.

#### Scenario: Cold start with empty history
- **WHEN** the first high task runs before any outcome has ever been recorded
- **THEN** configured frontier families are eligible at their configured priors and the preview notes that no local evidence exists yet

### Requirement: Eligibility and subscription conservation
Before dispatch the scheduler SHALL recheck installation, explicit model
selection, required capabilities, context fit, live pricing and applicable
quota windows. It SHALL reject exhausted, disabled or unverifiable metered
routes, paid APIs and automatic overage. Known insufficient same-unit
capacity SHALL block dispatch.

#### Scenario: Known shortfall
- **WHEN** a phase needs 8,000 tokens and its narrowest window has 4,000 left
- **THEN** that candidate is excluded even though the window is not empty

#### Scenario: Zero-limit window
- **WHEN** a window is defined without a positive limit
- **THEN** it is treated as unknown capacity, never as unlimited

### Requirement: Verifiable usage evidence
A metered route is verifiable when current-window usage is measurable through
a live probe or deduplicated session-log import and a positive limit is
configured. Manually maintained ledgers count as evidence but SHALL be
flagged as manual in the selection reason. Windows with missing or zero
limits SHALL NOT count as full headroom.

#### Scenario: Manual-only subscription
- **WHEN** a subscription has no probe and no importable logs, only user-recorded burns
- **THEN** it remains routable but its preview and selection reasons are labelled manual-evidence

### Requirement: Verified free worker
A free SWE route SHALL require a standalone standard variant marked Free by
the current Devin CLI catalog. It SHALL ignore metered ACU limits for that
variant only. A missing price, Fusion sidekick, Priority or Ultrafast variant
SHALL NOT qualify.

#### Scenario: Unverified default
- **WHEN** the catalog cannot verify a free model
- **THEN** the launcher never falls back to the Devin default

### Requirement: Frontier quota bands
Frontier eligibility SHALL use explicit configured model families and the
lowest remaining fraction across applicable windows, computed from unrounded
remaining and limit values, including shared model groups. Band boundaries
0/5/20/50/80 percent SHALL be evaluated on those unrounded fractions. Bands
SHALL apply to frontier work only.

#### Scenario: Configurable defaults
- **WHEN** no custom bands are configured
- **THEN** the following limits apply:

| Remaining | Eligible work |
|---|---|
| 80% to 100% | Requested planning, review and escalation |
| 50% to below 80% | High and critical planning, review and escalation |
| 20% to below 50% | Required planning and review remain eligible; optional second opinions do not |
| 5% to below 20% | Critical phases only |
| Above 0% to below 5% | Explicit per-phase user opt-in only |
| 0% | Never |

#### Scenario: Rounding does not cross a boundary
- **WHEN** a window reports 79.96 percent remaining
- **THEN** it is evaluated in the 50-to-80 band even if a rounded display shows 80.0

### Requirement: Reselection at dispatch
Equivalent frontier candidates SHALL be ordered by conservation value:
fixed-window capacity expiring soonest first, then rolling windows by soonest
aging-out, then unknown resets last. An idle rolling window has no aging burns
and SHALL NOT be confused with an unknown reset. If a required phase cannot
run, try another eligible subscription, then defer.

#### Scenario: Expiring fixed quota preferred
- **WHEN** a monthly subscription resets in two hours with ample headroom and an equivalent rolling-window candidate exists
- **THEN** the fixed-window candidate is preferred because its unused capacity expires

#### Scenario: Quota changes after preview
- **WHEN** a planned Claude group runs out before dispatch but Gemini remains eligible
- **THEN** the scheduler selects Gemini if it meets the phase constraints and records why it switched

#### Scenario: Free worker despite metered exhaustion
- **WHEN** Devin's ACU budget is exhausted but standard SWE-2.1 High is confirmed free
- **THEN** routine coding can proceed without charging the ACU ledger

#### Scenario: Price changes during the task
- **WHEN** a selected SWE model loses its Free designation before launch
- **THEN** the scheduler reselects an eligible worker or defers without launching an unpinned default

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

### Requirement: Historical planner family binding
For an existing task, independence-constrained review and escalation SHALL derive the planner family from durable evidence for the planner lineage, preferring the latest successful plan attempt whose artifact feeds the pipeline and otherwise using the latest plan attempt with worker evidence. Selection SHALL NOT substitute the family of a hypothetical planner chosen by a fresh preview. If a plan attempt with worker evidence exists but its family cannot be determined, selection SHALL fail closed.

#### Scenario: Quota drift after admission
- **WHEN** a critical task's admitted planner used the anthropic family and current inventory would choose the google family for a fresh plan
- **THEN** independent review excludes anthropic and may use an eligible google reviewer

#### Scenario: Catalog or quota changes do not rebind independence
- **WHEN** inventory or live catalog availability changes after planning
- **THEN** review independence still uses the durable planner evidence rather than the family a new preview would prefer

#### Scenario: Unknown planner family fails closed
- **WHEN** independent review is required and a worker-carrying plan attempt exists without durable or inventory-resolvable family evidence
- **THEN** review selection is blocked rather than weakening independence

### Requirement: Pre-launch planner dispositions are not independence evidence
Pre-launch admission, pin-verification and launcher dispositions SHALL NOT count as planner-attempt evidence because they never carried a worker. A pin-unverified row without positive pre-effect zero-usage proof SHALL be treated conservatively as possible worker evidence because completion-time pin failures occur after launch.

#### Scenario: Pre-launch retry does not mask the actual planner
- **WHEN** a worker-carrying planner fails and a later replacement plan attempt ends in a pre-launch capacity, pin-verification or launcher disposition
- **THEN** independent review remains bound to the worker-carrying planner family rather than the never-launched replacement

#### Scenario: Only pre-launch planner rows mean no family exclusion
- **WHEN** every recorded plan attempt ended before any worker launched
- **THEN** independent review or escalation treats the task as having no historical planner family rather than fabricating an exclusion

#### Scenario: Ambiguous pin-unverified evidence fails closed
- **WHEN** a plan attempt is pin-unverified without positive pre-effect zero-usage proof
- **THEN** independent review or escalation treats it as possible worker evidence rather than dropping the planner-family constraint

#### Scenario: No planner attempt means no family exclusion
- **WHEN** independent review or escalation is requested before any planner attempt exists
- **THEN** selection does not exclude the family a hypothetical fresh preview planner would have chosen
