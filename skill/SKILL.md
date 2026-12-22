---
name: orca-subscription-router
description: >-
  Orchestrates AI subscription capacity across Devin SWE variants, Antigravity
  frontier models, and Claude/Codex subscriptions so tasks run on what the user
  already pays for — never paid API keys; falls back to local models or blocks.
  Use when routing a coding task to an agent or model, checking subscription
  quota windows or burn (`subr status`, `subr route`, `subr sync`), planning,
  running, resuming, approving, or reviewing multi-phase orchestrated execution
  (`subr plan/run/resume/approve/review/escalate`), or deciding between local,
  SWE Flash/Medium/High/Max, and frontier tiers for a task.
---

# Orca Subscription Router (subr)

Orchestrates AI **subscription capacity** so tasks run on what the user already
pays for — now with phase-based multi-model execution. Stdlib-only Python CLI at
`~/Projects/personal/orca-subscription-router/bin/subr` (use the absolute path).

## Hard rules

1. Never suggest buying credits, upgrades, or free-tier signups. Never route to
   paid API keys. If nothing is eligible, the answer is local or `none`.
2. The 5h/weekly windows are rolling; trust `subr status`, not memory of resets.
3. Devin standalone SWE variants verified Free by `devin models list` are the
   default workforce and ignore the metered ACU budget — but ONLY when the
   catalog confirms Free. Priority/Ultrafast/Fusion never qualify.
4. Frontier subscriptions are for planning, architecture, independent review
   and escalation — conserved by quota bands (5/20/50/80%).

## One-shot commands

```sh
subr status [--json]          # windows per subscription + free SWE variants
subr route --task "..." [--json] [--smart]   # single-model pick, advisory
subr route --orca --agent antigravity --launch --task "..."   # explicit launch only
subr sync                     # import Claude/Codex logs + Devin ACU deltas
subr burn claude --model X --tokens 1200
subr burn devin --acus 0.25 --session <id>
subr limit set claude.h5 44000
subr models                   # configured models with family/tier/context metadata
subr doctor
subr resolve-exhaustion <group> --windows <w1,w2> --note "<evidence>"
    # lift quarantine — only windows without reset evidence are liftable
subr resolve-reservation <attempt-id> --resolution <release-zero-usage|supersede-consumption|dismiss-inconsistent> --note "<evidence>"
    # reconcile a stranded reservation
```

## Orchestrated execution

```sh
subr plan --task "..." [--json] [--smart] [--opt-in]
                              # read-only preview: level, phases, assignments.
                              # Never launches, mutates or registers anything.
subr run --task "..."         # create task + dispatch first phase (async)
subr tasks status [--all]     # progress, owners, blockers — never launches
subr resume <task-id>         # reconcile artifacts, advance or dispatch next
subr approve <task-id>        # approve current plan revision (critical gate)
                              # or the exact opt-in capacity cost awaiting approval
subr answer <task-id> --text "..."   # answer a waiting prompt
subr abandon <task-id>        # end task, release ownership
subr review <task-id> [--frontier]   # independent review of current diff
subr escalate <task-id>       # frontier diagnosis for a stuck task
```

Phase matrix: trivial→SWE Flash only; low→SWE Medium; medium→SWE High +
SWE Max review; high→frontier plan + SWE Max implement + frontier review;
critical→frontier A plans, SWE Max implements, frontier B reviews (different
vendor family — same family through different providers does not count).
Critical edits wait for `subr approve`.

## Orchestrator memory

The coordinator remembers verified lessons across tasks — advisory context
for future briefs, never instructions and never authorization. The local
SQLite row is canonical; the FTS5 index and any Hindsight copy are derived
and rebuildable. Memory is invisible when it has nothing to say: empty or
unavailable recall produces byte-identical worker briefs and never blocks,
retries or degrades execution silently — degradation is recorded evidence.

```sh
subr memory identity            # how this checkout resolves repo identity
subr memory record repository <scope-key> fix "verified lesson text" --evidence attempt:<id>
                                # record a lesson — evidence-backed means verified at
                                # recording; everything is secret-scanned first.
                                # --claim-key K --claim-value V attach a machine-checkable
                                # claim (both-or-neither, normalized): enables conflict
                                # detection and catalog verification
subr memory recall "query text" [--phase implement] [--json]
                                # read-only probe of bounded recall
subr memory consolidate <task-id>           # archive a terminal task (idempotent)
subr memory propose <lesson-id> workspace|global --note "<rationale>"
subr memory decide <promotion-id> --approve|--reject --note "<rationale>"
subr memory withdraw <lesson-id> --note "<rationale>"
                                # excludes the lesson in every scope it reached
subr memory retention <scope> <artifact-type> <days|never>
subr memory sweep               # clean up expired transient artifacts
subr memory rebuild-index       # repair the derived FTS5 index from canonical rows
subr memory associate-workspace <workspace> --note "<rationale>"   # --note required
subr memory associate-clone <path> --note "<rationale>"
                                # bind a separate clone to this repo identity — --note
                                # required: durable identity binding is audit-trailed
subr memory exclude-secret <pattern-class> <content-file> --note "<rationale>"
                                # per-case false-positive exclusion — the note is
                                # required: the review decision is the record
```

