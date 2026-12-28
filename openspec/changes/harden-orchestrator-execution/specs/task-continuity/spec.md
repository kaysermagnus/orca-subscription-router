## ADDED Requirements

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

#### Scenario: String failures and structured findings both propagate
- **WHEN** a failed artifact represents failures as strings and findings with title, path, line, content and recommendation fields
- **THEN** downstream correction evidence preserves those fields faithfully enough for the worker to reproduce each interleaving without manual messaging


### Requirement: Structured decisions are compacted without loss of operative content
When worker artifacts represent decisions as structured objects, downstream
briefs SHALL carry the topic plus the operative decision or recommendation.
Bulky supporting details and evidence annotations MAY be omitted from the
brief as supporting material rather than decision content. Objects without an
identifiable topic or operative decision SHALL fall back to faithful string
evidence rather than being dropped.

#### Scenario: Research and planning decisions fit correction briefs
- **WHEN** research and planning artifacts carry detailed structured decisions and a later correction requires detailed failed-review findings
- **THEN** the correction brief carries the operative decisions and findings within budget instead of either dropping findings or copying verbose Python object representations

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
