## Context

The phase-orchestration safety work made launches fail closed: exact model pins,
read-only boundaries, artifact binding and lost-receipt recovery are now in
place. The remaining operational gap is capacity. A launcher can be perfectly
pinned and still waste a large amount of hosted frontier quota if admission
bypasses inventory, if provider quota changes after planning, or if the worker
dies in a way the coordinator does not normalize. The observed Claude Opus
review failure is the canonical case: the stream preserved exact evidence, but
the attempt consumed shared third-party capacity, ended in `RESOURCE_EXHAUSTED`,
and produced no result artifact.

This change is deliberately additive. It does not weaken the phase matrix,
independence rules, read-only enforcement, artifact validation or checkpoint
semantics. It adds a capacity contract around those gates.

## Goals / Non-Goals

Goals:

- make every coordinator-initiated metered worker launch pass through explicit
  capacity admission;
- treat hosted provider quota as volatile shared-group evidence rather than a
  per-model static budget;
- reconcile dead workers without artifacts instead of waiting forever;
- distinguish capacity exhaustion from implementation failure;
- fail over only when replacement cannot duplicate externally visible or
  checkout effects;
- account for usage consumed by failed attempts;
- reduce repeated frontier review cost without reducing required independent
  coverage.

Non-goals:

- perfectly predicting provider quota or provider-side demand smoothing;
- paid API fallback, automatic overage or purchase suggestions;
- weakening critical-review family independence to gain capacity;
- automatic rewriting or discarding of a mutable worker's partial edits;
- treating local zero-comment reviews as coverage when their file selection was
  empty or excluded the relevant production files.

## Decisions

1. **Admission is a first-class pre-launch object.** Planning selections may
   be provisional, but instruction assembly completes before the serialized
   final admission decision opens. Launch-time quota evidence is authoritative:
   if it disagrees with a provisional record, the coordinator supersedes that
   record, re-evaluates eligibility and reservation, and binds the receipt only
   to the final admission version. The final record contains a stable admission
   ID/lineage, task/review identity, attempt, role, agent, catalog model,
   model family, hosting integration, quota group, probe timestamp, window
   fractions, estimated cost inputs, alternatives, blockers and instruction
   fingerprint. Production launch helpers require it for metered frontier
   launches. Admission decisions for the same shared group are serialized
   across all applicable windows and backed by bounded attempt-scoped
   reservations counted as consumed headroom in each window until worker
   termination. A reservation is released only when evidence proves no
   consumption; otherwise proven termination reconciles it exactly once against
   actual usage/probe evidence or a conservative reserved estimate. On a
   live-probe group, consuming a reservation invalidates cached probes predating
   termination, and a conservative local deduction is superseded by authoritative
   post-termination probe evidence or window reset. Running,
   ambiguous or unproven attempts never free headroom, and time alone never
   expires them; terminal zero-usage evidence, authoritative host proof or a
   recorded human resolution is required. Test seams inject fake
   admission explicitly through dependency injection; they are structurally
   unavailable as production config or environment overrides.

2. **Provider evidence is authoritative but hard errors override positive
   cache.** Live quota probes remain the preferred evidence because they see
   shared provider windows. They are cached only for a short configurable
   freshness interval, defaulting to seconds rather than minutes, and each
   probe has its own bounded timeout so a hung provider cannot hold a serialized
   group decision open indefinitely. A structured
   high-confidence exhaustion error creates a durable quota observation for
   the exact shared group. With reset evidence, that observation excludes the
   group until reset passes and a post-reset authoritative probe demonstrates
   capacity. Without reset evidence, lifting requires a probe-observed recovery
   transition or recorded human resolution; one lagging positive probe is not
   enough. This handles the common reality that demand-smoothed capacity can
   change faster than a probe cadence. A single admission pass may reuse one
   probe per group/window to avoid probe storms, but not across the freshness
   boundary or a consumed reservation's termination. Quarantine lifting evidence
   must post-date the exhaustion observation. Preview paths
   may read or probe capacity only in memory; they never persist admission,
   quarantine, usage or ledger state.

3. **Quota identity is the shared group, not the model id.** Antigravity's
   Claude and GPT labels may share one third-party group while Gemini uses
   another. Quota observations and quarantines key capacity by
   `(integration, provider group, window)`, while admission decisions serialize
   by `(integration, provider group)` across all applicable windows. Family
   independence remains a separate constraint: excluding a shared group can
   remove multiple families at once, but using a different group never by
   itself proves family independence.

4. **Cost is represented as evidence, not false precision.** The coordinator
   estimates input tokens, output reserve and review/diff size before launch.
   Provider-specific cost weights and token-to-quota conversion are optional
   configuration. If no calibrated conversion exists, the record says so and
   conservative banding applies. The estimate feeds the same eligibility and
   shortfall decision as measured window capacity rather than becoming a
   parallel advisory. Approval can unlock only the existing explicit opt-in
   band; it never converts the critical-only band into noncritical eligibility.
   When conversion is unknown, admission uses a configured bounded quota-fraction
   estimate, makes the reservation group-exclusive until terminal
   reconciliation, or defers; configured estimates are capped at 25 percent of
   a window per attempt and invalid values fail validation. Large noncritical
   work defers rather than creating zero-cost, unbounded or whole-group
   reservations by default. This
   avoids pretending that token totals are exact quota units while still
   preventing large noncritical work from using near-empty capacity by default.

