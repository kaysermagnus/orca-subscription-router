# orca-subscription-router (`subr`)

Subscription-aware multi-model orchestration for engineering work. Routes tasks
across the AI subscriptions you already pay for — Devin, Antigravity, Claude,
Codex, Copilot — plus local models, **without ever spending paid API credits**.
When subscriptions are exhausted, the fallback is a local model or a blocked
route, never a metered API.

## What it does

```
subr status [--json]                   # quota windows across all providers
subr sync [--json]                     # reconcile provider-reported usage
subr route --task "fix the flaky test" [--json]
                                       # single-model pick, advisory
subr plan --task "migrate the auth" [--json]
                                       # read-only multi-phase preview
subr run --task "..."                  # supervised multi-agent execution
subr tasks status [--all]              # task progress; never launches work
subr resume <task-id>                  # reconcile evidence and continue
subr resume <task-id> --reconcile-only # reconcile here; never dispatch here
subr approve <task-id>                 # plan approval; exact capacity cost too
subr answer <task-id> --text "..."     # answer a waiting operator prompt
subr review <task-id> [--frontier]     # independent review of current diff
subr escalate <task-id>                # frontier diagnosis for a stuck task
subr abandon <task-id>                 # end task and release ownership
subr limit set claude.h5 44000         # machine-local window override
subr resolve-exhaustion <group> --windows <w1,w2> --note "<evidence>"
                                       # lift quarantine; only windows without
                                       # reset evidence are liftable this way
subr resolve-reservation <attempt> --resolution <release-zero-usage|supersede-consumption|dismiss-inconsistent> --note "<evidence>"
                                       # reconcile a stranded reservation
subr reactivate <task-id> --confirm-zero-effect --note "<evidence>"
                                       # re-enter a phase blocked by terminal
                                       # process death; never automatic
subr accept-artifact <task-id> --note "<rationale>"
                                       # reinterpret a verdict-contradictory
                                       # invalid artifact as a failure outcome
```

- **Usage tracking** — rolling/calendar window arithmetic per provider, burns
  logged to a local ledger, `sync` reconciles provider-reported usage.
- **Complexity classification** — tasks classified low → critical; the phase
  matrix assigns research/plan/implement/validate/review roles accordingly.
- **Conservation ordering** — fixed-expiring quota is burned before rolling
  quota; cheap models before frontier within risk floors.
- **Supervised execution** — SQLite task records, per-attempt evidence,
  checkpoint fingerprints, independent review, bounded correction loops.
  State survives across sessions, clones and worktrees.
- **Independent review** — reviewers come from a different model family than
  implementers; verdicts are revision-bound and blocking.

## Capacity governance

Launches are admitted, not merely selected. Every metered frontier launch
carries capacity evidence through a lifecycle designed so that quota is
never double-spent, exhaustion never wedges a task, and no failure shape
silently burns the fleet.

### Admission

- **Preview-time evaluation** is memory-only — it never persists, never
  charges, and cannot launch anything. **Provisional admissions** persist at
  dispatch time so the final admission can supersede them exactly once, but
  they charge nothing and cannot launch either.
- **Final admission** is re-evaluated immediately before launch against fresh
  quota probes (bounded staleness, bounded probe timeout). It persists with
  reservations charged atomically per quota-window; concurrent admissions in
  the same quota group serialize so the first reservation is charged exactly
  once and the loser sees insufficient headroom rather than oversubscribing.
- Launch paths refuse metered frontier models without valid final admission
  evidence bound to the exact attempt — direct low-level invocation fails
  closed. Receipt binding and pinned-model verification apply to the final
  admission's version, never the provisional one.
- A failed or superseded launch reconciles its reservation exactly once:
  zero-effect attempts release, consumption-bearing attempts reconcile as
  charged. Release requires proven zero usage.

### Terminal outcomes

Worker endings classify into distinct terminal outcomes rather than one
failure bucket: `success`, `terminal-failure`, `capacity-exhausted`,
`integrity-violation`, pin outcomes (`pin-mismatch` — the worker ran on
the wrong model; `pin-unverified` — either a pre-launch catalog refusal that
never ran anything and releases its reservation as proven zero usage, or a
post-launch worker whose runtime model evidence could not be proven),
`launch-ambiguous` (the receipt is lost and the worker's fate cannot be
proven), and pre-launch dispositions (`capacity-deferred`,
`capacity-superseded`, `launch-failed`, `launch-unsupported`). The
classification drives what happens next — a capacity death is not a
correction, does not increment correction counters, and never counts against
failure-signature loops.

### Exhaustion quarantine and failover safety

