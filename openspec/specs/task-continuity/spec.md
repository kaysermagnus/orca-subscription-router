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

### Requirement: Correction findings are required brief evidence
When a failed implementation, correction, review or diagnosis attempt is the
reason a mutable correction-oriented phase is dispatched, its failure and
finding content SHALL be required brief evidence. The coordinator SHALL NOT
drop that evidence as an optional budget casualty. If required evidence does
not fit the configured or model-imposed budget, dispatch SHALL block before
launch with a size explanation or reselect an eligible larger-context model.

#### Scenario: Correction brief cannot omit review findings
- **WHEN** a review artifact requests changes with structured blocking findings and the accumulated brief is large
- **THEN** the correction brief either contains the finding details in full or no correction worker launches

#### Scenario: Brief overflow is recoverable
- **WHEN** mandatory correction evidence cannot fit the current brief or model capacity
- **THEN** no worker launches, the task enters a recoverable deferred state with a size explanation, and a later resume can dispatch after the operator increases capacity or reduces required context

#### Scenario: String failures and structured findings both propagate
- **WHEN** a failed artifact represents failures as strings and findings with title, path, line, content and recommendation fields
- **THEN** downstream correction evidence preserves those fields faithfully enough for the worker to reproduce each interleaving without manual messaging

### Requirement: Review inspection constraints are phase accurate
Review-worker instructions SHALL distinguish the current review phase's
read-only checkout enforcement from historical constraints quoted as evidence
for earlier phases. When no file-reading tool is available, read-only shell
inspection of the checkout and coordinator-protected inputs SHALL remain
permitted; creating, modifying or deleting files remains forbidden.

#### Scenario: Historical research constraint does not blind review
- **WHEN** a review brief quotes an earlier research-phase constraint against shell or mutation and the review worker lacks a file-reading tool
- **THEN** the worker instructions explicitly permit read-only shell inspection while continuing to forbid checkout writes

### Requirement: Validation command configuration is explicit and strict
The orchestration configuration SHALL declare `validation_commands` as a list
of non-empty strings. Machine-local overlays MAY replace that list. Malformed
values SHALL be configuration errors before dispatch, and shall never be
coerced into accidental shell commands.

#### Scenario: Overlay replaces validation commands
- **WHEN** the base configuration declares an empty validation command list and the machine overlay supplies repository-appropriate commands
- **THEN** the loaded policy carries exactly the overlay commands

#### Scenario: Malformed validation commands fail closed
- **WHEN** validation commands are a string, contain empty entries, or contain non-string entries
- **THEN** inventory/policy assembly reports a configuration problem and no worker is dispatched

### Requirement: Review diffs survive committing workers
When implementation or correction workers commit, the review diff SHALL be
computed against the task's earliest recorded checkout head rather than the
current HEAD. It SHALL cover net tracked changes plus meaningful untracked
files, so a clean implementation head still has the committed work as its
exact review target. Evidence without a usable base MAY retain HEAD-relative
behavior.

#### Scenario: Committed implementation reaches review
- **WHEN** an implementation worker commits its changes and leaves the checkout clean
- **THEN** the review brief contains the net diff from the task's initial head and the review scope includes the committed files

#### Scenario: Mixed committed and uncommitted work reaches review
- **WHEN** a worker has both committed task changes and uncommitted tracked or untracked edits
- **THEN** the review diff represents the net result of both against the task base without requiring the reviewer to reconstruct git history

### Requirement: Reconcile-only resume
`subr resume` SHALL provide an explicit reconcile-only mode. In that mode the
coordinator MAY validate and reconcile a pending result artifact in the exact
checkout bound at dispatch, but SHALL NOT run validation commands and SHALL
NOT dispatch the next phase in that checkout. A later ordinary resume in the
intended implementation checkout performs validation or dispatch according to
the reconciled state.

#### Scenario: Review worktree reconciliation does not launch correction there
- **WHEN** a read-only review was dispatched in a patched review worktree and its artifact is reconciled with reconcile-only mode
- **THEN** the correction or validation phase is not launched in that worktree

#### Scenario: Implementation checkout resume continues after reconciliation
- **WHEN** reconcile-only mode has advanced the task and the operator later resumes ordinarily from the implementation checkout
- **THEN** validation or the next mutable phase runs there using the normal fail-closed evidence rules

### Requirement: Return phase does not outlive superseding transitions
A transition into an active correction phase or a terminal-failure blocking
state SHALL clear any stale return-phase binding that no longer describes the
operator action required. Operator zero-effect reactivation after terminal
failure SHALL NOT be refused merely because such stale state was present.

#### Scenario: Correction terminal failure remains reactivatable
- **WHEN** a correction worker dies before effect after the task entered correction from review
- **THEN** the operator can reactivate correction through the normal explicit zero-effect path rather than hand-editing state

### Requirement: Correction-cap continuation replays evidence, not phases
At the correction cap, ordinary resume SHALL NOT blindly redispatch the capped
phase. Explicit operator continuation SHALL record a rationale, validate the
exact capped failure artifact, reconcile it under current policy exactly once,
and dispatch the resulting correction or diagnosis phase.

#### Scenario: Plain resume does not repeat the capped review
- **WHEN** a review failure causes the correction cap and the task waits for a human decision
- **THEN** ordinary resume holds with instructions for explicit continuation instead of launching another review of unchanged code

#### Scenario: Operator continuation preserves accounting
- **WHEN** the operator raises the cap and invokes continuation with a rationale
- **THEN** the decision is recorded, the exact capped artifact is revalidated and reconciled once, and correction bookkeeping advances through the ordinary state machine

