# Design

## Context

`subr/inventory.py` builds the read-only inventory used by phase previews and
coordinated dispatch. For non-Devin subscriptions it currently starts with the
manual burn-ledger fraction and, when Antigravity live quota evidence exists,
takes the minimum of that manual fraction and the live shared-group fraction.
This mixes unlike units: manual token burns are not provider quota units, and
a rolling local window can span a provider fixed-window reset.

Orchestrated Antigravity launches are already admission-governed. Selection is
only a candidate selection step; before launch the coordinator re-probes the
exact shared group and serializes a reservation. The manual ledger does not
participate in that admission transaction, so using it in inventory does not
provide an atomic extra quota control — it only creates false blocking or
inconsistent preview eligibility.

## Goals / Non-Goals

**Goals:**

- make orchestrated Antigravity inventory agree with the capacity evidence
  that final admission actually uses;
- preserve fail-closed behavior for missing, malformed or unmapped live shared
  quota evidence;
- keep manual burn evidence intact for status, accounting and direct advisory
  routing;
- make the behavioral boundary explicit in operator-facing text and tests.

**Non-Goals:**

- deleting, rewriting or backdating burn-ledger records;
- changing `subr route` direct advisory launch behavior;
- bypassing fresh serialized capacity admission or its re-probe;
- converting manual tokens into provider quota units;
- adding a separate orchestration-only manual token cap in this change.

## Decisions

1. **Inventory uses live quota only when an exact live binding exists.** For
   an Antigravity model bound to a valid shared group, the inventory frontier
   fraction is the lowest unrounded remaining fraction across that group's
   provider windows. The manual burn-ledger fraction is not min-combined into
   that value, and manual rolling exhaustion does not mark the live-bound
   inventory entry exhausted. Live exhaustion still marks it exhausted.

   Alternative considered: keep min-combining manual and live fractions.
   Rejected because it compares unlike units and windows; it can block after
   the provider reset while providing no serialized admission protection.

2. **No manual inference for unverified hosted capacity.** If the live probe
   does not produce an exact valid model-to-group binding, orchestrated
   inventory must not infer hosted Antigravity capacity from manual burns.
   Existing provider refresh behavior already disables Antigravity when the
   probe is unavailable; malformed or unmapped per-model evidence remains
   `capacity_unmapped` and ineligible.

   Alternative considered: use manual ledger capacity as a fallback when the
   probe is absent. Rejected because the admission contract requires exact
   shared-group evidence and missing evidence is unverifiable capacity, never
   a model-scoped fallback.

3. **The direct advisory route is unchanged.** `subr route` is a separate
   low-level path that can launch outside the multi-phase serialized admission
   lifecycle. It continues to apply configured manual subscription windows in
   addition to live quota evidence. This preserves the conservative manual
   budget where no admission transaction exists.

4. **Conservation metadata follows the live binding.** When a valid binding
   exists, fixed reset evidence comes from provider windows as it already
   does. Manual rolling reset metadata is not used for a live-bound
   Antigravity entry because it does not describe the binding quota window.

5. **Documentation distinguishes the two paths.** Configuration comments and
   user-facing documentation will state that manual Antigravity token budgets
   govern status and direct advisory routing, while orchestrated inventory and
   dispatch are governed by exact live shared-quota admission.

## Risks / Trade-offs

- Operators may have relied on the indirect manual token cap as an extra
  orchestrated-usage limit. → The cap was not atomically enforced by admission
  and mixed incompatible units; this change makes that boundary explicit. A
  future orchestration-only budget should be modeled as its own admission
  policy rather than min-combined with provider fractions.
- Live provider quota can change during a worker because interactive use shares
  the same group. → Existing fresh probes, serialized reservations, terminal
  reconciliation and exhaustion quarantine continue to govern this volatility.
- Provider reset semantics are externally owned and may change. → Strict live
  evidence validation and fail-closed unmapped behavior remain unchanged; no
  reset duration or start time is inferred.

## Migration Plan

No data migration is required. Burn-ledger rows remain unchanged and visible.
The code change affects only newly assembled read-only inventory. Rollback is
a normal code revert; no persisted admission, reservation, usage or ledger
schema changes are introduced.
