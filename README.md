# orca-subscription-router (`subr`)

Subscription-aware multi-model orchestration for engineering work. Routes tasks
across the AI subscriptions you already pay for — Devin, Antigravity, Claude,
Codex, Copilot — plus local models, **without ever spending paid API credits**.
When subscriptions are exhausted, the fallback is a local model or a blocked
route, never a metered API.

## What it does

```
subr status                            # quota windows across all providers
subr route --task "fix the flaky test" # single-model pick, advisory
subr plan  --task "migrate the auth"   # read-only multi-phase preview
subr run   --task "..."                # supervised multi-agent execution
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

## Philosophy

1. **No paid API credits, ever.** Missing or broken integrations block the
   route; they never fall back to metered spend.
2. **Reviewer independence is structural.** Critical roles require a different
   model family, configured in `config/subscriptions.json`.
3. **Local-first state.** Everything lives in `$SUBR_HOME` (default
   `~/.local/share/subr/`); nothing depends on a chat transcript.
4. **Deterministic enforcement.** Quality gates are executable hooks, not
   conventions.

## Setup

```bash
git clone <this repo> && cd orca-subscription-router
bin/subr doctor        # verifies local endpoint, state dir, orca CLI
bin/subr models        # inventory of configured providers/models
```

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
and the frontier escalation rule.

## Specifications

Behavioral contracts live in OpenSpec, validated strictly in CI-equivalent
hooks:

- `openspec/changes/add-phase-orchestration/` — routing, task continuity,
  supervised execution
- `openspec/changes/add-orchestrator-memory/` — four-scope memory hierarchy,
  consolidation, optional Hindsight (specification complete, unimplemented)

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

The enforcement boundary is **local checkout integrity**, not total machine or
network confinement. Antigravity's browser/web/subagent built-ins are outside
that network scope, but on macOS they cannot escape the process-wide local
checkout-write denial; schedules are conversation-scoped and the one-shot
headless process exits, while command and MCP bypasses are denied. Result
evidence must live outside
the checkout; the coordinator verifies the post-phase fingerprint against its
own dispatch fingerprint and treats any difference as a blocking integrity
violation. Pinned models are verified against live catalogs before launch and
against runtime selection evidence before completion.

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
