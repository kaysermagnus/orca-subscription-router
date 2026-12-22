# task-continuity Specification

## Purpose

Durable, resumable task execution: tasks survive coordinator restarts through
verified checkpoints, workers report only through bound result artifacts,
read-only phases are enforced rather than trusted, launches carry pinned-model
evidence, and failure loops converge through bounded diagnosis and correction
rather than retrying forever.

## Requirements

### Requirement: Durable task ownership and handoff
`subr run --task TEXT` SHALL create a stable task ID and record the original
request, constraints, acceptance criteria, repository identity, base revision,
working revision, phase, owner and next action in shared local state.
`subr tasks status` SHALL report progress and blockers without launching work.
Only one agent SHALL own edits to a task checkout at a time.

#### Scenario: Concurrent ownership
- **WHEN** another worker already owns the checkout
- **THEN** the coordinator reports the existing owner and refuses a second writer

### Requirement: Verified checkpoint
Before transferring ownership, the coordinator SHALL preserve outstanding
changes, decisions and rationale, rejected attempts, validation evidence and
the next step. The new owner SHALL verify the checkout against that checkpoint
before writing. Handoffs SHALL use phase-specific artifacts rather than raw
conversations. A terminal creation receipt alone SHALL NOT count as completion.

#### Scenario: Exhaustion during implementation
- **WHEN** the worker stops with uncommitted edits and a failing test
- **THEN** the coordinator preserves both, confirms the old writer has stopped and gives the next worker the exact failed check and remaining work

#### Scenario: Resume after interruption
- **WHEN** `subr resume ID` finds a live owner, ambiguous launch receipt or mismatched revision
- **THEN** it reports the conflict without dispatching duplicate work or overwriting edits

#### Scenario: Clean recovery
- **WHEN** the checkpoint matches and the prior writer has stopped
- **THEN** resume rechecks capacity and continues at the first unfinished phase, preserving accepted decisions

### Requirement: Checkpoint fidelity
Checkout fingerprints SHALL exclude gitignored and ephemeral files such as
build outputs and caches, so running validation does not falsely invalidate a
checkpoint. Resuming from a different worktree SHALL proceed only when the
recorded uncommitted changes are absent or replicated there; otherwise the
coordinator blocks until the user reconciles. The coordinator SHALL never
commit, stash, reset or overwrite user work.

#### Scenario: Test run after checkpoint
- **WHEN** validation produces cache and coverage artifacts inside the checkout
- **THEN** the checkpoint still verifies because those ignored paths are excluded from the fingerprint

#### Scenario: Dirty original worktree
- **WHEN** the owning worktree has uncommitted edits and the user resumes from a clean clone
- **THEN** the coordinator reports the missing changes and blocks instead of restarting implementation from the base revision

### Requirement: Validation, escalation and completion
The coordinator SHALL pause for user input on ambiguous acceptance criteria
or material plan deviations. Critical changes SHALL require explicit plan
approval before edits. A changed plan invalidates that approval.
The coordinator SHALL record each check, revision, result and failure signature.

#### Scenario: Changed critical plan
- **WHEN** a critical plan changes after approval
- **THEN** further edits wait for approval of the revised plan

### Requirement: Failure signatures
A failure signature SHALL be normalized from the check name plus the failing
test or error class, never a hash of raw output that drifts with line numbers
or timestamps. An identical diff is not a distinct correction: it neither
counts as a new attempt nor resets the failure sequence.

#### Scenario: Same failure, new line numbers
- **WHEN** a test fails identically after unrelated lines shift its output
- **THEN** the signature matches the previous failure and counts toward the same sequence

#### Scenario: No-op fix
- **WHEN** a correction produces no change to the diff
- **THEN** it is rejected as a correction attempt and the failure count is unchanged

### Requirement: Bounded diagnosis
After two distinct failed corrections for the same signature by default, the
coordinator SHALL request frontier diagnosis and return actionable guidance
to the implementer. Total correction attempts per task SHALL be capped at
five by default regardless of signature changes, with at most one
post-diagnosis correction before stopping for human input. Limits SHALL be
configurable and bounded. `subr escalate ID` requests the same diagnosis
subject to routing policy. Counters survive resume.

#### Scenario: Repeated failure
- **WHEN** two different fixes leave the same test failing
- **THEN** a diagnosis includes the failure and both attempts; merely rerunning the test does not consume a correction

#### Scenario: Cap reached across signatures
- **WHEN** five correction attempts have been spent across three different failure signatures
- **THEN** the task stops for human input even though no single signature reached its own limit

### Requirement: Revision-bound completion
`subr review ID` SHALL request independent review of the current diff against
the original criteria, plan and test results. Blocking findings SHALL return
to correction. Completion SHALL require all mandatory checks and reviews to
pass on the latest revision with no unresolved blockers.

#### Scenario: Review invalidated by a fix
- **WHEN** a correction changes a previously reviewed diff
- **THEN** validation and required review run again before completion

#### Scenario: Missing evidence
- **WHEN** a worker reports success but a mandatory check has no result
- **THEN** the task remains incomplete and status identifies the missing check

### Requirement: Task-scoped context briefs
Before dispatch or handoff the coordinator SHALL assemble a brief for the
current role and revision from the checkpoint, accepted requirements, current
checkout evidence and relevant code. A reviewer's brief SHALL exclude the
implementer's self-assessment and raw chat.

#### Scenario: Implementer brief
- **WHEN** implementation begins after planning
- **THEN** the brief carries the accepted plan, relevant files, decisions, failed attempts and validation commands rather than the planner's exploration notes

