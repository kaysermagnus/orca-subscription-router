# Tasks — add-subscription-router

## 1. Core window math
- [x] 1.1 Implement rolling 5h window evaluated per burn (`subr/windows.py`)
- [x] 1.2 Weekly window is rolling over the last 7 days
- [x] 1.3 Monthly window expires at end of calendar month
- [x] 1.4 Burn ledger append/read (`.state/burns.jsonl`, `SUBR_HOME` override)

## 2. CLI
- [x] 2.1 `subr status` — windows + remaining capacity per subscription
- [x] 2.2 `subr burn` — log tokens against a subscription/window
- [x] 2.3 `subr route` — capability-based window pick with JSON output
- [x] 2.4 Local-endpoint fallback (probe `http://127.0.0.1:18200`), then "nothing spent"
- [x] 2.5 `subr limit set` — adjust a window limit

## 3. Orca integration
- [x] 3.1 Skill `skill/SKILL.md` copied to `~/.agents/skills/orca-subscription-router/`
- [x] 3.2 Panel plugin scaffold in `plugin/` passes `orca plugin validate`

## 4. Verification
- [x] 4.1 Unit tests: rolling expiry, weekly/monthly resets, routing fallback (`tests/test_subr.py`)
- [x] 4.2 RESEARCH.md documents surveyed tools and the build decision
- [x] 4.3 Git repo initialized and committed