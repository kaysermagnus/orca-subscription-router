# Checklist — orca-subscription-router

Goal: Orca skill (+ plugin scaffold) + stdlib CLI that orchestrates the user's AI
subscription token windows (daily 5h / weekly / monthly), switches by model
capability, knows when spent tokens expire, and falls back to the local model.
No real-money operations, no new subscriptions, nothing destructive outside
projects/personal.

1. RESEARCH.md documents existing tools (OmniRoute, 9Router, modeltui, ccusage,
   claude-code-llm-router) and the verdict: none does 100% → build new repo here.
2. `subr status` shows every subscription's windows with used/limit, remaining,
   reset/expiry time; 5h window evaluated on every burn.
3. `subr burn` logs tokens, re-checks the 5h rolling window immediately, warns on
   exhaustion/expiry.
4. `subr route` picks the best available subscription model by capability; when no
   window has headroom it routes to the LOCAL model (127.0.0.1:18200), never to
   paid API keys.
5. Tests (stdlib unittest) pass: 5h rolling expiry, weekly, monthly, routing
   preference, local fallback.
6. Orca skill installed (SKILL.md copied to ~/.agents/skills, additive) +
   plugin scaffold passes `orca plugin validate`.
7. openspec change proposal present (spec-driven workflow).
8. Only additive changes outside projects/personal (skill copy); git repo clean.