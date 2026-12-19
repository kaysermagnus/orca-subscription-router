## Context

The current router ranks individual candidates. A workflow needs a policy for
each phase and proof that the last phase finished. Keep the one-shot CLI and
its ledger separate from workflow state. The existing `add-subscription-router`
change is still unarchived; these are additive capabilities, not edits to it.
Long-term cross-task memory is a separate follow-on change,
`add-orchestrator-memory`; this change builds only task-scoped context.

## Goals / Non-Goals

Make the cheapest suitable worker the default for routine work, pay attention
to risk rather than prompt length, and resume safely after interruption.
Do not infer billing from token counts, promise unlimited free throughput,
transfer private chats, or automate deployment, merge or purchase decisions.

## Decisions

1. **Classify before choosing a model.** Use the highest applicable signal:
   mechanical edit, isolated bounded behavior, module feature, cross-service
   coordination, or irreversible operation. Assess complexity and impact
   separately using the rubric in the routing spec. Default unclear scope to
   medium and surface assumptions. Reassess after read-only research.
   CodeGraph supplies call sites and impact where available; otherwise use
   repository search. Local classification supplies advice, never commands.
2. **Filter before scoring.** Phase role, permissions, context size, model
   family, tier, pricing and capacity are hard constraints. Every configured
   model declares `family`, `tier` and `max_context_tokens`; missing fields
   exclude it from roles that depend on them. Among eligible models, prefer
   the target effort and configured role preference, then conservation value,
   more headroom and stable model ID. No conversion between percentages,
   tokens and ACUs. A rolling bucket's next release is not a full reset.
   At 20-50%, required planning and review remain eligible but optional
   second opinions do not. A manual escalation is not a budget override.
3. **Conservation ordering.** Equivalent frontier candidates sort by what
   expires: fixed-window capacity (monthly quotas, provider buckets) with the
   soonest reset first, because unused quota is lost; then rolling windows by
   soonest aging-out of existing burns; unknown resets last. An idle rolling
   window has no aging burns and is fully free — it is not an unknown reset.
4. **One state root, two tenants.** `SUBR_HOME` remains the single override.
   When set, both the existing burn ledger and orchestrator state live under
   it. When unset, the ledger keeps its legacy `<repo>/.state` location
   (unchanged behavior, no data migration) and orchestrator state uses
   `~/.local/share/subr/orchestrator/`. Orchestrator state always occupies
   its own `orchestrator/` subdirectory — `orchestrator.sqlite3` plus
   `repositories/<repo-id>/tasks/<task-id>/` evidence — so the two tenants
   never share file names. Nothing existing migrates; only new state is created.
5. **Keep one durable record.** Only the coordinator writes
   `orchestrator.sqlite3`. Publish immutable evidence files before committing
   references, task version and event in one transaction. A crash may leave
   an unreferenced file, never a second authoritative manifest. Identity uses
   the Orca repository ID qualified by host, or a locally registered UUID
   bound to the shared Git common directory; a separate clone needs explicit
   association. Read-only commands never create or register identities.
6. **Checkpoint before changing writers.** Keep the worktree intact. Record
   HEAD, staged and unstaged changes and relevant untracked files in the
   checkpoint identity, excluding gitignored and ephemeral paths. Do not
   auto-commit, stash, reset or overwrite user work. If a replacement cannot
   see the same files, block until reconciled. Reviewers receive the actual
   diff and relevant source, not just a summary.
7. **Asynchronous dispatch with result contracts.** `subr run` creates the
   task, launches the first phase and returns immediately; it does not block.
   Workers write a structured result artifact (JSON at a coordinator-chosen
   path inside the task evidence directory) covering phase, status, decisions,
   rejected attempts, check results and findings. The coordinator validates
   schema, evidence references and checkout fingerprint before advancing
   state; `subr resume` and `subr tasks status` reconcile completion. A
   missing or invalid artifact means the phase is unfinished, whatever the
   worker claimed in chat.
8. **Read-only enforcement per agent.** Research and review must not write.
   Enforcement is layered: use the agent's sandbox or permission flags where
   they exist, verify the fingerprint afterwards regardless, and treat any
   unexpected modification as a blocking integrity event. Where an agent has
   no enforceable read-only mode, the phase runs supervised — the user is
   told and the launch is not unattended. The per-agent capability matrix is
   established during implementation, not assumed.
9. **Separate dispatch from completion.** Persist an attempt ID before launch,
   then record the Orca handle. Reconcile ambiguous launches before retrying.
   Devin currently needs a pinned CLI in an Orca terminal; verify the selected
   model and a usable result channel before unattended execution.

## State and recovery

`planned -> researching -> planning -> implementing -> validating -> reviewing -> complete`

Skip optional phases per policy. Approval or missing information enters
`waiting_user`; missing capacity enters `deferred`; conflicting ownership
enters `blocked`; frontier diagnosis enters `diagnosing`, then returns to
`correcting`; abandonment enters `abandoned` (terminal). Save the return
phase in each non-terminal case. A failed check or blocking review enters
`correcting`, then `validating`. Diagnose after two distinct failed fixes for
the same signature; allow one post-diagnosis correction by default, then stop
for human input if still failing. Cap total correction attempts per task at
five by default, even across different signatures. Resume never resets counters.

## Usage and performance history

Record phase outcomes, model, family, elapsed time, correction count and
observed usage with units for later analysis. Missing usage is unknown, not
zero. Automatic adjustment of routing weights is outside this change, but
family priors are inputs, not verdicts: measured outcomes annotate previews.

## Risks / Trade-offs

Provider labels and prices change. Re-probe immediately before dispatch; do
not assume an installed agent implies a selectable, included model. Live
quota snapshots are not reservations across independent tasks. Bound parallel
work to one active phase per task in the first release. Review independence
may delay critical work when only one frontier family is available.

## Migration Plan

Ship the preview first. Exercise persistent state against simulated receipts
before enabling opt-in execution. Rollback means stop new dispatch, preserve
checkpoints and continue using the existing `route` command.

## Resolved Decisions

- Quota bands (5/20/50/80%) and correction limits (2 failed fixes before
  diagnosis, 1 post-diagnosis correction, 5 total attempts) are confirmed
  defaults.
- Frontier family priors: Anthropic for planning and architecture, OpenAI for
  independent review, Google for long-context and visual work. These are
  weak configurable priors, eligible from first use — there is no cold-start
  evidence requirement, since that would deadlock mandatory roles. Recorded
  outcomes adjust preference over time. Only unconfigured or unidentified
  families are ineligible for mandatory roles.