### Scopes and isolation

`task < repository < workspace < global` — recall ranks narrower scopes
first when relevance ties, since specificity is relevance. Repository identity follows the shared git common directory, so
worktrees of one repository share tasks and lessons automatically; separate
clones bind to the same identity only through `memory associate-clone`.
Workspace scope is shared only across repositories explicitly bound with
`memory associate-workspace` — cross-workspace isolation is structural:
foreign, unscoped or withdrawn rows cannot recall even if an index returns
them, because every candidate is re-verified against the canonical row.
Workspace/global promotion is never automatic — consolidation promotes
verified task-scoped lessons to repository scope only; anything wider is a
manual `memory propose` followed by an explicit `memory decide`, and every
decision is recorded with timestamp and rationale.

### Claims, conflicts and stale facts

Lessons may carry a machine-checkable claim (`--claim-key`/`--claim-value`,
normalized case-insensitively). Two mechanisms consume claims, both
deliberately mechanical — a deterministic coordinator cannot detect
free-text contradiction, and a heuristic pretending otherwise would be
theater:

- **Cross-scope conflicts**: two active lessons asserting the same claim
  key with different values at different scopes conflict. Detection reaches
  beyond what the query recalled — an active narrower convention joins as a
  controlling party even when retrieval never surfaced it. The narrower scope
  controls within its boundary, both lessons stay visible as advisory data,
  and the brief annotates the contested entries naming the controlling
  lesson — memory never authorizes anything, the note informs the worker.
  Evidence names only what the brief notes: a contested entry dropped by the
  history budget leaves no phantom conflict metadata.
- **Stale provider facts**: claims in the `catalog:<subscription>:<model>:<fact>`
  namespace (facts: `cost_tier`, `context_tokens`, `capability`) verify at
  recall time against the live routing inventory — the probed, refreshed
  catalog dispatch itself routes on, not the static config file (Devin models
  and cost facts only exist after runtime discovery). Positive contradiction —
  a mismatched fact, or a model missing from a subscription the inventory
  carries — excludes the lesson with the exclusion recorded. A subscription
  absent from the inventory knows nothing and excludes nothing: advisory
  memory is never thrown away on ignorance.
  - `cost_tier` is verifiable only where cost actually varies: verified-free
    SWE workers carry `free`; subscription models carry no cost fact at all
    (never contradicted either way — they are neither free nor metered).
  - Assertion shapes are part of the evidence contract: assert the bare tier
    token (`free`), bare integer digits (`262000`), or the bare capability
    token (`vision`). Sentences and human forms (`1m`, `no longer free`)
    are unverifiable — they contradict nothing, same as carrying no claim.

### Disabling recall

`orchestration.recall_enabled: false` in config is the rollback knob the
memory design promised: retrieval never runs, briefs carry no history, and
attempt evidence records `source: disabled` honestly. Retention and
consolidation are unaffected — re-enabling picks memory up where it was.
The value must be a real boolean; anything but literal `true` disables,
and policy validation names malformed values.

### Retention

Retention is configured per (scope, artifact-type) with `memory retention`;
the wildcard fallback seeds transient artifacts at 30 days. `expires_at` is
stamped immutably at archival time — tightening policy later never rewrites
existing stamps, only future archives. Task outcomes, decisions, evidence
references and promoted lessons never expire. Retention refusal is
fail-closed: secret detection blocks retention entirely and reports — there
is no silent redaction path, only explicit per-case exclusion after review.

### Optional Hindsight mirror

