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

### Producing a review

Use the OCR delegate workflow (no separate credentials — the reviewing agent's
subscription does the work):

```bash
ocr delegate preview --format json --from origin/main   # what to review
ocr delegate rule --format json --from origin/main <paths...>   # rules per file
git --no-pager diff --no-ext-diff --no-textconv --no-color <merge_base>..HEAD
```

Review the diffs against the rules and the OpenSpec specs in `openspec/changes/`,
then write findings to `.state/review/<full-head-sha>.md` with this structure:

```markdown
# Review <head-sha>
reviewer: <model/agent that produced this review>
date: <iso date>
range: origin/main..<head-sha>

## Findings
- <file:line — finding, severity, evidence>

## Verdict
<approve | approve-with-findings | block — with reasons>
```

### Independence rule

Per the project spec, the reviewer must not be the implementer's
self-assessment. Record the reviewing model in the artifact. Until the
orchestrator tracks implementer families automatically, the discipline is
manual: implement in one session, review in a different session or after a
`/model` switch to a different family. Self-review artifacts are better than
nothing but must be labelled as such in the `reviewer:` field.

### Escape hatch

`git push --no-verify` skips all hooks. Use it for genuine emergencies and
non-HEAD ref pushes (the gate checks HEAD). It is a convenience valve, not a
workflow.

## Project invariants the hooks protect

- Tests never launch live agent workers — fake launchers only (spec: task-continuity).
- `subr plan --json` must emit pure JSON on stdout — logs go to stderr.
- No paid API credits anywhere: routing falls back to local models or blocks.
- `.state/`, `.codegraph/` are machine-local and never committed.

## Safety gates before live execution

Tasks 4.1 (read-only enforcement matrix per agent) and 4.3 (pinned-model
verification) in `openspec/changes/add-phase-orchestration/tasks.md` are open
deliberately. Do not run unattended live agent execution until 4.1 is closed.