5. **Terminal outcome is an integration-normalized contract.** Launch
   integrations expose `running`, `succeeded`, `failed`,
   `capacity-exhausted` or `ambiguous`, plus raw evidence references and usage
   counters when available. Antigravity parses terminal stream-json result
   events after init as well as before init. Devin uses terminal/process and
   session evidence. The reconciler consults this contract before deciding
   that an artifact-less attempt is merely waiting.

6. **Capacity exhaustion is not a correction.** A distinct terminal attempt
   outcome records quota exhaustion. It does not increment failure signatures
   or correction counters. The task returns to the same phase, defers, or
   waits for user input according to failover availability. Generic provider
   errors remain generic failures unless high-confidence capacity evidence is
   present. Bare HTTP 429 without explicit usage-limit or quota evidence is
   not sufficient classification evidence.

7. **Failover is effect-aware.** Read-only review/research can be retried
   automatically only after the stream/process is unambiguously terminal, no
   valid artifact exists, action evidence shows no externally visible mutation
   and the coordinator fingerprint proves the checkout is unchanged. Mutable
   implementation can be restarted automatically only when authoritative action
   plus checkout evidence proves no mutating action or externally visible
   effect. Any edits or uncertain effects move recovery to checkpointed handoff
   or human review. Replacement attempts use new attempt IDs and a bounded
   failover count. Failover lineage and counts are durable per task and phase
   across coordinator crashes and resume.

8. **Usage reconciliation is deduplicated and raw-first.** Stream/session
   usage counters are stored as raw provider evidence keyed by attempt and
   provider conversation/session. Terminal cumulative counters supersede
   partial observations for the same attempt/session, while reapplying
   identical terminal evidence is a no-op. Normalized entries are derived only
   when units are understood and update the same ledger used for window
   admission; otherwise usage remains visible as unconverted evidence.
   Reconciliation is idempotent across resumes. Failed attempts count because
   providers consume capacity even when no artifact is produced.

9. **Review scope is selected deliberately.** The coordinator builds a review
   coverage chain from exact prior artifacts. It chooses full architectural
   review for high-assurance or insufficiently covered work, focused delta
   review when a prior exact review plus a small delta is sufficient, and
   lower-cost independent review when it meets the configured assurance floor.
   That floor is conjunctive: required reviewer tier, family independence and
   final-revision coverage. Scope reduction never skips required re-review of
   a changed revision and never weakens tier, family independence, evidence
   binding or blocking rules. The review that satisfies completion is bound to
   the final revision; prior artifacts only reduce its scope. Every artifact
   states what it did and did not cover. OCR-style zero selections remain
   non-evidence for excluded production files.

10. **Configuration is bounded and validated with safe defaults.** Missing
    keys use quota freshness 30 seconds, probe timeout 10 seconds, failover
    count 1 per task/phase, artifact-settling grace 30 seconds,
    provider-neutral cost inputs and full review scope unless exact coverage
    supports reduction. Validated ranges are freshness 0-120 seconds, probe
    timeout 1-30 seconds, failover 0-3, grace 1-300 seconds and
    unknown-conversion estimates at most 25 percent per window/attempt. Invalid
    or out-of-range values fail validation rather than silently disabling the
    safety contract.

11. **Operators can see and resolve capacity deferral.** Deferred tasks and
    active/stale reservation blocks expose model, family, provider, group,
    window, reset evidence when known, cost class, rejected alternatives and
    next safe action. Human resolution identifies the attempt/reservation and
    supporting evidence. Abandoning a task ends dispatch without releasing
    active or ambiguous reservations. Opt-in is per phase or launch rather than
    a standing authorization.

## Data and state

Expected durable additions are additive coordinator tables or versioned JSON
evidence records for:

- capacity admissions;
- bounded capacity reservations keyed by integration, group, window and attempt;
- quota observations/quarantines keyed by integration, group and window;
- normalized terminal outcomes and raw usage evidence;
- failover lineage linking the exhausted attempt to its replacement attempt;
- review coverage-chain references.

The exact schema is implementation detail, but migrations must be versioned
and existing task databases must open without losing in-flight task state.

## Risks / Trade-offs

- **Probe inaccuracy:** provider quota can change after even a fresh probe.
  The design accepts this and treats hard runtime evidence as authoritative
  for subsequent admission.
- **Extra probe latency:** refreshing before launch adds a read-only provider
  call. The interval is short and configurable, but correctness beats speed.
- **False terminal classification:** integrations must only return terminal
  states from strong evidence. Ambiguity remains blocking rather than
  encouraging duplicate workers.
- **Over-conservative capacity use:** unknown cost conversion may defer work
  that could have fit. This is intentional; silent exhaustion and repeated
  large retries are worse.
- **Reservation complexity:** local serialization cannot prevent external
  users of the same subscription from consuming capacity. It prevents
  coordinator-managed tasks from racing each other, but only because running,
  ambiguous or unproven attempts keep their reserved headroom instead of
  freeing it early.
- **Reduced review scope:** delta chaining can become self-referential if
  artifacts are weak. Exact commit binding, findings, limitations and file
  coverage are mandatory inputs.

## Migration Plan

Implement behind additive schema/config changes. Existing completed tasks are
unchanged. In-flight attempts created before this feature use conservative
legacy handling: they may wait or block for reconciliation, but are not
retroactively reclassified without terminal evidence. Legacy review artifacts
without machine-readable coverage manifests are treated as insufficient
coverage evidence, not as corrupt completion artifacts. Rollback means
disabling automatic failover while preserving admission evidence and terminal
outcome reporting; no launch safety gate is removed.
