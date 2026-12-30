# Spec Delta

## ADDED Requirements

### Requirement: Historical planner family binding
For an existing task, independence-constrained review and escalation SHALL derive the planner family from durable evidence for the planner attempt whose artifact feeds the pipeline, preferring the latest successful plan attempt and otherwise using the latest plan attempt. Selection SHALL NOT substitute the family of a hypothetical planner chosen by a fresh preview. If a plan attempt exists but its family cannot be determined, selection SHALL fail closed.

#### Scenario: Quota drift after admission
- **WHEN** a critical task's admitted planner used the anthropic family and current inventory would choose the google family for a fresh plan
- **THEN** independent review excludes anthropic and may use an eligible google reviewer

#### Scenario: Catalog or quota changes do not rebind independence
- **WHEN** inventory or live catalog availability changes after planning
- **THEN** review independence still uses the durable planner evidence rather than the family a new preview would prefer

#### Scenario: Unknown planner family fails closed
- **WHEN** independent review is required and a plan attempt exists without durable or inventory-resolvable family evidence
- **THEN** review selection is blocked rather than weakening independence

#### Scenario: No planner attempt means no family exclusion
- **WHEN** independent review or escalation is requested before any planner attempt exists
- **THEN** selection does not exclude the family a hypothetical fresh preview planner would have chosen