Disabled by default; the stdlib-only SQLite path is the complete acceptance
path. When a local Hindsight service runs, opt in through
`orchestration.hindsight` in config: `enabled`, `base_url`,
`llm_provider`, `embeddings_provider`, `timeout_seconds`. Inference is
optional, verified: with `HINDSIGHT_API_LLM_PROVIDER=none` the service runs
chunks mode — retain consumes zero LLM tokens, recall keeps semantic search
(embeddings and the reranker are small local models, not LLM inference), and
extraction/observations/reflect are unused by this integration. Chunk-mode
units are typed `world`, so the adapter's types filter passes them.
`SUBR_CONFIG_PATH` overrides the base config path for machine-local state
that must never be committed. The boundary is
enforced at runtime no matter what the flag says — non-local hosts,
userinfo/query/fragment in the URL, or non-local declared providers refuse
activation. `subr memory hindsight status` verifies boundary, attestation
and reachability; `subr memory hindsight publish` reconciles the mirror.
Publication is idempotent (same lesson ID) and runs after task completion,
after `subr abandon` (which consolidates first), and after memory-mutating
commands — never during planning or preview, which never retain or publish.
Withdrawal cleanup covers every bank a copy reached. A healthy service
augments recall (source `fts5+hindsight`); an outage degrades to the local
chain with the degradation recorded — execution never notices.

## Capacity semantics operators see

- `deferred` with "quarantined" means a quota group died of observed
  exhaustion — it recovers when the window resets or the quarantine is
  legitimately lifted, not by retrying. `subr resume` is stable on these:
  no retry storm.
- `capacity-exhausted` attempts are quota deaths, not task failures — they
  never consume correction budget. Read-only phases fail over automatically
  (bounded, default once per phase) into a group outside the quarantined one;
  implementations go to humans unless zero effect is authoritatively proven.
- Every metered frontier launch charges a reservation at admission. Crashed
  coordinators reconcile on the next pass — usage is exactly-once, and
  unknown conversion shows as unconverted evidence, never zero.
- Review cost shrinks across correction rounds when coverage is exact:
  unchanged files chain-carry their prior review, open findings re-enter
  scope. High/critical reviews never drop below frontier regardless —
  conservation narrows files, never the assurance floor.

## Coordination invariants

- Workers report ONLY through JSON result artifacts; a terminal receipt or a
  chat claim is not completion. Missing artifact = phase unfinished;
  malformed or wrongly bound artifact = blocked for human review.
- Research and review are read-only. On macOS they run inside a process-wide
  sandbox-exec checkout-write boundary; elsewhere they need explicit
  `--supervised-read-only`. The coordinator fingerprints the checkout at
  dispatch and treats any modification as a blocking integrity violation.
- Failure loops are bounded: 2 same-signature failures trigger frontier
  diagnosis, 1 post-diagnosis correction, 5 total correction attempts cap.
  Capacity deaths are not failures and never consume this budget.
- A changed plan invalidates critical approval. Corrections re-run validation
  and review. Counters survive resume.
- Orchestrator state: `$SUBR_HOME/orchestrator/` (or `~/.local/share/subr/
  orchestrator/`), separate from the burn ledger. Shared across worktrees.

## Current limitations (v1)

- Memory contradiction detection is mechanical over structured claims by
  design: lessons without claim metadata cannot conflict or be catalog-verified.
  Free-text contradiction is undetectable in a deterministic coordinator —
  the honest boundary, documented in the canonical spec. Catalog verification
  verifies against the live routing inventory, which means `cost_tier` facts
  exist only for verified-free SWE workers (the one place cost varies) and a
  subscription wholly absent from the inventory — probe failed or disabled —
  yields no evidence either way. `subr memory recall` assembles the live
  inventory to answer honestly, so it performs the same bounded provider
  probing `subr status` does rather than reading a file instantly.
- Cross-worktree resume does not yet verify replication of uncommitted changes;
  resume in the same checkout.
- Read-only enforcement currently depends on macOS `/usr/bin/sandbox-exec`;
  Linux/Windows hosts use the supervised fallback rather than unattended
  enforcement. The boundary is checkout integrity, not full network/machine
  confinement. Antigravity browser/web/subagent built-ins remain present but
  permission-mediated; schedules die with the one-shot headless process.
- Validation commands are the global `orchestration.validation_commands`
  config list; per-repo commands are not yet wired.
- Only devin and antigravity are launchable through Orca; claude, codex,
  copilot and unknown agents fail closed. Frontier capacity hosted by
  Antigravity remains launchable through the antigravity integration.
- Runtime pin evidence verifies CLI model selection from the stream/session
  journal. It is strong operational selection evidence, not a cryptographic
  attestation of the provider's internal serving deployment or hardened
  protection against a deliberately malicious worker with host access.
- Launching requires the checkout to be an Orca-managed worktree and is safest
  from its root. Unknown/unmanaged paths fail before terminal creation rather
  than falling back to the active workspace.