- An observed exhaustion (provider usage-limit error after verified init)
  records durable `exhaustion` observations per reservation window and
  quarantines the quota group immediately. Quarantine survives restarts,
  cannot be lifted by stale probes or resolution records predating the
  exhaustion, and re-applies if exhaustion recurs after a legitimate lift.
- **Read-only failover** (research/review) is automatic but bounded: when
  termination is unambiguous, no valid artifact exists, action evidence shows
  no externally visible mutation and the checkout fingerprint is unchanged,
  the coordinator admits a replacement outside the quarantined quota group
  under a fresh attempt id. Family independence is a separate, stricter
  constraint that applies only to review/diagnose roles on
  independence-required tasks — it is not what failover group exclusion means.
  Failover lineage is persisted and survives resume/reconnect; the bounded
  failover count (default 1 per task/phase, configurable 0-3) prevents
  replacement storms.
- **Mutable implementation failover** is guarded behind authoritative
  zero-effect evidence; anything ambiguous uses checkpointed handoff or
  human review rather than silently duplicating a writer.
- When every alternative shares the quarantined group, the task defers —
  it never retries the exhausted group, and the deferral is stable across
  resume passes.

### Operator recovery paths

Human-checkpoint recovery is explicit and evidence-bound — never automatic,
never silent:

- **Devin runtime preflight** — before any Devin worker launch the daemon
  and CLI versions must provably match. A running daemon behind the CLI
  freezes new sessions at a blocking update modal pre-prompt, so a mismatch
  or uninspectable runtime blocks dispatch pre-launch with the operator
  remedy (`devin daemon stop`), never counts as a worker attempt and never
  charges reservations.
- **`subr reactivate`** — a task blocked on terminal process death re-enters
  the failed phase only through positive operator confirmation
  (`--confirm-zero-effect`) with a recorded evidence note. The coordinator
  machine-verifies what it can prove — no result artifact at the assigned
  path, an empty and complete mutation scan, an unchanged checkout
  fingerprint — and refuses whenever machine-contradicting evidence exists.
  The transition is recorded actor="user"; externally visible effects remain
  a recorded operator attestation, mirroring the failover zero-effect
  standard.
- **`subr accept-artifact`** — a formally invalid artifact whose only problem
  is a verdict contradiction (a success claim contradicted by its own failing
  checks or blocking findings, e.g. a request-changes review mislabeled as
  success) can be reinterpreted by the operator as a failure outcome, with a
  recorded rationale. Validation is never weakened: identity or shape
  problems are never acceptable, the original file stays byte-for-byte
  untouched, and acceptance binds the sha256 of the exact inspected bytes —
  later-modified content never flows. Accepted content feeds downstream
  correction/diagnosis briefs through the normal evidence chain, and
  bookkeeping (failure signatures, correction caps, corrections_total)
  follows the ordinary failure reconcile path.

### Usage accounting

- Provider usage is extracted for successful *and* failed attempts — agy
  step deltas are per-step (non-monotonic), so partial streams are operator
  evidence only and never normalized into cost.
- The `usage_observations` ledger keys idempotently by attempt+session;
  terminal observations supersede partials exactly once. Measured actuals
  replace admission estimates exactly once at close, atomically. Unknown
  conversion stays unconverted evidence — never silently zero cost.
- Manual-window burn projection is replayable and deduped exactly-once per
  attempt, stamped at consumption time so delayed sweeps charge the rolling
  windows that were actually consumed. Cache reads are excluded where the
  provider's accounting already nets them out (verified in production
  streams).

### Antigravity inventory and advisory manual budgets

Orchestrated Antigravity inventory uses the exact live shared-quota group
binding that serialized admission will re-probe before launch. Rolling manual
token burns remain visible in status and still constrain the direct advisory
`subr route` path, but they are not provider quota units and do not dilute or
block a live-bound orchestrated inventory entry. Missing, malformed or
unmapped live evidence remains unverifiable capacity and fails closed.

### Devin-hosted frontier capacity

Devin free standalone SWE variants remain unmetered workers and never enter
capacity admission. Non-free Devin-hosted Claude/GPT effort variants are
metered frontier capacity: they are inventory-eligible only when the operator
explicitly enables the exact hosted family (`metered_frontier` in the devin
subscription config, machine-local via `.state/limits.json` `config_overlay`),
the live `devin models` catalog verifies the exact variant uid, context and
metered cost evidence, and the read-only `GetUserStatus` account probe binds
the variant to the account-wide `Devin self-serve quota` shared group with
fresh daily/weekly remaining fractions. Such launches pass through the same
serialized admission lifecycle as Antigravity: no valid final admission, no
launch. Capacity is included-quota-only — prepaid overage credits are
diagnostic evidence and never count as capacity, so the router can never
route into automatic paid spend. Free SWE discovery, pinning and launching
are unchanged.