#### Scenario: Independent reviewer brief
- **WHEN** a fresh reviewer is dispatched
- **THEN** its brief contains the actual diff, surrounding code, accepted criteria and check results without the implementer's own verdict

### Requirement: Brief token budget
The initial brief SHALL fit a configurable budget of 14,000 tokens or the
model input capacity after reserving output space, whichever is smaller.
Mandatory constraints SHALL NOT be truncated. Optional sections are dropped
first, bulky evidence replaced with accessible references, and omissions
reported in the brief.

#### Scenario: Required context cannot fit
- **WHEN** the mandatory brief exceeds remaining input capacity
- **THEN** the coordinator reselects an eligible larger-context model or blocks with a size explanation

### Requirement: Read-only worker enforcement
Research and review workers SHALL be read-only. A documented per-agent matrix
SHALL distinguish verified enforcement, supervised-only operation and
unsupported integrations. Unattended dispatch SHALL require verified prevention
of checkout writes while permitting the result artifact; otherwise explicit
supervision is required. Unsupported integrations SHALL NOT launch.

#### Scenario: Unsupported review integration
- **WHEN** review is assigned to an agent without a verified launch and read-only integration
- **THEN** the coordinator blocks or reselects a supported integration rather than launching it

#### Scenario: No enforcement boundary
- **WHEN** a supported agent has no verified write-enforcement boundary on the current host
- **THEN** the coordinator waits for explicit supervised-read-only approval instead of unattended dispatch

### Requirement: Repository metadata write boundary
Verified unattended checkout-write prevention SHALL cover repository metadata
as well as files in the visible worktree, including external gitdir and
git-common-dir locations used by linked worktrees.

#### Scenario: Linked worktree metadata
- **WHEN** a read-only worker runs in a linked git worktree whose gitdir or common directory is outside the visible checkout
- **THEN** verified unattended enforcement denies writes to those metadata locations as well as the visible checkout

### Requirement: Read-only checkpoint integrity
Read-only result evidence SHALL live outside the checkout. The coordinator
SHALL fingerprint the checkout at dispatch and SHALL treat a post-phase
mismatch as a blocking integrity violation. Checkout fingerprints SHALL be
repository-wide; invocation from a subdirectory SHALL be canonicalized to the
git worktree root rather than narrowing the fingerprint to that subdirectory.

#### Scenario: Read-only checkout modification
- **WHEN** a research or review artifact arrives after the checkout fingerprint changed
- **THEN** the attempt is closed as an integrity violation and the task blocks for human review

#### Scenario: Subdirectory invocation
- **WHEN** the coordinator is invoked from a subdirectory of a git worktree
- **THEN** it fingerprints and launches against the repository-wide worktree root

### Requirement: Pinned launch evidence
Before launch the coordinator SHALL verify the exact selected model against
the live integration catalog and persist pin evidence bound to the attempt,
instructions, checkout and agent. Unsupported or unverifiable integrations
SHALL fail closed and SHALL NEVER fall back to an unpinned default model.

#### Scenario: Catalog pin unavailable
- **WHEN** the exact selected model cannot be verified in the live catalog at dispatch time
- **THEN** the coordinator reselects an eligible pinned worker or defers without launching

### Requirement: Completion pin evidence
Completion SHALL require a valid result artifact bound to the task, attempt,
phase, role and launch receipt, plus runtime evidence consistent with the
pinned model and checkout. Contradictory runtime evidence SHALL block the
attempt; inconclusive evidence SHALL NOT count as verified completion.

#### Scenario: Runtime model mismatch
- **WHEN** runtime evidence reports a different model than the pinned launch model
- **THEN** the coordinator rejects completion and blocks the task for human review

#### Scenario: Pending runtime evidence
- **WHEN** a result artifact exists but runtime pin evidence has not appeared yet
- **THEN** the task remains waiting rather than completing or dispatching another worker

#### Scenario: Invalid completion evidence
- **WHEN** a result artifact is malformed, predates dispatch or is bound to the wrong attempt, phase or role
- **THEN** the task blocks for human review rather than silently retrying or dispatching another worker

### Requirement: Lost launch receipt recovery
A terminal or process creation receipt SHALL NOT count as completion. Lost or
malformed receipts SHALL be reconciled using stable host evidence and the
exact checkout binding. Zero, multiple or wrong-checkout matches SHALL remain
ambiguous. Recovery SHALL NOT start a replacement worker.

#### Scenario: Unique recovered terminal
- **WHEN** exactly one live terminal matches the stable per-attempt identity and exact checkout
- **THEN** the coordinator restores the receipt evidence and continues waiting for the result artifact

#### Scenario: Ambiguous recovered terminal
- **WHEN** no terminal or multiple terminals match the stable per-attempt identity
- **THEN** the task remains blocked for reconciliation and no duplicate worker is launched

### Requirement: User interaction surface
The coordinator SHALL provide explicit commands for every required user
action: `subr approve ID` approves the current plan revision, `subr abandon ID`
ends a task and records the outcome, and `subr answer ID` records a response
to a waiting prompt. Opting into a nearly exhausted frontier band SHALL be a
per-phase confirmation, never a standing setting.

#### Scenario: Answer while waiting
- **WHEN** a task waits for clarification and the user answers
- **THEN** the response is recorded with the revision and the task can resume without losing prior progress

#### Scenario: Abandoned task
- **WHEN** the user abandons a task mid-implementation
- **THEN** ownership is released, final state is recorded and no further dispatch occurs for that task
