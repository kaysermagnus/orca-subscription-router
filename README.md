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
| push | 124-test suite, strict OpenSpec validation, plan `--json` purity, review evidence |

Pushes require an independent review artifact covering HEAD — see `AGENTS.md`
for the OCR-native-over-local procedure (zero cost, independent model family)
and the frontier escalation rule.

## Specifications

Behavioral contracts live in OpenSpec, validated strictly in CI-equivalent
hooks:

- `openspec/changes/add-phase-orchestration/` — routing, task continuity,
  supervised execution (implemented, 124 tests)
- `openspec/changes/add-orchestrator-memory/` — four-scope memory hierarchy,
  consolidation, optional Hindsight (specification complete, unimplemented)

## Safety status

Live unattended agent execution is gated behind two open tasks in
`tasks.md`: the per-agent read-only enforcement matrix (4.1) and pinned-model
verification (4.3). Everything else is exercised against fake launchers only.

## License

Personal project — no license granted at this time.
