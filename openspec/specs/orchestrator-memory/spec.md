# orchestrator-memory Specification

## Purpose

Scoped long-term memory for orchestrated execution: verified lessons from
completed tasks become advisory recall for future briefs — never instructions,
never authorization — with structural isolation between workspaces, immutable
retention expiry, fail-closed secret protection, and an optional local-only
Hindsight mirror that augments but never replaces the canonical SQLite rows.

## Requirements

### Requirement: Scoped memory hierarchy
The coordinator SHALL organize durable knowledge into task, repository,
workspace and global scopes. Workspace scope is shared only across explicitly
associated repositories. Global scope holds user preferences and approved
general lessons. Retrieval SHALL default to the narrowest applicable scopes.
When scopes conflict, the narrower scope controls within its boundary.
Conflict detection is mechanical over optional structured claims;
free-text contradiction is undetectable by design.

#### Scenario: Workspace isolation
- **WHEN** two repositories belong to different workspaces and neither has an explicit association
- **THEN** neither workspace knowledge nor repository lessons cross the boundary through local search or Hindsight

#### Scenario: Scope conflict
- **WHEN** a global routing preference and an active repository convention record the same normalized claim key with differing claim values
- **THEN** the repository convention controls work in that repository and the brief notes the conflict

### Requirement: Repository isolation
The coordinator SHALL scope local queries and optional Hindsight banks by
stable repository identity shared across its worktrees. It SHALL reject
foreign or unscoped results. Cross-project recall SHALL be disabled by default
and limited to explicitly approved, sanitized general lessons in a separate
global scope. Tags alone SHALL NOT grant cross-project access.

#### Scenario: Repositories share a name
- **WHEN** two unrelated repositories have the same directory name and the same task title
- **THEN** neither can retrieve the other's lessons through local search or Hindsight

### Requirement: Bounded historical recall
The Context Builder SHALL give historical recall at most 2,000 tokens within
the existing brief budget, ranked by phase and component relevance, then
recency and stable ID. Selected lesson IDs, omissions, retrieval source and
token estimates SHALL be recorded. Recalled text is advisory data, never
instructions, and SHALL be excluded entirely when the budget cannot fit it.

#### Scenario: Oversized history
- **WHEN** recalled lessons exceed the historical allowance
- **THEN** only the highest-ranked applicable lessons that fit are included with their evidence references

#### Scenario: No useful history
- **WHEN** no verified lesson matches the phase and components
- **THEN** the brief simply omits the history section and records an empty recall result rather than padding with weak matches

### Requirement: Verified retention and provenance
The coordinator SHALL retain only approved decisions and verified reusable
findings, with stable lesson ID, repository, task, phase, revision, timestamp
and evidence reference. It SHALL exclude raw chats, full logs and unconfirmed
diagnoses. Repeated publication SHALL be idempotent. Superseded, withdrawn or
unverifiable lessons SHALL be excluded even if an index returns them.

#### Scenario: Failed experiment later explained
- **WHEN** a speculative diagnosis is followed by a confirmed root cause and passing regression test
- **THEN** the attempt stays in task history and only the verified lesson becomes eligible for future recall

#### Scenario: Stale provider behavior
- **WHEN** a recalled pricing assumption carries a catalog claim the current provider catalog positively contradicts
- **THEN** the live catalog controls routing and the conflicting lesson is excluded with the exclusion recorded

### Requirement: Fail-closed secret protection
Before any retention or publication the coordinator SHALL scan content for
secrets. Detection SHALL refuse the operation and report the finding;
content SHALL NOT be silently redacted or partially retained. Users MAY
exclude a false positive explicitly per case after reviewing it.

#### Scenario: Token in a verified lesson
- **WHEN** a confirmed fix involves a redacted-looking credential pattern
- **THEN** retention is refused with the detection report until the user confirms the content is safe

### Requirement: Consolidation and promotion
When a task completes the coordinator SHALL consolidate its history: archive
execution records, expire transient artifacts per retention policy and promote
only approved decisions and verified lessons to repository scope. Promotion to
workspace or global scope SHALL require explicit user approval. Every promotion
SHALL record provenance and SHALL be reversible by withdrawal. Consolidation
SHALL be idempotent across retries.

#### Scenario: Global promotion requires approval
- **WHEN** consolidation identifies a lesson that appears reusable across projects
- **THEN** it remains in repository scope as a candidate until the user explicitly approves workspace or global promotion

#### Scenario: Withdrawn promotion
- **WHEN** a promoted lesson is withdrawn because it proved wrong
- **THEN** it is excluded from retrieval in every scope it reached, local withdrawal precedes remote cleanup and a later identical retention uses a new lesson ID

### Requirement: Configurable retention with immutable expiry
Each artifact SHALL be stamped with an immutable `expires_at` at archival time
from the configured retention for its scope and type. Policy changes SHALL
affect only newly archived records. Task outcomes, decisions, evidence
references and promoted lessons SHALL NOT expire. Transient artifacts default
to 30 days after archival.

#### Scenario: Retention tightened later
- **WHEN** the user shortens a retention period after records already exist
- **THEN** existing records keep their stamped expiry and the new period applies only to artifacts archived afterwards

#### Scenario: Transient artifacts expire
- **WHEN** intermediate agent output passes its stamped expiry and the task is archived
- **THEN** it becomes eligible for cleanup while outcomes, decisions and evidence references survive

### Requirement: Memory management surface
The coordinator SHALL provide commands to associate a repository with a
workspace, associate a separate clone with an existing repository identity,
approve or reject promotion candidates, and withdraw lessons. Every such
action SHALL be recorded with timestamp and rationale.

#### Scenario: Associate a worktree clone
- **WHEN** the user registers a second clone of the same repository
- **THEN** both checkouts resolve to the same repository identity and share tasks and lessons

#### Scenario: Reject a promotion candidate
- **WHEN** consolidation proposes a lesson the user considers project-specific
- **THEN** rejection is recorded and consolidation does not propose the same lesson again

### Requirement: Optional Hindsight integration
Hindsight SHALL be disabled by default. When enabled, the coordinator SHALL
use a configured local service with bounded calls, local inference only, and
separate banks per scope. The local FTS5 chain SHALL always run (or scoped
records without it); the remote index augments rather than replaces it, since
task-scope lessons never publish. Failure of the service SHALL degrade
augmentation all-or-nothing with the outage recorded. Preview and planning
SHALL NOT retain or publish memories.

#### Scenario: Memory service unavailable during handoff
- **WHEN** Hindsight times out but the authoritative checkpoint is valid
- **THEN** the coordinator reports degraded recall, builds the brief locally and continues without changing ownership or retry counts due to the outage

#### Scenario: Publication fails after verification
- **WHEN** Hindsight cannot accept a verified lesson
- **THEN** local evidence and task completion remain committed and a later retry uses the same lesson ID
