# AGENTS.md — orca-subscription-router

## Verification commands

- Tests: `python3 -m unittest discover -s tests` (stdlib only, no pytest)
- Spec validation: `openspec validate add-phase-orchestration --strict` and `openspec validate add-orchestrator-memory --strict`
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
Swift-Qwen4-35B-A3B endpoint** — zero credentials, zero marginal cost, and a
genuinely independent family (Qwen) from the implementer. It is the top-scoring
local model in independent review benchmarks and empirically proven on this
repo (found the fail-open verdict bug in commit b9ff298 with zero false
positives). Configuration is already in `ocr config` (llm.url points at
http://127.0.0.1:18200/v1/chat/completions); the local server must be running.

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
reviewer: <chain, e.g. "OCR native + Swift-Qwen4-35B, claims verified by <host model>">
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

## GitHub security posture (verified 2026-12-19)

| Feature | Status |
|---|---|
| Dependabot vulnerability alerts | enabled (dormant — no dependency manifests exist) |
| Dependabot automated security fixes | enabled (same caveat) |
| Secret scanning / push protection | UNAVAILABLE — requires GitHub Advanced Security for private repos; compensated locally by the pre-commit secret-scan hook |
| Branch protection (no force-push, linear history) | UNAVAILABLE — requires GitHub Pro for private repos; compensated locally by pre-push hooks |
| Private vulnerability reporting | UNAVAILABLE (404 on free private repos); SECURITY.md documents manual reporting |

All become free if the repository ever goes public — re-evaluate then.
Local hooks are the primary enforcement layer either way; server-side
features would only cover web-ui edits, which this solo workflow never uses.

## Safety gates before live execution

Tasks 4.1 (read-only enforcement matrix per agent) and 4.3 (pinned-model
verification) in `openspec/changes/add-phase-orchestration/tasks.md` are open
deliberately. Do not run unattended live agent execution until 4.1 is closed.
