# Spec Delta

## ADDED Requirements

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
