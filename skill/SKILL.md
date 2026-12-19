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
`Projects/personal/orca-subscription-router/bin/subr`.

## Rules

1. Before a non-trivial task, check capacity: `bin/subr route --capability big|mid|small --json`.
2. After a session, log what was spent: `bin/subr burn <sub> --model <model> --tokens <n>`.
3. If `route` returns `source: local` or `none`, use the local endpoint or
   defer — **never suggest buying credits, upgrades, or free-tier signups**.
4. The 5h window is rolling and evaluated on every burn; trust `subr status`,
   not memory of when the last reset was.

## Commands

```sh
bin/subr status                 # windows per subscription + remaining capacity
bin/subr route --capability big # best subscription window for this task
bin/subr route --json           # machine-readable (source/model/base_url/reason)
bin/subr burn claude --model opus --tokens 1200
bin/subr limit set claude.h5 100000   # adjust a window limit
```

`route` fallback order: subscription windows with headroom (capability fit →
most remaining first) → local endpoint `http://127.0.0.1:18200` if reachable →
`none` (nothing spent; wait for a window to free up).

Config: `config/subscriptions.json` (subscriptions, windows, tiers,
local_endpoint). Burn ledger: `.state/burns.jsonl` (override with `SUBR_HOME`).