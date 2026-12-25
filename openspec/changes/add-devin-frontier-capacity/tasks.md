## 1. Provider evidence

- [x] 1.1 Add a read-only Devin account-status probe using the local credentials and Connect JSON `GetUserStatus` RPC. Validate endpoint safety, quota billing strategy, daily/weekly remaining fractions, reset timestamps, plan evidence and model-config shape. Never log or persist credentials. Unit-test success, malformed fractions, missing windows, non-quota billing, network/HTTP failure and secret non-disclosure.
- [x] 1.2 Normalize the probe into `devin` / `Devin self-serve quota` shared-group evidence and exact model bindings. Test Pro daily+weekly evidence, Max-style hidden daily evidence, missing weekly evidence failing closed, and overage balance remaining diagnostic-only.
- [x] 1.3 Extend Devin model catalog parsing so ordinary non-free effort variants in explicitly configured frontier families are discoverable with exact uid, context, effort, cost evidence, capabilities, vendor family and frontier tier. Test Free SWE discovery remaining unchanged and Priority/Ultrafast/unconfigured families remaining excluded.

## 2. Inventory and routing

- [x] 2.1 Merge the live Devin quota probe into inventory only for configured metered frontier entries: assign the shared group/window evidence, frontier fraction and fixed-reset conservation metadata. Test probe failure removing metered frontier inventory without breaking free SWE inventory.
- [x] 2.2 Make metered-capacity decisions model-aware so verified-free Devin SWE phases do not enter admission while configured metered Devin frontier phases do. Test high review preview assigning a Devin-hosted openai/anthropic frontier model and implementation still assigning free SWE.
- [x] 2.3 Update routing/integration descriptions and user-facing documentation to state that Devin frontier capacity is included-quota-only and overage never counts.

## 3. Admission and launch enforcement

- [x] 3.1 Add a production fresh-quota probe path for Devin and route it through the existing probe cache/freshness policy. Test wrong-integration evidence, stale cache behavior, timeout and malformed response failing closed.
- [x] 3.2 Require valid final capacity admission in the low-level Devin launcher when the pinned catalog model is metered/non-free, while preserving the no-admission path for verified-free SWE. Test direct launcher refusal, mismatched admission binding and free SWE acceptance.
- [x] 3.3 Thread model-aware metered detection through dispatch, provisional admission, candidate selection, reselection and receipt validation. Test a metered Devin frontier review receiving serialized group-exclusive unknown-conversion admission and a free SWE implementation launch remaining exempt.

## 4. Usage and terminal reconciliation

- [x] 4.1 Extend Devin session probing to aggregate token metrics from distinct `message_id` rows in the private session journal, including input, cache-creation, cache-read and output counters. Test duplicate rows counting once, conflicting duplicate metrics degrading rather than inventing totals, malformed rows ignored and missing metrics never becoming zero.
- [x] 4.2 Scan bounded Devin stdout/stderr launch-log tails for high-confidence usage-limit/quota exhaustion and normalize matches as capacity-exhausted with reset evidence when present. Test explicit exhaustion, bare 429 remaining generic, absent logs remaining process-exit and bounded scan size.
- [x] 4.3 Verify close accounting records Devin terminal usage exactly once and invalidates cached quota evidence after consumed termination. Test unknown conversion remaining unconverted and post-terminal probe supersession following the existing reservation contract.

## 5. Verification

- [x] 5.1 Add/adjust unit tests across providers, inventory, capacity, launch, terminal and execute; run `python3 -m unittest discover -s tests`.
- [x] 5.2 Run strict OpenSpec validation for this change and canonical specs.
- [x] 5.3 Run a live read-only smoke check of the Devin status probe and catalog inventory without launching a metered worker; record remaining fractions but no secrets.
- [ ] 5.4 Perform the required independent review workflow before publication, then use the new governed path for the pending customer-platform frontier review.