### Requirement: Devin runtime version preflight
Before any Devin worker launch, the coordinator SHALL verify that the Devin
CLI and the running Devin daemon report consistent versions. A mismatch, a
stopped or unreachable daemon, or unparsable version evidence SHALL block the
launch pre-dispatch with operator-actionable detail. A preflight failure SHALL
NOT count as a worker attempt, SHALL NOT charge capacity reservations, and
SHALL NOT create any worker process or terminal.

#### Scenario: Version mismatch blocks pre-launch
- **WHEN** the Devin CLI reports version 3000.18.13 but the running daemon reports 3000.18.2
- **THEN** no worker is launched, the failure detail names the mismatch and the operator remedy, and no capacity reservation is charged

#### Scenario: Daemon inspection failure fails closed
- **WHEN** daemon status evidence cannot be obtained or parsed at launch time
- **THEN** the launch is refused pre-dispatch rather than risking a blocking update modal inside the worker session

#### Scenario: Matching versions proceed
- **WHEN** the CLI and daemon versions match
- **THEN** launch proceeds and the preflight evidence is recorded in the launch verification chain

### Requirement: Operator acceptance of verdict-contradictory artifacts
The human checkpoint MAY reinterpret a purely verdict-contradictory invalid
artifact as a failure outcome. Acceptance SHALL require a recorded rationale,
SHALL be recorded with actor="user", and SHALL bind the sha256 of the exact
bytes inspected. Validation SHALL NOT be weakened, identity or shape problems
SHALL never be acceptable, the original file SHALL remain unmodified, and
bookkeeping SHALL follow the ordinary failure reconcile path.

#### Scenario: Accepted content reaches correction briefs
- **WHEN** an invalid review artifact carrying blocking findings is operator-accepted with rationale and a correction worker is dispatched
- **THEN** the correction brief contains the finding content through the normal evidence chain with no manual messaging

#### Scenario: Unaccepted invalid content never flows
- **WHEN** an invalid artifact carries no operator acceptance
- **THEN** downstream briefs exclude its content exactly as before

#### Scenario: Stale acceptance never flows modified bytes
- **WHEN** the artifact file differs from the sha256 recorded at acceptance time
- **THEN** the accepted content no longer feeds downstream evidence

#### Scenario: Identity problems are not acceptable
- **WHEN** an invalid artifact has task, attempt, phase or role binding problems rather than a pure verdict contradiction
- **THEN** operator acceptance is refused because there is no trustworthy content to reinterpret

### Requirement: Plain-string finding evidence
When a failed artifact represents findings as plain strings, downstream correction evidence SHALL preserve their text as advisory evidence. Plain strings SHALL NOT become blocking findings merely because they are preserved.

#### Scenario: Diagnosis string reaches correction
- **WHEN** a failed diagnosis or review artifact carries a plain-string finding and correction is dispatched
- **THEN** the correction brief includes that finding text

#### Scenario: String shape does not escalate severity
- **WHEN** an artifact carries a plain-string finding without structured blocking metadata
- **THEN** the coordinator does not treat the string alone as a blocking finding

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

### Requirement: Initial research and planning repair routing
Before the first successful plan revision, failure of initial research or planning SHALL re-enter the phase whose completion evidence is missing rather than routing through post-implementation correction. Failure of pre-plan diagnosis or legacy pre-plan correction SHALL also re-enter that missing research or planning phase. Failed status, failed validation checks, and blocking findings all count as failure evidence.

#### Scenario: Failed initial critical plan can be repaired
- **WHEN** a critical initial planning attempt fails before any plan revision and no implementation attempt exists
- **THEN** the coordinator may dispatch another planning attempt carrying the failure evidence without waiting for approval of a nonexistent plan revision

#### Scenario: Blocking planning findings re-enter planning
- **WHEN** a failed initial planning artifact carries blocking findings before any plan revision
- **THEN** the coordinator re-enters planning with that failure evidence rather than dispatching post-implementation correction

#### Scenario: Failed pre-plan diagnosis re-enters missing pre-implementation work
- **WHEN** diagnosis fails before any plan revision
- **THEN** the coordinator re-enters the first unproven research or planning phase rather than dispatching a mutable correction worker or waiting for approval of a nonexistent plan

#### Scenario: Failed legacy pre-plan correction re-enters missing pre-implementation work
- **WHEN** a legacy correction fails before any plan revision
- **THEN** the coordinator re-enters the first unproven research or planning phase rather than treating the failed correction as post-implementation repair evidence

#### Scenario: Pre-implementation correction cannot skip planning
- **WHEN** a legacy correction completes while no plan revision exists for a task whose level requires planning
- **THEN** the task re-enters the first unproven research or planning phase rather than advancing directly to validation or review

#### Scenario: Operator recovery continues re-entered work
- **WHEN** operator recovery reconciliation re-enters an active research or planning phase
- **THEN** the operator recovery command attempts to dispatch that phase rather than silently leaving it idle

### Requirement: Initial planning correction approval boundary
Pre-implementation repair SHALL NOT be blocked solely because plan approval is absent when no implementation, validation, review, or completed prior correction cycle exists. Implementation, and correction after a plan revision or implementation attempt, SHALL remain approval-gated.

#### Scenario: Repaired plan still gates implementation
- **WHEN** the replacement planning attempt succeeds and produces the first plan revision
- **THEN** implementation waits for approval of that plan revision before any implementation worker dispatches

#### Scenario: Post-planning evidence fails closed
- **WHEN** a critical task has no plan revision but durable evidence shows an implementation, validation, review, or completed prior correction cycle exists
- **THEN** correction remains approval-gated rather than inferring initial-planning status

#### Scenario: Post-plan correction remains gated
- **WHEN** a critical plan revision exists and its approval is absent or stale
- **THEN** implementation and correction edits wait for approval of the current plan revision
