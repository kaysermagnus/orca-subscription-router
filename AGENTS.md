# AGENTS.md — orca-subscription-router

## Verification commands

- Tests: `python3 -m unittest discover -s tests` (stdlib only, no pytest)
- Spec validation: `openspec validate <change-id> --strict` per active change, or the hook's loop over `openspec/changes/*/` (excluding `archive/`) and `openspec/specs/*/` — canonical specs validate as `openspec validate <capability> --strict`, e.g. `orchestrator-memory`
- CLI smoke: `bin/subr status`, `bin/subr plan --task "..." --json`

## Pre-push pipeline

Hooks installed via `pre-commit install --hook-type pre-commit --hook-type pre-push`.
Config in `.pre-commit-config.yaml`; all hooks are local scripts in `scripts/` (no external hook repos).

| Stage | Gate |
|---|---|
| pre-commit | secret scan, py_compile, no-live-worker guard for tests |
| pre-push | full test suite, strict OpenSpec validation, plan --json purity, **review evidence** |

## Independent review workflow (required before push)

The `review-evidence` pre-push hook blocks any push whose HEAD lacks a review
artifact at `.state/review/<head-sha>.md`. Reviews are agent work — hooks only
enforce that one happened.

### Standard procedure: OCR native over the local model

The default independent reviewer is **OCR native mode against the local
Muse-Glimmer-1.5-30B endpoint** — zero credentials, zero marginal cost, and a
genuinely independent family (Meta) from the implementer. It is the top-scoring
local model in independent review benchmarks and empirically proven on this
repo's regression fixture: in two independent clean reviews of commit b9ff298
it produced exactly one finding each — the fail-open verdict bug, with the
correct mechanism and fix direction — and zero false positives on the
documented non-issues (re-verified 2026-12-23 after the model swap from
Swift-Qwen4, which originally found the same bug). Configuration is already
in `ocr config` (llm.url points at http://127.0.0.1:18200/v1/chat/completions);
the local server must be running.

```bash
# review the push range (usually a single commit):
ocr review --audience agent --commit <sha> --format json \
  --output /tmp/ocr_review.json --timeout 10 \
  -b "<one or two sentences of business context>"
```

Then **verify every comment as a claim before accepting it** — trace the stated
trigger to the claimed effect, ideally with the smallest empirical check. OCR
comments are hypotheses, not verdicts; record in the artifact which were
confirmed, which rejected, and why. This host-verification step is what makes
the 35B review trustworthy: its precision is high but not perfect.

Delegate mode (`ocr delegate`) remains available when the reviewing host should
do the analysis itself (e.g. a different-family interactive session).

### Frontier escalation

Escalate to a frontier review (Antigravity session — Gemini or Claude/GPT
groups) when the diff is architectural: new state machines, schema changes,
security-critical flows, or anything touching `subr/execute.py` dispatch or
the hooks themselves in ways beyond a small fix. The 35B first pass still
runs — it is additive, never a substitute at that tier.

### Changing the review model

Do not change the configured review model without passing the regression
fixture: the candidate must catch the verdict fail-open bug (commit b9ff298,
`parse_verdict` returning "approve" for a block verdict whose reasons mention
approval) in a clean review of that commit, with no false positives on the
documented non-issues. Measured evidence shows models below ~7B dense / 3B
active add no semantic findings beyond static rules — do not downsize past
that floor. Parser contract tests live in
`tests/test_check_review_evidence.py`; never weaken them to make a review pass.

### OCR coverage boundary (verified)

OCR excludes markdown files (`unsupported_ext`) and test paths
(`default_path`) by default. A review reporting zero comments on a
docs/tests-only commit is therefore NOT evidence of a clean review — check
`status` and `manifest.coverage` in the JSON output: `skipped` with empty
`selected` means nothing was reviewed. This is acceptable here because test
correctness is enforced by execution (the suite must pass pre-push) and
markdown is prose, but never mistake a zero-selection skip for a pass on a
commit containing production code.

### Artifact format

Write findings to `.state/review/<full-head-sha>.md` with this structure:

```markdown
# Review <head-sha>
reviewer: <chain, e.g. "OCR native + Muse-Glimmer-1.5-30B, claims verified by <host model>">
date: <iso date>
range: origin/main..<head-sha>

## Findings
- <file:line — finding, severity, evidence>

## Verdict
<approve | approve-with-findings | block — with reasons>
```

### Independence rule

Per the project spec, the reviewer must not be the implementer's
self-assessment. OCR-native-over-local satisfies this structurally (Qwen
family, independent of any implementer family in use). Record the full review
chain in the artifact. Self-review artifacts are acceptable only as a bootstrap
fallback and must be labelled as such in the `reviewer:` field.

### Escape hatch

`git push --no-verify` skips all hooks. Use it for genuine emergencies and
non-HEAD ref pushes (the gate checks HEAD). It is a convenience valve, not a
workflow.

## Project invariants the hooks protect

- Tests never launch live agent workers — fake launchers only (spec: task-continuity).
- `subr plan --json` must emit pure JSON on stdout — logs go to stderr.
- No paid API credits anywhere: routing falls back to local models or blocks.
- `.state/`, `.codegraph/` are machine-local and never committed.

## CI and branch protection (since 2026-12-19, public repo)

GitHub Actions mirror the local hook pipeline in `.github/workflows/ci.yml`:
unittest matrix (py3.11–3.13), strict OpenSpec validation, secret scan +
worker guard, plan --json purity. Branch ruleset on main: PR-only, squash
merges, no force-push, no deletion, required status checks.

**Workflow: direct pushes to main are no longer possible.** Branch from main,
push the branch (local hooks fire there — review evidence still required),
open a PR, merge after checks pass. Review artifacts reference branch HEAD;
the squash merge produces the final main commit.

## GitHub security posture (verified 2026-12-19)

| Feature | Status |
|---|---|
| Dependabot vulnerability alerts | enabled (dormant — no dependency manifests exist) |
| Dependabot automated security fixes | enabled (same caveat) |
| Secret scanning / push protection | enabled (free on public repos) |
| Branch ruleset: PR-only, squash-only, no force-push, no deletion | active |
| Private vulnerability reporting | enabled |

Repository went public on 2026-12-19 after a full audit verified no
credentials, employer references, machine paths or personal emails exist in
files or git history.

## Capacity governance invariants (ws1-6, do not weaken)

- **Admission is mandatory for metered frontier launches.** Preview-time
  evaluation is memory-only; provisional admissions persist at dispatch so
  final admissions can supersede them exactly once; final admissions re-probe
  quota within the freshness bound and charge reservations atomically.
  Same-group concurrent admissions serialize — never bypass
  `finalize_admission` with direct reservation writes.
- **Terminal outcomes are distinct states, not one failure bucket.**
  `capacity-exhausted` never increments correction counters or failure
  signatures. Pre-launch dispositions never carried a worker and must not
  count as review/attempt evidence anywhere.
- **Exhaustion quarantine is durable and immediate.** Do not lift it from
  probes or resolutions that predate the exhaustion event; re-quarantine on
  recurrence.
- **Failover is bounded and lineage-persisted.** Read-only failover requires
  proven zero effect (no artifact, no mutations, unchanged fingerprint);
  mutable failover requires authoritative zero-effect evidence or it goes to
  humans. The bounded count survives resume — never re-derive it from
  volatile state.
- **Usage observations are exactly-once.** Terminal supersedes partial by
  ledger key, measured actuals replace estimates atomically at close, and
  unknown conversion stays unconverted — never write zero for unknown cost.
  Burn exports stamp consumption time, not sweep time.
- **Review conservation never weakens the floor.** Scope reduction is
  evidence-bound or it fails closed to full review; frontier-tier
  requirements structurally never reduce below frontier; open blocking
  findings never drop for malformed content. Coverage validation is exact
  accounting — contradictory or production-excluding manifests void coverage.

## Safety gates before live execution

The read-only enforcement matrix is implemented in `subr/integrations.py`.
Unattended research/review is permitted only for supported integrations on
hosts with the verified macOS sandbox-exec checkout-write boundary. Otherwise
read-only work requires explicit `--supervised-read-only`; unsupported agents
fail closed. Pinned-model, completion-evidence and lost-receipt requirements
are implemented in `subr/launch.py` and `subr/execute.py`; do not weaken their
fail-closed behavior when changing launch or resume logic.