### Frontier review conservation

Repeat reviews bind exactly to machine-readable prior coverage instead of
re-reviewing everything at full cost:

- **Exact revision binding** — per-file sha256+mode manifests, symlink-safe
  hashing, fail-closed state markers for unreadable or unparseable entries.
  Dispatch binds a single tree snapshot and defers if the checkout mutates
  mid-dispatch.
- **Scope classification** — `full`, `focused-delta`, or
  `lower-cost-independent`. Files whose exact content was reviewed by a
  satisfying tier and is unchanged chain-carry; open blocking findings
  re-enter scope (path-bound production findings always, unbound findings
  escalate the whole review to full). Validation evidence is
  fingerprint-bound to the checkout it validated.
- **The assurance floor is structural** — critical/high-tier review
  requirements never reduce below frontier regardless of scope labels;
  lower-cost reduction exists only within the SWE tier bounded by the
  configured effort ceiling.
- **Coverage validation at close** — every in-scope file must be reviewed or
  excluded with rationale; production exclusions and contradictory
  claims-and-disclaimers void coverage. `insufficient-coverage` is a
  distinct terminal status; two consecutive rounds escalate to human review,
  and non-evidence rows (capacity/pin/launch bookkeeping) can never reset
  the consecutive count.

## Orchestrator memory

The coordinator can remember verified lessons across tasks in four scopes —
task, repository, workspace and global. Memory is advisory context for worker
briefs, never instructions and never authorization. The local SQLite row is
canonical; the FTS5 recall index is derived and rebuildable, and the optional
Hindsight mirror is a local-only copy rather than a second source of truth.

Evidence-backed lessons are verified when recorded; lessons without evidence
remain candidates. Content is secret-scanned fail-closed before retention.
Machine-checkable claims enable cross-scope conflict detection and recall-time
verification against the live routing catalog, so stale provider facts are
excluded instead of silently misleading future workers. Recall is bounded by a
token budget, is invisible when empty or unavailable, and can be disabled with
`orchestration.recall_enabled: false`.

```
subr memory identity [path] [--json]
subr memory record repository <scope-key> <kind> "<lesson>" --evidence attempt:<id>
subr memory recall "<query>" [--phase implement] [--json]
subr memory consolidate <task-id>
subr memory propose <lesson-id> workspace|global --note "<rationale>"
subr memory decide <promotion-id> --approve|--reject --note "<rationale>"
subr memory withdraw <lesson-id> --note "<rationale>"
subr memory retention <scope> <artifact-type> <days|never>
subr memory sweep [--dry-run]
subr memory rebuild-index
subr memory associate-workspace <name> --note "<rationale>"
subr memory associate-clone <path> --note "<rationale>"
subr memory exclude-secret <pattern-class> <content-file> --note "<rationale>"
subr memory hindsight status|publish   # optional local-only mirror
```

Identity associations and promotions are audit-trailed because they decide
which lessons cross isolation boundaries. Retention is configured per scope
and artifact type; expiry is stamped immutably when an artifact is archived,
and outcomes, decisions, evidence references and promoted lessons never
expire.

## Philosophy

1. **No paid API credits, ever.** Missing or broken integrations block the
   route; they never fall back to metered spend.
2. **Reviewer independence is structural.** Critical roles require a different
   model family, configured in `config/subscriptions.json`.
3. **Local-first state.** Runtime state lives in `$SUBR_HOME` (default
   `<repo>/.state/`); machine-local state is gitignored and nothing depends
   on a chat transcript.
4. **Deterministic enforcement.** Quality gates are executable hooks, not
   conventions.

## Setup

```bash
git clone <this repo> && cd orca-subscription-router
bin/subr doctor        # verifies local endpoint, state dir, orca CLI
bin/subr models        # inventory of configured providers/models
```

Edit `config/subscriptions.json` to match your plans and local endpoint. Use
`bin/subr limit set <subscription>.<window> <tokens>` for machine-local quota
overrides; they are written to `$SUBR_HOME/limits.json` (by default
`<repo>/.state/limits.json`, which is gitignored). The same file's
`config_overlay` object carries machine-local enablement such as Devin
`metered_frontier`. Set `SUBR_CONFIG_PATH` to replace the committed base
config entirely, or `SUBR_HOME` to move all runtime state.

No dependencies beyond Python 3.11+ stdlib. Optional integrations: Orca CLI
for agent launches, a llama.cpp-compatible local endpoint, `openspec` CLI for
spec validation, `ocr` CLI for independent review.

## Pre-push pipeline

Hooks via the `pre-commit` framework — install once:

```bash
pre-commit install --hook-type pre-commit --hook-type pre-push
```

