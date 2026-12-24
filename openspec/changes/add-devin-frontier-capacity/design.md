## Context

The router already has the correct governance shape for hosted frontier
capacity: fresh shared-group probes, serialized admission, exact-once usage
evidence, exhaustion quarantine and no silent retry. Devin was excluded from
that shape because its free SWE variants require no quota and its metered
variants had no verified account-quota integration.

Current Devin CLI evidence shows a self-serve quota path. The account-status
response used by the CLI reports daily and weekly remaining percentages plus
reset timestamps. The local session journal records exact model identity and
per-message token metrics. These are sufficient to govern admission honestly
without knowing the unpublished absolute quota size: inventory uses remaining
fractions, unknown token conversion is labelled unknown, and reservations are
group-exclusive until post-termination probe evidence can supersede them.

## Goals / Non-Goals

Goals:

- expose selected Devin-hosted Claude/GPT frontier variants to phase routing;
- preserve the exact underlying vendor family for independence decisions;
- use fresh account-wide quota evidence immediately before launch;
- require final capacity admission for metered Devin frontier launches;
- measure local session token usage exactly once;
- classify explicit quota/usage-limit exhaustion distinctly;
- keep verified-free SWE variants outside metered admission.

Non-goals:

- treating on-demand credit balance as quota capacity;
- purchasing, auto-reloading or suggesting paid usage;
- claiming exact token-to-quota conversion when Devin does not publish it;
- using undocumented behavior to bypass plan limits;
- weakening review conservation, family independence or the frontier floor;
- supporting Enterprise ACU accounting in this change.

## Decisions

1. **Frontier inventory is explicit opt-in.** The Devin subscription config
   names the exact hosted model families eligible as frontier and maps each to
   its underlying vendor family. Discovery intersects that config with the
   live `devin models list --format json` catalog. Only ordinary effort
   variants (`low`, `medium`, `high`, `xhigh`, `max`) are candidates; Free,
   Fusion, Priority and Lightning/Ultrafast variants remain excluded. The
   verified-free SWE discovery path is unchanged.

2. **The account-wide self-serve quota is the shared group.** Eligible metered
   Devin frontier models bind to one integration/group pair,
   `devin` / `Devin self-serve quota`. Daily and weekly windows are independent
   window evidence under that group. Max-style accounts may omit the daily
   window only when the provider explicitly marks it hidden; missing weekly
   evidence is malformed. Remaining percentages are normalized to unrounded
   fractions and reset timestamps to epoch seconds.

3. **The status probe is read-only and secret-safe.** The probe reads Devin's
   local credentials file, sends the session token only to the recorded HTTPS
   Codeium/Devin service endpoint using the Connect JSON `GetUserStatus` RPC,
   and never writes, logs or includes the token in errors. Malformed auth,
   non-quota billing strategy, missing percent/reset evidence, unexpected
   response shape or network failure is unverifiable capacity. Overage balance
   is retained only as diagnostic evidence and never contributes headroom.

4. **Capacity admission is model-aware, not integration-wide.** Devin remains a
   single launcher integration, but only inventory entries marked as governed
   metered frontier capacity enter the metered admission path. Verified-free
   SWE entries keep `tier="swe"`, `source="swe"`, no quota group and no final
   admission requirement. The low-level launcher independently refuses a
   metered non-free Devin catalog model without final admission while allowing
   verified-free SWE exactly as before.

5. **Unknown conversion remains honest.** Devin publishes token-dependent
   pricing but not the absolute included quota units. Unless an operator later
   supplies measured conversion rates, cost estimates keep `quota_conversion:
   unknown`, window fractions are null, and admission is group-exclusive under
   the existing contract. Large noncritical unknown-conversion work defers.
   This is not a claim of zero cost; it is a serialized conservative admission
   against fresh included-quota fractions.

6. **Usage actuals come from distinct journal messages.** Devin's private
   SQLite journal can store the same logical assistant message more than once
   with identical metrics. Usage extraction therefore parses message metrics,
   dedupes by `message_id`, and sums input plus cache-creation tokens as input,
   cache-read tokens separately and output tokens separately. Missing or
   malformed metrics contribute nothing and never become zero-cost evidence.
   Raw counters are stored through the existing exactly-once usage observation
   path.

7. **Quota exhaustion is detected from bounded launch logs.** Unattended Devin
   review launches already capture stdout/stderr outside the checkout. Terminal
   reconciliation scans a bounded tail of those logs for the existing
   high-confidence usage-limit/quota patterns. Explicit matches become
   `capacity-exhausted`; bare 429/rate-limit text and ordinary process failure
   remain generic. The scan never treats model cost or credit prices alone as
   exhaustion evidence.

8. **No overage is capacity.** Positive, zero or negative on-demand credit
   balance is diagnostic only. Admission fractions come only from included
   daily/weekly quota windows. The router does not attempt to infer or depend
   on account spending-limit settings that the status RPC does not expose.

## Risks / Trade-offs

- The status RPC is undocumented and may change. Strict schema validation
  fails closed rather than guessing.
- Quota percentages may lag or round. Fresh probes, serialized reservations,
  post-termination invalidation and quarantine rules already exist for this
  volatility; this change reuses rather than weakens them.
- Unknown conversion is coarse. Group exclusivity prevents concurrent
  orchestrated overspending of the same headroom, but it cannot prove the
  absolute size of the first workload. The initial operator opt-in should use
  ordinary medium-effort frontier variants and small review scopes.
- Devin quota is shared with interactive Devin use outside the router. The
  fresh probe observes that use, but external consumption during a worker run
  can still change reality; this is the same volatility the admission contract
  is designed for, not a hidden assumption.
