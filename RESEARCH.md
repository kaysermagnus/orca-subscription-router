# RESEARCH — existing tools for routing AI coding across subscription windows

Survey of what already exists before building `subr`. Goal: route Orca tasks
across the user's AI subscription token windows (Claude 5h rolling + weekly +
monthly, Codex 5h + weekly, etc.), with a local-model fallback and no paid-API
suggestions.

## Tools surveyed

### OmniRoute (cheaper-inference/OmniRoute, diegosouzapw/OmniRoute)
Free MIT gateway that runs locally and puts AI subscriptions, API keys, free
tiers and local models behind one OpenAI-compatible endpoint for Claude Code,
Codex, OpenCode, etc. (`omniroute launch`, `omniroute setup-claude`).
- Pros: broad provider coverage, free-tier catalog, works with any tool that
  speaks an OpenAI endpoint.
- Cons: heavy Node gateway daemon; its value prop includes free-tier farming
  and mixing paid keys — it will happily route to paid API credits, which this
  project must never suggest. Quota model is provider-centric, not
  window-centric (no first-class 5h-rolling/weekly/monthly expiry per
  subscription).

### 9Router (decolua/9Router)
npm proxy with a 3-tier fallback: subscription (Claude Code, Codex, Gemini,
Copilot) → cheap paid (GLM, MiniMax, Kimi) → free (iFlow, Qwen, Kiro). Tracks
quota per provider, multi-account round-robin, RTK token compression.
- Pros: explicit subscription-quota awareness ("use every bit before reset"),
  auto-fallback, works with Claude Code/Codex/Cursor via OAuth.
- Cons: tiers 2 and 3 are *paid-cheap and free-tier* providers — the fallback
  chain ends in spending money or free-tier accounts, not the user's local
  models. Dashboard/proxy daemon (port 20128, default password). Not
  window-expiry semantics (5h rolling window evaluated per burn).

### modeltui (sdailabs/modeltui)
Minimal CLI router that picks the subscription AI model CLI with the earliest
quota reset window.
- Pros: closest in spirit — small, CLI-first, window/reset aware.
- Cons: picks by *earliest reset*, not by task capability fit; no local-endpoint
  fallback; no burn ledger (it cannot know what was actually spent); not
  Orca-integrated.

### ccusage (ryoppippi/ccusage)
Reads Claude Code's local JSONL logs and reports usage/cost/burn rate, with
`--breakdown`, daily reports and projection.
- Pros: excellent ground truth for *what was spent* from local logs.
- Cons: read-only reporting, no routing, no window planning, Claude-only.

### claude-code-llm-router (PyPI / MCP)
MCP server exposing 48 tools over 20+ LLM providers with intelligent routing,
personal memory, budget tracking, decision analytics.
- Pros: rich routing intelligence, budget tracking.
- Cons: routes to *paid API providers* by design; MCP-server footprint; no
  subscription-window expiry model; no local fallback guarantee.

## Conclusion

None of the surveyed tools does 100% of what this project needs:

1. per-subscription **window math** (5h rolling evaluated on every burn,
   weekly rolling 7 days, monthly calendar expiry) with a burn ledger;
2. **capability-based** routing (coding/reasoning/long-context/vision/fast)
   across windows, not just
   earliest-reset or provider health;
3. fallback that ends at the user's **local endpoint (127.0.0.1:18200)** or
   "nothing spent" — never a suggestion to buy credits or join free tiers;
4. **Orca-native** integration (skill + panel plugin), stdlib-only, no daemon.

OmniRoute/9Router are gateway daemons whose fallback chains include paid or
free-tier providers; modeltui lacks capability fit and a spend ledger; ccusage
is reporting-only; claude-code-llm-router is paid-API-centric.

→ **Build a new repo here** (`Projects/personal/orca-subscription-router`):
stdlib-only `subr` CLI + Orca skill, as specified in
CHECKLIST.md and the openspec change `add-subscription-router`.