| Stage | Gates |
|---|---|
| commit | secret scan, py_compile, no-live-worker guard |
| push | full unittest suite, strict OpenSpec validation, plan `--json` purity, review evidence |

Pushes require an independent review artifact covering HEAD — see `AGENTS.md`
for the OCR-native-over-local procedure (zero cost, independent model family)
and the frontier escalation rule. `main` is protected: work on a branch, push
the branch (the local hooks still run), open a pull request, and squash-merge
after the required GitHub Actions checks pass.

## Specifications

Behavioral contracts live in OpenSpec, validated strictly in CI-equivalent
hooks:

- `openspec/specs/subscription-routing/` — window state, capability-based
  routing with safe fallback, spend ledger
- `openspec/specs/phase-routing/` — explainable non-executing preview,
  impact rubric, phase planning
- `openspec/specs/task-continuity/` — durable task ownership, verified
  checkpoints, validation/escalation/completion
- `openspec/specs/capacity-aware-failover/` — capacity admission,
  failover safety, usage accounting, review conservation
- `openspec/specs/orchestrator-memory/` — four-scope memory hierarchy,
  consolidation, bounded recall, optional local-only Hindsight mirror

## Execution safety gates

Only Devin and Antigravity currently have verified launch, receipt, artifact
and pinned-model integrations. Claude, Codex, Copilot and unknown agents are
unsupported for execution and fail closed rather than launching through an
unverified path.

For read-only research/review on macOS, enforcement is a process-wide
`/usr/bin/sandbox-exec` checkout-write boundary around the whole agent process
tree. “Checkout” is repository-wide and includes git metadata: invocation from
a subdirectory is canonicalized to the worktree root, and external
gitdir/git-common-dir paths used by linked worktrees are explicitly denied:

- **Devin** runs headless with `--process-model in-process` so the shared
  daemon cannot escape the boundary. Bypass permissions are used only inside
  that boundary so the coordinator-chosen artifact can be written without an
  interactive approval.
- **Antigravity** runs headless with `--no-server`, an exact `--model` slug,
  stream-json evidence and session-scoped permissions pinned to default mode
  plus request-review. The rules deny checkout writes, all shell commands and
  all MCP tools. Writes are allowed only to the result artifact; explicit
  read-file permission is limited to that artifact and coordinator-supplied
  input references such as oversized review diffs.
- On hosts without the verified OS write boundary, read-only phases are not
  unattended: they require explicit `--supervised-read-only` and a focused
  terminal. Antigravity's fallback keeps stream-json visible in that terminal
  while `tee` captures the same bytes as protected runtime-pin evidence.

Mutable implementation phases deliberately do not use the read-only
confinement machinery. Devin mutable launches pin `--permission-mode dangerous`
because unattended workers cannot answer a startup mode picker or permission
prompt; `smart` mode can still prompt on ambiguous judgments and may be
disabled by policy, while `dangerous` does not interactively prompt for tool
approval. Supervised Devin read-only launches instead use
`--permission-mode normal`, and unattended read-only launches keep
`dangerous` inside the sandboxed checkout-write boundary. Antigravity mutable
launches run in `auto` agent mode, with only coordinator evidence streams
protected. For every mutable worker, integrity evidence comes from checkout
fingerprints, bound artifacts, receipts and post-phase reconciliation rather
than from a write sandbox.

The enforcement boundary is **local checkout integrity**, not total machine or
network confinement. Antigravity's browser/web/subagent built-ins are outside
that network scope, but on macOS they cannot escape the process-wide local
checkout-write denial; schedules are conversation-scoped and the one-shot
headless process exits, while command and MCP bypasses are denied. Result
evidence must live outside the checkout; the coordinator verifies the
post-phase fingerprint against its own dispatch fingerprint and treats any
difference as a blocking integrity violation. Pinned models are verified
against live catalogs before launch and against runtime selection evidence
before completion.

Terminal creates explicitly target `--worktree path:<checkout>`. An unknown
or unmanaged checkout fails before a terminal is created; Orca must never fall
back to the active workspace. A terminal creation receipt never counts as
completion. Lost or malformed receipts are reconciled by the stable visual
terminal-tab title and checkout binding; zero or multiple matches remain
ambiguous and no replacement worker is started. Malformed or wrongly bound
result artifacts block for human review rather than silently retrying.
Automated tests use fake launchers only.

Runtime pin evidence verifies the CLI-selected model from client-generated
stream/session journals. Live smoke runs on 2026-12-20 completed bound result
artifacts with exact runtime pins and unchanged checkout fingerprints for both
Devin and Antigravity. This is strong operational selection evidence, not a
cryptographic attestation of the provider's internal serving deployment or a
hardened defense against a deliberately malicious worker with host access.

## License

Personal project — no license granted at this time.
