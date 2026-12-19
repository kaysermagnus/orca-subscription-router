# Proposal — add-subscription-router

## Why

The user pays for AI subscriptions (Claude, Codex) whose token windows — 5h
rolling, weekly, monthly — expire unused. Existing tools (OmniRoute, 9Router,
modeltui, ccusage, claude-code-llm-router — see RESEARCH.md) each miss part of
the requirement: their fallback chains end in paid credits or free-tier
accounts, and none models per-subscription window expiry with capability-based
routing and a guaranteed local-only fallback. Orca tasks should always run on
capacity the user already pays for, and never be nudged toward spending money.

## What Changes

- Add `subr`: stdlib-only Python CLI (no daemon) that tracks a burn ledger and
  computes window state per subscription.
- Window math: 5h rolling window evaluated on every burn; weekly window rolling
  over the last 7 days; monthly window expires at end of calendar month.
- `subr status` shows windows + remaining capacity; `subr route` picks the best
  window by task capability (coding, reasoning, long-context, vision, fast) and falls back to the local
  endpoint `http://127.0.0.1:18200`, then to "nothing spent" — never a paid
  suggestion.
- `subr burn` logs spend; `subr sync` imports real usage from Claude/Codex
  session logs; `subr limit set` adjusts window limits.
- Add an Orca skill (`skill/SKILL.md`, copied additively to
  `~/.agents/skills/orca-subscription-router/`).
- Tests: rolling-window expiry, weekly/monthly resets, routing fallback.

## Impact

- Affected specs: new capability `subscription-routing`.
- Affected code: `subr/` (cli, router, store, windows, sync), `bin/subr`,
  `config/subscriptions.json`, `tests/`, `skill/`.
- Out of scope: proxying live traffic through subr, multi-machine sync,
  automatic spend logging from provider APIs (the ledger is fed by `subr burn`
  and by `subr sync` reading local Claude/Codex session logs).