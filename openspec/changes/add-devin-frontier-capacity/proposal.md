# Proposal

## Why

Devin CLI exposes hosted Anthropic and GPT frontier models in addition to the
verified-free SWE variants. On self-serve Devin plans those models consume the
account's included daily/weekly quota. The router currently discards every
non-free Devin variant, so high/critical frontier phases can defer even when
usable included quota exists. Simply pinning one of those models would bypass
the capacity governance contract and could confuse included quota with paid
on-demand usage.

## What Changes

- Add an explicit operator-opt-in inventory path for selected Devin-hosted
  frontier model families, without changing the verified-free SWE path.
- Probe Devin self-serve quota through the same read-only account-status RPC
  used by the Devin CLI, validate the response strictly, and bind eligible
  metered frontier models to the account-wide shared quota group.
- Require the existing serialized capacity-admission path for metered Devin
  frontier launches; verified-free SWE launches remain exempt.
- Extract exact per-message token counters from the local Devin session journal
  without double-counting duplicated journal rows.
- Detect high-confidence Devin quota/usage-limit failure text in bounded launch
  logs so exhaustion is quarantined rather than retried as a generic failure.
- Never count on-demand credit balance as capacity, never purchase or suggest
  credit purchases, and fail closed when quota or accounting evidence is absent.

## Capabilities

### New Capabilities

- None.

### Modified Capabilities

- `phase-routing`: Inventory and preview can select explicitly configured
  Devin-hosted frontier families when live catalog and quota evidence verify
  them. The underlying vendor family remains anthropic/openai rather than
  swe/devin, preserving independence rules.
- `capacity-aware-failover`: Capacity admission, shared-quota probing,
  exhaustion classification and usage accounting apply to governed metered
  Devin frontier launches as well as Antigravity launches.

## Impact

Affected code is expected in `subr/providers.py`, `subr/inventory.py`,
`subr/capacity.py`, `subr/execute.py`, `subr/launch.py`, `subr/terminal.py`,
`subr/integrations.py`, configuration and tests. The change remains
stdlib-only. Out of scope: reverse-engineering or depending on undocumented
quota sizes, automatic overage, credit purchase flows, paid API fallback, or
weakening the frontier review floor. Devin does not publish absolute self-serve
quota units; unknown conversion therefore remains explicit evidence and uses
the existing conservative group-exclusive reservation behavior.
