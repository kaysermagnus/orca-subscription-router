---
name: orca-subscription-router
description: >-
  Route Orca tasks across the user's AI subscription token windows (Claude 5h
  rolling/weekly/monthly, Codex 5h/weekly) with the subr CLI. Use when picking
  a model/subscription for a task, checking window capacity before a long run,
  or logging token spend after a session. Never suggests paid API credits.
---

# Orca Subscription Router (subr)

Orchestrates the user's AI **subscription token windows** so tasks always run
on capacity the user already pays for. Stdlib-only Python CLI at
`~/Projects/personal/orca-subscription-router/bin/subr` (run it with that
absolute path; the relative `bin/subr` only works inside the repo).

## Rules

1. Before a non-trivial task, check capacity:
   `subr route --capability <cap> --json` where `<cap>` is one of
   **coding, reasoning, long-context, vision, fast** (no other values exist;
   an unknown capability exits 2).
2. After a session, log what was spent: `subr burn <sub> --model <model> --tokens <n>`.
   Prefer `subr sync` when Claude Code or Codex session logs exist — it imports
   real usage with dedupe, so running it repeatedly is safe.
3. If `route` returns `source: local` or `none`, use the local endpoint or
   defer — **never suggest buying credits, upgrades, or free-tier signups**.
4. The 5h window is rolling and evaluated on every burn; trust `subr status`,
   not memory of when the last reset was.

## Commands

```sh
subr status                     # windows per subscription + remaining capacity
subr status --json              # machine-readable (pure JSON on stdout)
subr route --capability coding  # best subscription window for this task
subr route --task "review this PR" --json   # machine-readable pick
subr sync                       # import real usage from Claude/Codex session logs
subr burn claude --model claude-opus-4-5 --tokens 1200
subr limit set claude.h5 100000             # adjust a window limit (min 1)
```

`route` fallback order: subscription windows with headroom (capability fit →
preference → most remaining first) → local endpoint `http://127.0.0.1:18200`
if reachable (`source: local`) → `none` (nothing spent; wait for a window to
free up).

Config: `config/subscriptions.json` (subscriptions, windows, per-model
capabilities, and the `local` endpoint block). Burn ledger:
`.state/burns.jsonl` (override location with `SUBR_HOME`).
