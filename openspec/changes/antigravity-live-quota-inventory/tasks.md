# Tasks

## 1. Inventory behavior

- [x] 1.1 Change admission-governed Antigravity inventory entries with exact live shared-group bindings so frontier fraction, exhaustion and conservation metadata come only from live provider windows; verify with a unit test where the manual rolling ledger is exhausted but live Gemini quota is full.
- [x] 1.2 Preserve fail-closed behavior for live exhaustion, missing groups and unmapped models without inferring hosted capacity from manual burns; verify with unit tests for live-exhausted/manual-headroom and unmapped/manual-headroom cases.

## 2. Boundary documentation

- [x] 2.1 Update operator-facing configuration comments and README routing/capacity text to distinguish direct advisory manual budgets from orchestrated live-quota admission; verify the documented behavior matches the spec delta.

## 3. Integration verification

- [x] 3.1 Run `python3 -m unittest discover -s tests` and strict OpenSpec validation for this change plus canonical specs; verify both pass.
- [x] 3.2 Run a read-only live inventory/plan smoke check without launching a worker; verify Antigravity Gemini inventory reflects the fresh live quota fraction rather than the stale manual rolling exhaustion.

## Workflow follow-up

- Perform the required independent review workflow before publication.
- Archive the change after the project's review requirements are satisfied.
