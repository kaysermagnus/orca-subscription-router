"""Capacity admission evidence records.

This module is deliberately limited to the durable admission contract introduced
by the capacity-aware failover schema. Admission decisions, reservations and
failover behavior are implemented in later workstreams; records written here are
strictly validated so malformed or unbound evidence fails closed.
"""

import json
import math
import re
import sqlite3
import time
import uuid

from . import contexts, providers
from .taskstore import write_transaction

ADMISSION_STATUSES = {"provisional", "final", "superseded", "rejected"}
COST_CLASSES = {"small", "medium", "large"}
QUOTA_CONVERSIONS = {"known", "unknown"}
MAX_UNKNOWN_CONVERSION_FRACTION = 0.25

ADMISSION_KEYS = {
    "id", "lineage_id", "version", "task_id", "attempt_id", "role",
    "agent", "model", "family", "integration", "quota_group", "windows",
    "probe_ts", "cost_estimate", "alternatives", "blockers",
    "instruction_fingerprint", "status",
}
REQUIRED_ADMISSION_KEYS = set(ADMISSION_KEYS)
COST_ESTIMATE_KEYS = {
    "instruction_tokens", "context_tokens", "diff_tokens", "output_reserve_tokens",
    "cost_class", "quota_conversion", "estimated_quota_fractions", "weights",
}
REQUIRED_COST_KEYS = set(COST_ESTIMATE_KEYS)
ALTERNATIVE_KEYS = {
    "agent", "model", "family", "integration", "quota_group", "rejected_reason",
}
FINGERPRINT_RE = re.compile(r"[0-9a-f]{64}\Z")


class CapacityValidationError(ValueError):
    """A capacity record is malformed, unbound or persistence-conflicting."""

    def __init__(self, problems):
        self.problems = list(problems)
        super().__init__("invalid capacity admission: " + "; ".join(self.problems))


def _nonempty_str(value):
    return isinstance(value, str) and bool(value.strip())


def _finite_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _nonnegative_int(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _jsonable(value):
    if value is None or isinstance(value, (str, bool)):
        return True
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return isinstance(value, int) or math.isfinite(value)
    if isinstance(value, list):
        return all(_jsonable(item) for item in value)
    if isinstance(value, dict):
        return all(isinstance(key, str) and _jsonable(item)
                   for key, item in value.items())
    return False


def _canonical_json(value):
    return json.dumps(value, sort_keys=True, allow_nan=False)




# --- cost estimation and fresh provider probes ---------------------------------


def _evidence_text(value):
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, sort_keys=True, default=str, allow_nan=False)
    except (TypeError, ValueError):
        return str(value)


def estimate_cost(prompt, evidence, role, capacity_policy, integration=None,
                  quota_group=None, windows=None):
    """Estimate conservative weighted work for one assembled launch.

    Token components are integer estimates, but quota conversion is explicitly
    marked unknown unless an operator supplies measured units for every admitted
    window. Missing per-window fractions are null rather than invented.
    """
    capacity_policy = capacity_policy if isinstance(capacity_policy, dict) else {}
    weights = dict(capacity_policy.get("cost_weights") or {})
    input_weight = weights.get("input_token", 1.0)
    context_weight = weights.get("context_token", 1.0)
    diff_weight = weights.get("diff_token", 1.0)
    output_weight = weights.get("output_token", 1.0)

    prompt = prompt or ""
    evidence = evidence if isinstance(evidence, dict) else {}
    instruction_tokens = contexts.estimate_tokens(prompt) if prompt else 0
    context_tokens = 0
    diff_tokens = 0
    for key, value in evidence.items():
        text = _evidence_text(value)
        if not text:
            continue
        if key == "diff":
            diff_tokens += contexts.estimate_tokens(text)
        else:
            context_tokens += contexts.estimate_tokens(text)
    output_reserve = capacity_policy.get("output_reserve_tokens", 4096)

    base_units = (instruction_tokens * input_weight
                  + context_tokens * context_weight
                  + diff_tokens * diff_weight
                  + output_reserve * output_weight)
    role_factor = weights.get(f"role:{role}", 1.0)
    provider_factor = weights.get(f"provider:{integration}", 1.0)
    weighted_units = base_units * role_factor * provider_factor

    thresholds = capacity_policy.get("cost_class_thresholds") or {"medium": 20000, "large": 80000}
    if weighted_units >= thresholds.get("large", 80000):
        cost_class = "large"
    elif weighted_units >= thresholds.get("medium", 20000):
        cost_class = "medium"
    else:
        cost_class = "small"

    window_names = list(windows or [])
    conversion_cfg = (((capacity_policy.get("quota_conversion_units_per_window") or {})
                       .get(integration) or {}).get(quota_group) or {})
    known = bool(window_names) and all(
        _finite_number(conversion_cfg.get(window)) and conversion_cfg.get(window) > 0
        for window in window_names)
    fractions = {}
    if known:
        for window in window_names:
            fractions[window] = weighted_units / conversion_cfg[window]
        conversion = "known"
    else:
        fallback = capacity_policy.get("unknown_conversion_fractions") or {}
        for window in window_names:
            fraction = fallback.get(window)
            fractions[window] = (float(fraction) if _finite_number(fraction)
                                 and 0 < fraction <= MAX_UNKNOWN_CONVERSION_FRACTION else None)
        conversion = "unknown"

    return {
        "instruction_tokens": instruction_tokens,
        "context_tokens": context_tokens,
        "diff_tokens": diff_tokens,
        "output_reserve_tokens": output_reserve,
        "cost_class": cost_class,
        "quota_conversion": conversion,
        "estimated_quota_fractions": fractions,
        "weights": weights,
    }


class QuotaProbeError(RuntimeError):
    """A fresh quota probe is unavailable, malformed or untrusted."""


class QuotaProbeCache:
    """Short-lived in-memory cache; never persisted into planning previews."""

    def __init__(self):
        self.entries = {}

    def get(self, integration, now, freshness_seconds):
        entry = self.entries.get(integration)
        if entry is None:
            return None
        probe_ts, evidence = entry
        age = now - probe_ts
        if 0 <= age <= freshness_seconds:
            return evidence
        return None

    def store(self, integration, evidence, now=None):
        probe_ts = evidence.get("probe_ts") if isinstance(evidence, dict) else None
        if not _finite_number(probe_ts) or probe_ts <= 0:
            probe_ts = now if _finite_number(now) else time.time()
        self.entries[integration] = (float(probe_ts), evidence)
        return evidence

    def invalidate(self, integration=None):
        if integration is None:
            self.entries.clear()
        else:
            self.entries.pop(integration, None)


def probe_antigravity_quota(timeout=10, probe_fn=providers.probe):
    """Fetch and normalize fresh Antigravity shared-quota evidence.

    Both subprocess reads share one monotonic deadline, so worst-case probe
    wall time is the configured timeout rather than twice it. The timestamp is
    taken immediately after the usage response, which is the volatile part of
    the evidence; the catalog read only supplies exact label bindings.
    """
    deadline = time.monotonic() + timeout

    def remaining():
        left = deadline - time.monotonic()
        if left <= 0:
            raise QuotaProbeError("fresh Antigravity quota probe exceeded its bounded timeout")
        return left

    try:
        catalog_payload = probe_fn(providers.orca(), "agent", "models", "--agent", "antigravity",
                                   timeout=remaining())
        result = catalog_payload["result"]
        if isinstance(result, dict):
            models = result["models"]
        else:
            models = next(a["models"] for a in result if a["agent"] == "antigravity")
        usage_payload = probe_fn("agy", "usage", timeout=remaining())
        usage_ts = time.time()
        groups = usage_payload["command"]["data"]["groups"]
        normalized = providers.normalize_antigravity_usage(models, groups)
        return {"integration": "antigravity", "probe_ts": usage_ts, **normalized}
    except QuotaProbeError:
        raise
    except Exception as exc:
        raise QuotaProbeError(f"fresh Antigravity quota probe failed: {exc or type(exc).__name__}") from exc


def probe_devin_quota(timeout=10, probe_fn=providers.devin_quota):
    """Fetch and normalize fresh Devin self-serve quota evidence."""
    try:
        normalized = probe_fn(timeout=timeout)
        return {"integration": "devin", **normalized}
    except providers.QuotaEvidenceError as exc:
        raise QuotaProbeError(f"fresh Devin quota probe failed: {exc}") from exc
    except Exception as exc:
        raise QuotaProbeError(f"fresh Devin quota probe failed: {exc or type(exc).__name__}") from exc


def probe_integration_quota(integration, timeout=10):
    """Dispatch a fresh quota probe for a supported metered integration."""
    if integration == "antigravity":
        return probe_antigravity_quota(timeout=timeout)
    if integration == "devin":
        return probe_devin_quota(timeout=timeout)
    raise QuotaProbeError(f"no production quota probe is verified for integration {integration}")


def fresh_quota_evidence(integration, cache, capacity_policy, probe_fn, now=None):
    """Return cached fresh evidence or perform one bounded live probe."""
    if integration not in ("antigravity", "devin"):
        raise QuotaProbeError(f"no production quota probe is verified for integration {integration}")
    now = time.time() if now is None else now
    freshness = (capacity_policy or {}).get("quota_freshness_seconds", 30)
    hit = cache.get(integration, now, freshness)
    if hit is not None:
        return hit
    timeout = (capacity_policy or {}).get("probe_timeout_seconds", 10)
    try:
        evidence = probe_fn(timeout=timeout)
    except QuotaProbeError:
        raise
    except Exception as exc:
        raise QuotaProbeError(f"fresh quota probe failed: {exc or type(exc).__name__}") from exc
    if not isinstance(evidence, dict) or evidence.get("integration") != integration:
        raise QuotaProbeError("fresh quota probe returned evidence for the wrong integration")
    if not isinstance(evidence.get("groups"), dict) or not isinstance(evidence.get("models"), dict):
        raise QuotaProbeError("fresh quota probe returned malformed group or model evidence")
    if not _finite_number(evidence.get("probe_ts")) or evidence["probe_ts"] <= 0:
        evidence = dict(evidence)
        evidence["probe_ts"] = now
    return cache.store(integration, evidence, now=now)

def _validate_windows(windows):
    problems = []
    if not isinstance(windows, dict) or not windows:
        return ["windows must be a non-empty object keyed by window name"]
    for name, evidence in windows.items():
        if not _nonempty_str(name):
            problems.append("windows keys must be non-empty strings")
            continue
        if not isinstance(evidence, dict):
            problems.append(f"windows.{name} must be an object")
            continue
        fraction = evidence.get("remaining_fraction")
        if not _finite_number(fraction) or not 0 <= fraction <= 1:
            problems.append(f"windows.{name}.remaining_fraction must be a number in 0..1")
        reset_ts = evidence.get("reset_ts")
        if reset_ts is not None and (not _finite_number(reset_ts) or reset_ts <= 0):
            problems.append(f"windows.{name}.reset_ts must be a positive number or null")
    return problems




def window_evidence_problems(windows):
    """Return structural problems for provider window evidence."""
    return _validate_windows(windows)


def _validate_weights(weights, prefix):
    problems = []
    if not isinstance(weights, dict):
        return [f"{prefix} must be an object of non-negative numeric weights"]
    for key, value in weights.items():
        if not _nonempty_str(key):
            problems.append(f"{prefix} keys must be non-empty strings")
        if not _finite_number(value) or value < 0:
            problems.append(f"{prefix}.{key} must be a non-negative finite number")
    return problems


def _validate_quota_fractions(fractions, conversion, window_names):
    if not isinstance(fractions, dict) or not fractions:
        return ["cost_estimate.estimated_quota_fractions must be a non-empty object keyed by window name"]
    problems = []
    for name, fraction in fractions.items():
        if not _nonempty_str(name):
            problems.append("cost_estimate.estimated_quota_fractions keys must be non-empty window names")
        elif window_names is not None and name not in window_names:
            problems.append(f"cost_estimate.estimated_quota_fractions.{name} is not an admitted window")
        if conversion == "known":
            if not _finite_number(fraction) or fraction <= 0:
                problems.append(
                    f"cost_estimate.estimated_quota_fractions.{name} must be positive for known conversion")
        elif conversion == "unknown" and fraction is not None:
            if not _finite_number(fraction) or not 0 < fraction <= MAX_UNKNOWN_CONVERSION_FRACTION:
                problems.append(
                    f"cost_estimate.estimated_quota_fractions.{name} for unknown conversion must be null or in (0, {MAX_UNKNOWN_CONVERSION_FRACTION}]")
    if window_names is not None:
        missing = sorted(window_names - set(fractions), key=str)
        if missing:
            problems.append("cost_estimate.estimated_quota_fractions missing windows: "
                            + ", ".join(map(str, missing)))
    return problems


def _validate_cost_estimate(cost, window_names=None):
    if not isinstance(cost, dict):
        return ["cost_estimate must be an object"]
    problems = []
    unknown = sorted(set(cost) - COST_ESTIMATE_KEYS, key=str)
    if unknown:
        problems.append("unknown cost_estimate keys: " + ", ".join(map(str, unknown)))
    missing = sorted(REQUIRED_COST_KEYS - set(cost))
    if missing:
        problems.append("missing cost_estimate keys: " + ", ".join(missing))
    for key in ("instruction_tokens", "context_tokens", "diff_tokens", "output_reserve_tokens"):
        if key in cost and not _nonnegative_int(cost[key]):
            problems.append(f"cost_estimate.{key} must be a non-negative integer")
    if cost.get("cost_class") not in COST_CLASSES:
        problems.append("cost_estimate.cost_class must be small, medium or large")
    conversion = cost.get("quota_conversion")
    if conversion not in QUOTA_CONVERSIONS:
        problems.append("cost_estimate.quota_conversion must be known or unknown")
    if "estimated_quota_fractions" in cost:
        problems.extend(_validate_quota_fractions(
            cost["estimated_quota_fractions"], conversion, window_names))
    if "weights" in cost:
        problems.extend(_validate_weights(cost["weights"], "cost_estimate.weights"))
    return problems


def _validate_alternatives(alternatives):
    if not isinstance(alternatives, list):
        return ["alternatives must be a list"]
    problems = []
    for index, alternative in enumerate(alternatives):
        prefix = f"alternatives[{index}]"
        if not isinstance(alternative, dict):
            problems.append(f"{prefix} must be an object")
            continue
        unknown = sorted(set(alternative) - ALTERNATIVE_KEYS, key=str)
        if unknown:
            problems.append(f"{prefix} has unknown keys: " + ", ".join(map(str, unknown)))
        missing = sorted(ALTERNATIVE_KEYS - set(alternative))
        if missing:
            problems.append(f"{prefix} is missing keys: " + ", ".join(missing))
        for key in sorted(ALTERNATIVE_KEYS & set(alternative)):
            value = alternative[key]
            if key in ("family", "quota_group"):
                if value is not None and not _nonempty_str(value):
                    problems.append(f"{prefix}.{key} must be null or a non-empty string")
            elif not _nonempty_str(value):
                problems.append(f"{prefix}.{key} must be a non-empty string")
    return problems


def validate_admission(record):
    """Return validation problems for a capacity-admission record."""
    if not isinstance(record, dict):
        return ["admission must be an object"]
    problems = []
    unknown = sorted(set(record) - ADMISSION_KEYS, key=str)
    if unknown:
        problems.append("unknown admission keys: " + ", ".join(map(str, unknown)))
    missing = sorted(REQUIRED_ADMISSION_KEYS - set(record))
    if missing:
        problems.append("missing admission keys: " + ", ".join(missing))

    for key in ("id", "lineage_id", "task_id", "attempt_id", "role", "agent",
                "model", "family", "integration", "quota_group"):
        if key in record and not _nonempty_str(record[key]):
            problems.append(f"{key} must be a non-empty string")
    version = record.get("version")
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        problems.append("version must be an integer >= 1")
    probe_ts = record.get("probe_ts")
    if not _finite_number(probe_ts) or probe_ts <= 0:
        problems.append("probe_ts must be a positive finite number")
    window_names = None
    if isinstance(record.get("windows"), dict) and record["windows"]:
        window_names = set(record["windows"])
    if "windows" in record:
        problems.extend(_validate_windows(record["windows"]))
        if not _jsonable(record["windows"]):
            problems.append("windows must be JSON serializable")
    if "cost_estimate" in record:
        problems.extend(_validate_cost_estimate(record["cost_estimate"], window_names))
        if not _jsonable(record["cost_estimate"]):
            problems.append("cost_estimate must be JSON serializable")
    if "alternatives" in record:
        problems.extend(_validate_alternatives(record["alternatives"]))
        if not _jsonable(record["alternatives"]):
            problems.append("alternatives must be JSON serializable")
    blockers = record.get("blockers")
    valid_blockers = (isinstance(blockers, list)
                      and all(_nonempty_str(b) for b in blockers))
    if not valid_blockers:
        problems.append("blockers must be a list of non-empty strings")
    fingerprint = record.get("instruction_fingerprint")
    if not isinstance(fingerprint, str) or not FINGERPRINT_RE.fullmatch(fingerprint):
        problems.append("instruction_fingerprint must be a lowercase sha256 hex digest")
    status = record.get("status")
    if status not in ADMISSION_STATUSES:
        problems.append("status must be provisional, final, superseded or rejected")
    elif valid_blockers and status == "final" and blockers:
        problems.append("final admissions cannot have blockers")
    elif valid_blockers and status == "rejected" and not blockers:
        problems.append("rejected admissions must record at least one blocker")
    return problems


def _binding_problems(db, record):
    problems = []
    task_id = record.get("task_id")
    attempt_id = record.get("attempt_id")
    if not _nonempty_str(task_id) or not _nonempty_str(attempt_id):
        return problems
    task = db.execute("SELECT id FROM tasks WHERE id=?", (task_id,)).fetchone()
    if task is None:
        problems.append(f"task_id {task_id} is not bound to a coordinator task")
    attempt = db.execute(
        "SELECT task_id, role, agent, model FROM attempts WHERE id=?", (attempt_id,)).fetchone()
    if attempt is None:
        problems.append(f"attempt_id {attempt_id} is not bound to a coordinator attempt")
        return problems
    if task is not None and attempt["task_id"] != task_id:
        problems.append("attempt_id belongs to a different task")
    for key in ("role", "agent", "model"):
        if attempt[key] != record.get(key):
            problems.append(f"{key} does not match the bound attempt")
    return problems


def _record_admission(db, record):
    problems = validate_admission(record)
    if not problems:
        problems = _binding_problems(db, record)
    if problems:
        raise CapacityValidationError(problems)
    try:
        db.execute("""INSERT INTO capacity_admissions
            (id, lineage_id, version, task_id, attempt_id, role, agent, model,
             family, integration, quota_group, windows, probe_ts, cost_estimate,
             alternatives, blockers, instruction_fingerprint, status, created_ts,
             superseded_by)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (record["id"], record["lineage_id"], record["version"], record["task_id"],
             record["attempt_id"], record["role"], record["agent"], record["model"],
             record["family"], record["integration"], record["quota_group"],
             _canonical_json(record["windows"]), record["probe_ts"],
             _canonical_json(record["cost_estimate"]),
             _canonical_json(record["alternatives"]),
             _canonical_json(record["blockers"]),
             record["instruction_fingerprint"], record["status"], time.time(), None))
    except sqlite3.IntegrityError as exc:
        raise CapacityValidationError([f"persistence rejected the admission: {exc}"]) from exc
    return record["id"]


def record_admission(db, record):
    """Validate and persist one capacity-admission version atomically."""
    with write_transaction(db):
        return _record_admission(db, record)




# --- exhaustion quarantine -------------------------------------------------------

# A probe reports functional exhaustion at or below this remaining fraction:
# demand-smoothing means real exhaustion may round slightly above zero, but
# corroboration evidence errs on the strict side because false corroboration
# is what makes premature lifting possible at all.
PROBE_EXHAUSTION_EPSILON = 1e-3

QUARANTINE_KINDS = ("exhaustion", "recovery", "lift", "human-resolution")


def _insert_observation(db, integration, quota_group, window, kind, observed_ts,
                        reset_ts, evidence, created_ts=None):
    if kind not in QUARANTINE_KINDS:
        raise CapacityValidationError([f"unknown quarantine observation kind {kind!r}"])
    db.execute("""INSERT INTO quota_observations
        (id, integration, quota_group, window, kind, observed_ts, reset_ts,
         evidence, created_ts)
        VALUES (?,?,?,?,?,?,?,?,?)""",
        ("obs-" + uuid.uuid4().hex[:20], integration, quota_group, window, kind,
         observed_ts, reset_ts, _canonical_json(evidence),
         observed_ts if created_ts is None else created_ts))


def record_exhaustion_observation(db, integration, quota_group, windows, evidence,
                                  reset_ts=None, now=None):
    """Record durable high-confidence exhaustion for one shared group.

    ``windows`` is the set of affected window names (typically the attempt's
    reservation windows). Re-recording the same attempt's exhaustion is a
    no-op so restart-safe close paths stay idempotent.
    """
    now = time.time() if now is None else now
    if not _nonempty_str(integration) or not _nonempty_str(quota_group):
        raise CapacityValidationError(["exhaustion observation requires integration and quota group"])
    if isinstance(windows, str) or not windows:
        raise CapacityValidationError(["exhaustion observation requires affected windows"])
    if not isinstance(evidence, dict) or not evidence:
        raise CapacityValidationError(["exhaustion observation requires supporting evidence"])
    if isinstance(reset_ts, dict):
        reset_map = dict(reset_ts)
    else:
        if reset_ts is not None and (not _finite_number(reset_ts) or reset_ts <= 0):
            raise CapacityValidationError(["exhaustion reset_ts must be a positive finite number"])
        reset_map = {w: reset_ts for w in windows}
    for value in reset_map.values():
        if value is not None and (not _finite_number(value) or value <= 0):
            raise CapacityValidationError(["exhaustion reset_ts must be a positive finite number"])

    def work():
        written = []
        for window in sorted(set(windows)):
            if not _nonempty_str(window):
                raise CapacityValidationError(["exhaustion observation window names must be non-empty"])
            attempt = evidence.get("attempt_id")
            if attempt:
                existing = db.execute("""SELECT id FROM quota_observations
                    WHERE integration=? AND quota_group=? AND window=? AND kind='exhaustion'
                    AND json_extract(evidence, '$.attempt_id')=?""",
                    (integration, quota_group, window, attempt)).fetchone()
                if existing is not None:
                    continue
            window_reset = reset_map.get(window)
            merged = dict(evidence)
            if window_reset is not None:
                merged["reset_ts"] = window_reset
            _insert_observation(db, integration, quota_group, window, "exhaustion",
                                now, window_reset, merged)
            written.append(window)
        return written

    return _write_transaction(db, work)


def _latest_observations(db, integration, quota_group):
    rows = db.execute("""SELECT * FROM quota_observations
        WHERE integration=? AND quota_group=? ORDER BY observed_ts, created_ts""",
        (integration, quota_group)).fetchall()
    by_window = {}
    for row in rows:
        by_window.setdefault(row["window"], []).append(row)
    return by_window


def evaluate_quarantine(db, integration, quota_group, windows, probe_ts, now=None):
    """Evaluate shared-group exhaustion quarantine against fresh probe evidence.

    Returns ``None`` when the group is clear. Otherwise returns blocker
    evidence naming the group, the affected windows, reset evidence and the
    next safe action. Lifting rules, per the spec:

    - with reset evidence: excluded until reset has passed AND the current
      probe is post-reset AND shows capacity;
    - without reset evidence: excluded until a probe-observed recovery
      transition (post-exhaustion probe corroboration of exhaustion followed
      by probe-observed capacity) or a recorded human resolution;
    - all lifting evidence must post-date the exhaustion observation.
    """
    now = time.time() if now is None else now
    observations = _latest_observations(db, integration, quota_group)
    if not observations:
        return None
    blocked = []
    cleared = []

    def analyze(rows):
        latest_exhaustion = None
        lift_ts = None
        human_ts = None
        corroboration_ts = None
        recovery_ts = None
        for row in rows:
            kind = row["kind"]
            if kind == "exhaustion":
                evidence = {}
                try:
                    evidence = json.loads(row["evidence"] or "{}")
                except (TypeError, json.JSONDecodeError):
                    evidence = {}
                if evidence.get("probe_corroboration"):
                    if latest_exhaustion is not None and row["observed_ts"] > latest_exhaustion["observed_ts"]:
                        corroboration_ts = row["observed_ts"]
                else:
                    latest_exhaustion = row
                    corroboration_ts = None
            elif kind == "human-resolution":
                # Only resolutions recorded against the exhaustion itself lift
                # quarantine; reservation bookkeeping resolutions (release,
                # supersede, dismiss) say nothing about shared-group recovery.
                evidence = {}
                try:
                    evidence = json.loads(row["evidence"] or "{}")
                except (TypeError, json.JSONDecodeError):
                    evidence = {}
                if evidence.get("lifts_exhaustion"):
                    human_ts = row["observed_ts"]
            elif kind == "lift":
                lift_ts = row["observed_ts"]
            elif kind == "recovery":
                recovery_ts = row["observed_ts"]
        return {
            "exhaustion": latest_exhaustion,
            "corroboration_ts": corroboration_ts,
            "human_ts": human_ts,
            "lift_ts": lift_ts,
            "recovery_ts": recovery_ts,
        }

    writes = []
    for window, rows in sorted(observations.items()):
        state = analyze(rows)
        exhaustion = state["exhaustion"]
        if exhaustion is None:
            continue
        obs_ts = exhaustion["observed_ts"]
        # anything already lifted or recovered after the exhaustion stays clear
        if state["lift_ts"] and state["lift_ts"] > obs_ts:
            continue
        if state["recovery_ts"] and state["recovery_ts"] > obs_ts:
            continue
        window_evidence = (windows or {}).get(window) or {}
        remaining = window_evidence.get("remaining_fraction")
        probe_shows_capacity = (_finite_number(remaining)
                                and remaining > PROBE_EXHAUSTION_EPSILON
                                and _finite_number(probe_ts) and probe_ts > obs_ts)
        try:
            exhaustion_evidence = json.loads(exhaustion["evidence"] or "{}")
        except (TypeError, json.JSONDecodeError):
            exhaustion_evidence = {}
        reset_ts = exhaustion["reset_ts"] or exhaustion_evidence.get("reset_ts")
        if _finite_number(reset_ts) and reset_ts > 0:
            # reset-evidence path: reset passage plus a post-reset capacity probe
            if now > reset_ts and _finite_number(probe_ts) and probe_ts > reset_ts and probe_shows_capacity:
                writes.append((window, "lift", now, None, {
                    "reason": "reset passed and a post-reset authoritative probe shows capacity",
                    "exhaustion_observed_ts": obs_ts, "reset_ts": reset_ts, "probe_ts": probe_ts,
                }))
                cleared.append(window)
                continue
            blocked.append({
                "window": window, "reset_ts": reset_ts, "exhaustion_observed_ts": obs_ts,
                "detail": ("reset has not passed" if now <= reset_ts else
                           "waiting for a post-reset authoritative probe showing capacity"),
            })
            continue
        # no reset evidence: recorded human resolution of the exhaustion lifts
        if state["human_ts"] and state["human_ts"] > obs_ts:
            continue
        # no reset evidence: probe-observed recovery transition required
        if (probe_shows_capacity and state["corroboration_ts"]
                and state["corroboration_ts"] > obs_ts
                and probe_ts > state["corroboration_ts"]):
            writes.append((window, "recovery", now, None, {
                "reason": "probe-observed recovery transition: exhaustion corroborated "
                          "by probe, later probe shows capacity",
                "exhaustion_observed_ts": obs_ts,
                "corroboration_ts": state["corroboration_ts"], "probe_ts": probe_ts,
            }))
            cleared.append(window)
            continue
        if (not probe_shows_capacity and _finite_number(remaining)
                and remaining <= PROBE_EXHAUSTION_EPSILON
                and _finite_number(probe_ts) and probe_ts > obs_ts):
            # a post-exhaustion probe still seeing depletion corroborates the
            # exhaustion; once corroborated, later capacity can complete the transition
            already = state["corroboration_ts"] is not None
            if not already:
                writes.append((window, "exhaustion", probe_ts, None, {
                    "probe_corroboration": True, "exhaustion_observed_ts": obs_ts,
                    "probe_ts": probe_ts, "remaining_fraction": remaining,
                }))
        blocked.append({
            "window": window, "reset_ts": None, "exhaustion_observed_ts": obs_ts,
            "detail": ("probe-observed recovery transition required; a single "
                       "positive probe cannot lift quarantine"),
        })

    if writes or blocked:
        def work():
            for window, kind, ts, reset_ts, evidence in writes:
                _insert_observation(db, integration, quota_group, window, kind, ts,
                                    reset_ts, evidence, created_ts=now)
        if writes:
            _write_transaction(db, work)
    if not blocked:
        return None
    return {
        "quota_group": quota_group,
        "windows": blocked,
        "detail": ("shared quota group quarantined by high-confidence exhaustion evidence: "
                   + "; ".join(f"{b['window']}: {b['detail']}" for b in blocked)),
    }


# --- serialized admission and reservation reconciliation -------------------------

COUNTED_RESERVATION_STATUSES = ("active", "reconciled")
HUMAN_RESOLUTIONS = {"release-zero-usage", "supersede-consumption", "dismiss-inconsistent"}
_UNSET = object()


class CapacityAdmissionRejected(ValueError):
    """A serialized admission cannot fit the group's effective headroom."""

    def __init__(self, blockers):
        self.blockers = list(blockers)
        super().__init__("capacity admission rejected: " + "; ".join(self.blockers))


class CapacityReservationError(ValueError):
    """Reservation evidence is malformed, conflicting or cannot be reconciled."""


def _write_transaction(db, work):
    with write_transaction(db):
        return work()


def _decode_row_evidence(row, row_kind="reservation"):
    try:
        evidence = json.loads(row["evidence"] or "{}")
    except (TypeError, json.JSONDecodeError) as exc:
        raise CapacityReservationError(
            [f"stored {row_kind} {row['id']} has malformed evidence"]) from exc
    if not isinstance(evidence, dict):
        raise CapacityReservationError(
            [f"stored {row_kind} {row['id']} evidence must be an object"])
    return evidence


def _update_reservation_status(db, row, status, updates, now, reserved_fraction=_UNSET,
                               exclusive=_UNSET, malformed_ok=False):
    try:
        evidence = _decode_row_evidence(row)
    except CapacityReservationError as exc:
        if not malformed_ok:
            raise
        evidence = {
            "malformed_prior_evidence": row["evidence"],
            "malformed_evidence_error": str(exc),
        }
    evidence.update(updates)
    evidence["status_changed_ts"] = now
    sets = ["status=?", "updated_ts=?", "evidence=?", "resolution=COALESCE(?, resolution)"]
    values = [status, now, _canonical_json(evidence), updates.get("resolution")]
    if reserved_fraction is not _UNSET:
        sets.append("reserved_fraction=?")
        values.append(reserved_fraction)
    if exclusive is not _UNSET:
        sets.append("exclusive=?")
        values.append(exclusive)
    values.extend([row["id"], row["status"]])
    cursor = db.execute(
        "UPDATE capacity_reservations SET " + ", ".join(sets) + " WHERE id=? AND status=?",
        values)
    if cursor.rowcount != 1:
        raise CapacityReservationError(
            [f"reservation {row['id']} changed concurrently during reconciliation"])


def _supersede_reconciled_by_probe(db, integration, quota_group, windows, probe_ts, now):
    if not _finite_number(probe_ts) or probe_ts <= 0:
        raise CapacityValidationError(["probe_ts must be a positive finite number"])
    rows = db.execute("""SELECT * FROM capacity_reservations
        WHERE integration=? AND quota_group=? AND status='reconciled'""",
        (integration, quota_group)).fetchall()
    changed = 0
    for row in rows:
        evidence = _decode_row_evidence(row)
        terminal_ts = evidence.get("terminal_ts")
        window_evidence = (windows or {}).get(row["window"]) or {}
        reset_ts = window_evidence.get("reset_ts")
        post_terminal = (_finite_number(terminal_ts) and probe_ts > terminal_ts)
        # A window reset ends the window instance a deduction was charged
        # against, so it supersedes only consumption proven terminal inside the
        # pre-reset window. Consumption after the reset belongs to the live
        # window and must never be cleared by the reset boundary; a missing
        # terminal timestamp proves nothing at all.
        post_reset = (_finite_number(terminal_ts) and _finite_number(reset_ts)
                      and terminal_ts <= reset_ts and now > reset_ts)
        if not (post_terminal or post_reset):
            continue
        reason = "post-termination probe" if post_terminal else "window reset"
        _update_reservation_status(db, row, "superseded", {
            "supersede_reason": reason,
            "superseded_by_probe_ts": probe_ts,
        }, now)
        changed += 1
    return changed


def supersede_reconciled_by_probe(db, integration, quota_group, windows, probe_ts, now=None):
    """Supersede conservative deductions once authoritative evidence includes usage."""
    now = time.time() if now is None else now
    return _write_transaction(
        db, lambda: _supersede_reconciled_by_probe(
            db, integration, quota_group, windows, probe_ts, now))


def _evaluate_headroom(db, integration, quota_group, windows, probe_ts, now):
    _supersede_reconciled_by_probe(db, integration, quota_group, windows, probe_ts, now)
    quarantine = evaluate_quarantine(db, integration, quota_group, windows, probe_ts, now)
    rows = db.execute("""SELECT * FROM capacity_reservations
        WHERE integration=? AND quota_group=? AND status IN ('active','reconciled')""",
        (integration, quota_group)).fetchall()
    by_window = {}
    blockers = []
    exclusive_ids = sorted({row["id"] for row in rows
                            if row["exclusive"] or row["reserved_fraction"] is None})
    for reservation_id in exclusive_ids:
        blockers.append(f"group-exclusive or unknown-consumption reservation is active: {reservation_id}")
    for window, evidence in (windows or {}).items():
        provider_remaining = evidence.get("remaining_fraction")
        reserved = 0.0
        reservation_ids = []
        for row in rows:
            if row["window"] != window or row["exclusive"] or row["reserved_fraction"] is None:
                continue
            reserved += row["reserved_fraction"]
            reservation_ids.append(row["id"])
        effective = provider_remaining - reserved if _finite_number(provider_remaining) else None
        by_window[window] = {
            "provider_remaining": provider_remaining,
            "reserved": reserved,
            "effective_remaining": effective,
            "reset_ts": evidence.get("reset_ts"),
            "reservations": reservation_ids,
        }
    if quarantine is not None:
        blockers.append(quarantine["detail"])
    return {
        "windows": by_window,
        "blockers": blockers,
        "quarantine": quarantine,
        "counted_reservations": [dict(row) for row in rows],
    }


def _fit_blockers(headroom, cost_estimate):
    blockers = list(headroom["blockers"])
    fractions = (cost_estimate or {}).get("estimated_quota_fractions") or {}
    unknown_exclusive = any(fractions.get(window) is None for window in headroom["windows"])
    if unknown_exclusive and headroom["counted_reservations"]:
        blockers.append("unknown-conversion group-exclusive admission cannot overlap existing reservations")
    for window, state in headroom["windows"].items():
        effective = state["effective_remaining"]
        estimate = fractions.get(window)
        if effective is None:
            blockers.append(f"missing usable provider remaining fraction for {window}")
            continue
        if effective <= 0:
            blockers.append(f"window {window} has no usable provider headroom")
            continue
        if estimate is None:
            continue
        if estimate > effective + 1e-12:
            blockers.append(
                f"insufficient {window} headroom: estimated {estimate:.6f}, effective {effective:.6f}")
    return blockers


def _check_finalize_lineage(db, record, supersedes):
    problems = []
    if supersedes is not None:
        old = db.execute("SELECT * FROM capacity_admissions WHERE id=?",
                         (supersedes,)).fetchone()
        if old is None:
            problems.append(f"supersedes admission {supersedes} does not exist")
        else:
            if old["lineage_id"] != record["lineage_id"]:
                problems.append("superseded admission belongs to a different lineage")
            if old["status"] != "provisional":
                problems.append("only a provisional admission can be superseded at launch finalization")
            if record["version"] != old["version"] + 1:
                problems.append("final admission version must be the next lineage version")
    latest = db.execute("""SELECT MAX(version) v FROM capacity_admissions
                           WHERE lineage_id=?""", (record["lineage_id"],)).fetchone()["v"]
    if latest is None:
        if record["version"] != 1:
            problems.append("first admission lineage version must be 1")
    elif record["version"] != latest + 1:
        problems.append("admission lineage versions must increment without gaps")
    return problems


def _create_reservations(db, record, now):
    fractions = record["cost_estimate"]["estimated_quota_fractions"]
    exclusive_admission = any(fractions.get(window) is None for window in record["windows"])
    ids = []
    for window in sorted(record["windows"]):
        fraction = fractions.get(window)
        if fraction is not None and (not _finite_number(fraction)
                                     or not 0 < fraction <= 1):
            raise CapacityReservationError(
                [f"reservation fraction for {window} must be null or in (0, 1]"])
        reservation_id = f"res-{record['id']}-{window}"
        evidence = {
            "estimated_fraction": fraction,
            "quota_conversion": record["cost_estimate"].get("quota_conversion"),
            "exclusive_reason": ("unknown-conversion" if exclusive_admission else None),
        }
        try:
            db.execute("""INSERT INTO capacity_reservations
                (id, admission_id, task_id, attempt_id, integration, quota_group, window,
                 reserved_fraction, exclusive, status, created_ts, updated_ts, evidence)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (reservation_id, record["id"], record["task_id"], record["attempt_id"],
                 record["integration"], record["quota_group"], window, fraction,
                 1 if exclusive_admission else 0, "active", now, now,
                 _canonical_json(evidence)))
        except sqlite3.IntegrityError as exc:
            raise CapacityReservationError(
                [f"persistence rejected reservation {reservation_id}: {exc}"]) from exc
        ids.append(reservation_id)
    return ids




def evaluate_capacity_fit(db, integration, quota_group, windows, cost_estimate, probe_ts, now=None):
    """Evaluate serialized group fit without creating an admission.

    This maintenance evaluation may supersede reconciled deductions when the
    supplied probe/reset evidence authorizes it, but it never reserves capacity.
    Final admission re-evaluates inside the serialized write transaction.
    """
    now = time.time() if now is None else now
    problems = _validate_windows(windows)
    window_names = set(windows) if isinstance(windows, dict) else None
    problems.extend(_validate_cost_estimate(cost_estimate, window_names))
    if not _nonempty_str(integration) or not _nonempty_str(quota_group):
        problems.append("integration and quota_group must be non-empty strings")
    if problems:
        raise CapacityValidationError(problems)

    def work():
        headroom = _evaluate_headroom(db, integration, quota_group, windows, probe_ts, now)
        return {"headroom": headroom, "blockers": _fit_blockers(headroom, cost_estimate)}

    return _write_transaction(db, work)


def finalize_admission(db, record, supersedes=None, now=None, eligibility=None):
    """Serialize, persist and reserve a final admission in one write transaction.

    The headroom check, provisional supersession, final admission insert and all
    per-window reservation inserts are atomic. SQLite's immediate write lock is
    the serialization point for concurrent coordinators using the same group.
    ``eligibility`` is an optional callback receiving the locked headroom; its
    returned blockers are enforced inside the same transaction, so policy gates
    such as band eligibility cannot race concurrent admissions.
    """
    now = time.time() if now is None else now
    problems = validate_admission(record)
    if record.get("status") != "final":
        problems.append("finalize_admission requires a final admission record")
    if problems:
        raise CapacityValidationError(problems)

    def work():
        lineage_problems = _check_finalize_lineage(db, record, supersedes)
        if lineage_problems:
            raise CapacityValidationError(lineage_problems)
        headroom = _evaluate_headroom(db, record["integration"], record["quota_group"],
                                      record["windows"], record["probe_ts"], now)
        blockers = _fit_blockers(headroom, record["cost_estimate"])
        if not blockers and eligibility is not None:
            extra = eligibility(headroom)
            if extra:
                blockers.extend(extra)
        if blockers:
            raise CapacityAdmissionRejected(blockers)
        if supersedes is not None:
            cursor = db.execute("""UPDATE capacity_admissions
                SET status='superseded', superseded_by=?
                WHERE id=? AND status='provisional'""", (record["id"], supersedes))
            if cursor.rowcount != 1:
                raise CapacityValidationError(
                    [f"provisional admission {supersedes} was not superseded exactly once"])
        admission_id = _record_admission(db, record)
        reservation_ids = _create_reservations(db, record, now)
        return {"admission_id": admission_id, "reservation_ids": reservation_ids,
                "headroom": headroom}

    return _write_transaction(db, work)


def _usage_counter(counters, key):
    value = (counters or {}).get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    try:
        if not math.isfinite(value):
            return 0.0
    except (OverflowError, TypeError):
        # ints too large to convert are corrupt evidence, not consumption
        return 0.0
    return max(0.0, float(value))


def weighted_usage_units(counters, weights):
    """Weighted provider units for raw token counters.

    Mirrors the admission-estimate unit semantics so conversion rates are
    consistent between estimate and actuals: input-side tokens (input and
    cache creation) weight as input; cache reads are a separate category with
    their own configurable weight (defaulting conservatively to the input
    weight, since undercounting measured consumption is the fail-unsafe
    direction); generation-side tokens (output and thinking) weight as
    output. Role/provider estimation factors do NOT apply — they model
    estimation uncertainty, and actuals are measured.
    Unrecognized counter keys never contribute: inventing semantics for
    unknown units is exactly the unconverted-evidence failure mode."""
    input_weight = weights.get("input_token", 1.0)
    output_weight = weights.get("output_token", 1.0)
    cache_read_weight = weights.get("cache_read_token", input_weight)
    units = 0.0
    units += (_usage_counter(counters, "input_tokens")
              + _usage_counter(counters, "cache_creation_tokens")) * input_weight
    units += _usage_counter(counters, "cache_read_tokens") * cache_read_weight
    units += (_usage_counter(counters, "output_tokens")
              + _usage_counter(counters, "thinking_tokens")) * output_weight
    return units


def usage_window_fractions(units, conversion_cfg, windows):
    """Window fractions for weighted units; None unless every window's rate
    is configured positive — partial conversion would undercount the rest."""
    if not windows:
        return None
    rates = {}
    for window in windows:
        rate = (conversion_cfg or {}).get(window)
        if not _finite_number(rate) or rate <= 0:
            return None
        rates[window] = rate
    fractions = {window: min(1.0, units / rates[window]) for window in windows}
    # clamp at 1.0: no window can be more than fully consumed, and an
    # unclamped over-unit fraction would fail reconciliation validation and
    # wedge the close path — full consumption is the conservative reading.
    # the other bound is validation failure too: a fraction underflowing to
    # 0.0 (absurd weight/rate magnitude combinations) is unconvertible
    # evidence, not consumption — the reservation estimate stands
    if any(fraction <= 0 for fraction in fractions.values()):
        return None
    return fractions


def record_usage_observations(db, attempt_id, integration, quota_group, session_identity,
                              terminal_usage=None, partial_usage=None,
                              capacity_policy=None, now=None):
    """Persist raw provider usage counters for one attempt idempotently.

    Keyed by attempt plus provider session identity and kind. Terminal
    cumulative counters are the only authoritative consumption evidence:
    agy step-level usage is per-step (not session-cumulative), so partial
    observations can never reconstruct session consumption — they are raw
    operator evidence only, never normalized into the admission ledger.
    Normalizing incomplete evidence would let a single step's counters
    replace the conservative reservation estimate downward, which is the
    fail-unsafe direction.

    Reapplying identical terminal evidence is a true no-op: the first
    application's conversion decision is immutable, and the durable row's
    stored fractions are returned so a crashed close can still reconcile.
    A conflicting terminal rewrite is evidence corruption — durable counters
    are never silently rewritten and no fractions are produced. Unknown
    conversion remains visible unconverted evidence — never zero cost."""
    now = time.time() if now is None else now
    if not _nonempty_str(session_identity):
        # per-attempt stable fallback: a shared placeholder would let the same
        # attempt's rows key differently across applications as scan evidence
        # arrives (supersession split), while distinct attempts must never
        # collapse onto one another — the attempt id is the correct grain
        session_identity = "attempt:" + str(attempt_id)
    for label, counters in (("terminal_usage", terminal_usage), ("partial_usage", partial_usage)):
        if counters is not None and not isinstance(counters, dict):
            raise CapacityReservationError([label + " must be an object of raw counters"])
        if isinstance(counters, dict) and not _jsonable(counters):
            raise CapacityReservationError([label + " must be JSON serializable"])

    result = {"conversion": None, "usage_fractions": None, "terminal_id": None,
              "partial_id": None, "superseded": False, "conflict": False}

    def upsert(kind, counters):
        existing = db.execute("""SELECT * FROM usage_observations
            WHERE attempt_id=? AND session_identity=? AND kind=?""",
            (attempt_id, session_identity, kind)).fetchone()
        if existing is not None:
            return existing, False
        row_id = "uso-" + uuid.uuid4().hex[:16]
        db.execute("""INSERT INTO usage_observations
            (id, attempt_id, integration, quota_group, session_identity, kind,
             counters, conversion, normalized, observed_ts, superseded_by, created_ts)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (row_id, attempt_id, integration, quota_group, session_identity, kind,
             _canonical_json(counters), "pending", None, now, None, now))
        return {"id": row_id}, True

    def work():
        terminal_row = None
        if isinstance(terminal_usage, dict) and terminal_usage:
            terminal_row, inserted = upsert("terminal-cumulative", terminal_usage)
            result["terminal_id"] = terminal_row["id"]
            if not inserted:
                durable_counters = json.loads(terminal_row["counters"])
                if durable_counters != terminal_usage:
                    # conflicting terminal counters are evidence corruption:
                    # the durable row keeps its original counters and whatever
                    # conversion the first application decided — never silently
                    # rewritten, never normalized from the conflicting input
                    result["conflict"] = True
                    result["conversion"] = terminal_row["conversion"]
                    return result
                # identical reapplication is a true no-op: the first
                # application's decision is immutable; return the durable
                # state so a crashed close can still reconcile exactly once.
                # first complete any supersession bookkeeping a crash between
                # the terminal insert and the supersession update left undone —
                # idempotent, so a fully-applied first pass is unaffected
                db.execute("""UPDATE usage_observations SET superseded_by=?
                    WHERE attempt_id=? AND kind='partial'
                      AND superseded_by IS NULL""",
                    (terminal_row["id"], attempt_id))
                result["conversion"] = terminal_row["conversion"]
                normalized = terminal_row["normalized"]
                if terminal_row["conversion"] == "normalized" and normalized:
                    try:
                        result["usage_fractions"] = (json.loads(normalized) or {}).get("fractions")
                    except (TypeError, json.JSONDecodeError):
                        result["usage_fractions"] = None
                return result

        if isinstance(partial_usage, dict) and partial_usage:
            partial_row, partial_inserted = upsert("partial", partial_usage)
            result["partial_id"] = partial_row["id"]
            # partials are raw evidence only: roll the counters forward for
            # operator visibility, but never normalize per-step deltas. the
            # existing-row branch is a sqlite3.Row — no .get(); the insert
            # branch needs no roll-forward because the counters just landed
            if not partial_inserted:
                durable_partial = partial_row["counters"]
                if durable_partial and json.loads(durable_partial) != partial_usage:
                    db.execute("""UPDATE usage_observations SET counters=?, observed_ts=?
                        WHERE id=? AND superseded_by IS NULL""",
                        (_canonical_json(partial_usage), now, partial_row["id"]))
            db.execute("""UPDATE usage_observations SET conversion='unconverted'
                WHERE id=? AND conversion='pending'""", (partial_row["id"],))
            # R2-F9: report the durable conversion state — never None, so close
            # evidence never contradicts the row
            result["conversion"] = "unconverted"

        # supersession is evidence hygiene: once a terminal cumulative row
        # exists for the attempt/session, partial rows are redundant —
        # including partials that arrive after the terminal
        terminal_for_supersession = terminal_row
        if terminal_for_supersession is None:
            terminal_for_supersession = db.execute("""SELECT * FROM usage_observations
                WHERE attempt_id=? AND kind='terminal-cumulative'
                ORDER BY observed_ts DESC LIMIT 1""", (attempt_id,)).fetchone()
        if terminal_for_supersession is not None:
            # one attempt is one provider session: partial rows keyed under the
            # per-attempt fallback (scan evidence arriving late) belong to the
            # same session as the terminal row — supersede them all
            db.execute("""UPDATE usage_observations SET superseded_by=?
                WHERE attempt_id=? AND kind='partial' AND superseded_by IS NULL""",
                (terminal_for_supersession["id"], attempt_id))
            if db.execute("SELECT changes()").fetchone()[0]:
                result["superseded"] = True

        if terminal_row is None:
            return result

        # first application of terminal cumulative evidence: normalize once
        windows = [r["window"] for r in db.execute(
            "SELECT DISTINCT window FROM capacity_reservations WHERE attempt_id=?",
            (attempt_id,)).fetchall()]
        weights = (capacity_policy or {}).get("cost_weights") or {}
        conversion_cfg = ((((capacity_policy or {}).get("quota_conversion_units_per_window") or {})
                           .get(integration) or {}).get(quota_group) or {})
        units = weighted_usage_units(terminal_usage, weights)
        fractions = usage_window_fractions(units, conversion_cfg, windows)
        if fractions is not None and units > 0 and math.isfinite(units):
            normalized = {"weighted_units": units, "fractions": fractions,
                          "source_counters": terminal_usage}
            db.execute("""UPDATE usage_observations SET conversion='normalized', normalized=?
                WHERE id=?""", (_canonical_json(normalized), terminal_row["id"]))
            result["conversion"] = "normalized"
            result["usage_fractions"] = fractions
        else:
            db.execute("""UPDATE usage_observations SET conversion='unconverted'
                WHERE id=? AND conversion='pending'""", (terminal_row["id"],))
            result["conversion"] = "unconverted"
        return result

    return _write_transaction(db, work)


def reconcile_attempt_reservations(db, attempt_id, terminal, zero_usage=False,
                                   proof=None, terminal_ts=None, now=None,
                                   probe_cache=None, usage_fractions=None):
    """Reconcile active reservations for one attempt idempotently and exactly once."""
    now = time.time() if now is None else now
    terminal_ts = now if terminal_ts is None else terminal_ts
    if terminal and (not _finite_number(terminal_ts) or terminal_ts <= 0):
        raise CapacityReservationError(["terminal_ts must be a positive finite number"])
    if usage_fractions is not None:
        if not isinstance(usage_fractions, dict):
            raise CapacityReservationError(["usage_fractions must be an object keyed by window"])
        for window, fraction in usage_fractions.items():
            if not _nonempty_str(window):
                raise CapacityReservationError(["usage_fractions keys must be non-empty windows"])
            if not _finite_number(fraction) or not 0 < fraction <= 1:
                raise CapacityReservationError(
                    [f"usage_fractions.{window} must be in (0, 1]"])

    def work():
        rows = db.execute("""SELECT * FROM capacity_reservations
            WHERE attempt_id=? ORDER BY window""", (attempt_id,)).fetchall()
        if not rows:
            return {"status": "no-reservations", "changed": 0, "integration": None}
        active = [row for row in rows if row["status"] == "active"]
        if not active:
            return {"status": "already-terminal", "changed": 0,
                    "integration": rows[0]["integration"]}
        if not terminal or (zero_usage and proof is None):
            return {"status": "deferred", "changed": 0, "integration": active[0]["integration"]}
        if zero_usage:
            if not isinstance(proof, dict) or not _nonempty_str(proof.get("kind")):
                raise CapacityReservationError(
                    ["zero-usage proof must be an object with a non-empty kind"])
            if not _jsonable(proof):
                raise CapacityReservationError(["zero-usage proof must be JSON serializable"])
        target = "released" if zero_usage else "reconciled"
        for row in active:
            updates = {
                "terminal_ts": terminal_ts,
                "resolution": "zero-usage-release" if zero_usage else "terminal-consumption",
            }
            if zero_usage:
                updates["zero_usage_proof"] = proof
            usage = (usage_fractions or {}).get(row["window"])
            replacement_fraction = _UNSET
            if usage is not None:
                updates["terminal_usage_fraction"] = usage
                if usage != row["reserved_fraction"]:
                    updates["original_estimated_fraction"] = row["reserved_fraction"]
                    replacement_fraction = usage
            _update_reservation_status(
                db, row, target, updates, now, reserved_fraction=replacement_fraction,
                exclusive=0 if usage is not None else _UNSET)
        return {"status": target, "changed": len(active),
                "integration": active[0]["integration"]}

    outcome = _write_transaction(db, work)
    if outcome["status"] == "reconciled" and probe_cache is not None:
        probe_cache.invalidate(outcome["integration"])
    return outcome


def _durable_zero_usage_proof(raw_evidence):
    """Return the host zero-consumption proof recorded atomically at close.

    Bare attempt statuses are not consumption evidence: the same status string
    can be written pre-effect (launch-time catalog refusal) or post-effect
    (runtime pin failure after the worker ran). Only a proof object merged into
    the atomic close write authorizes release; anything else is conservative
    consumption. Malformed attempt evidence never frees headroom.
    """
    if not raw_evidence:
        return None
    try:
        evidence = json.loads(raw_evidence)
    except (TypeError, json.JSONDecodeError):
        return None
    if not isinstance(evidence, dict):
        return None
    proof = evidence.get("capacity_zero_usage_proof")
    if not isinstance(proof, dict) or not _nonempty_str(proof.get("kind")):
        return None
    try:
        json.dumps(proof, allow_nan=False)
    except (TypeError, ValueError):
        return None
    return proof


def reconcile_crash_stale_reservations(db, probe_cache=None, now=None):
    """Reconcile active reservations whose attempts already have terminal rows.

    This is the restart/crash sweep. It never uses age as evidence: running,
    dispatch-pending and launch-ambiguous attempts are skipped and continue to
    count against group headroom. Release requires the durable zero-usage proof
    written atomically with the attempt close; every other terminal outcome
    reconciles as conservative consumption when usage evidence is unavailable.
    """
    now = time.time() if now is None else now
    rows = db.execute("""SELECT r.attempt_id, a.status AS attempt_status, a.ended_ts, a.evidence
        FROM capacity_reservations r JOIN attempts a ON a.id=r.attempt_id
        WHERE r.status='active' AND a.ended_ts IS NOT NULL
        GROUP BY r.attempt_id ORDER BY a.ended_ts, r.attempt_id""").fetchall()
    result = {"reconciled": 0, "released": 0, "skipped": 0, "errors": []}
    for row in rows:
        proof = _durable_zero_usage_proof(row["evidence"])
        zero_usage = proof is not None
        # measured actuals recorded before the crash take precedence over the
        # dispatch estimate: reconciliation is once-only, so the sweep is the
        # last chance to apply them — a normalized terminal-cumulative row is
        # authoritative complete evidence regardless of which session keyed it
        usage_fractions = None
        usage_row = db.execute("""SELECT normalized FROM usage_observations
            WHERE attempt_id=? AND kind='terminal-cumulative' AND conversion='normalized'
            ORDER BY observed_ts DESC LIMIT 1""", (row["attempt_id"],)).fetchone()
        if usage_row is not None and usage_row["normalized"]:
            try:
                usage_fractions = (json.loads(usage_row["normalized"]) or {}).get("fractions")
            except (TypeError, json.JSONDecodeError):
                usage_fractions = None
        try:
            outcome = reconcile_attempt_reservations(
                db, row["attempt_id"], terminal=True, zero_usage=zero_usage,
                proof=proof, terminal_ts=row["ended_ts"], now=now,
                probe_cache=probe_cache, usage_fractions=usage_fractions)
        except (CapacityReservationError, CapacityValidationError) as exc:
            result["errors"].append({"attempt_id": row["attempt_id"], "error": str(exc)})
            continue
        if outcome["status"] == "released":
            result["released"] += outcome["changed"]
        elif outcome["status"] == "reconciled":
            result["reconciled"] += outcome["changed"]
    return result


def human_resolve_attempt_reservations(db, attempt_id, actor, resolution, note, now=None):
    """Record operator resolution for all unresolved reservations of an attempt."""
    now = time.time() if now is None else now
    if not _nonempty_str(actor) or not _nonempty_str(note):
        raise CapacityReservationError(["human resolution requires an actor and note"])
    if resolution not in HUMAN_RESOLUTIONS:
        raise CapacityReservationError(
            ["resolution must be one of: " + ", ".join(sorted(HUMAN_RESOLUTIONS))])

    def work():
        rows = db.execute("""SELECT * FROM capacity_reservations
            WHERE attempt_id=? AND status IN ('active','reconciled') ORDER BY window""",
            (attempt_id,)).fetchall()
        for row in rows:
            _update_reservation_status(db, row, "human-resolved", {
                "resolution": resolution,
                "human_actor": actor,
                "human_note": note,
            }, now, malformed_ok=True)
            evidence = {
                "actor": actor, "note": note, "resolution": resolution,
                "reservation_id": row["id"], "attempt_id": attempt_id,
            }
            db.execute("""INSERT INTO quota_observations
                (id, integration, quota_group, window, kind, observed_ts, reset_ts,
                 evidence, created_ts)
                VALUES (?,?,?,?,?,?,?,?,?)""",
                ("obs-human-" + row["id"], row["integration"], row["quota_group"],
                 row["window"], "human-resolution", now, None,
                 _canonical_json(evidence), now))
        return len(rows)

    return _write_transaction(db, work)


def record_exhaustion_human_resolution(db, integration, quota_group, windows,
                                       actor, note, now=None):
    """Record a human resolution of an active exhaustion quarantine.

    This is the spec's recorded-human-resolution lifting path for windows
    without reset evidence: the operator attests, with a note carrying the
    evidence, that the shared group has genuinely recovered. Rows written here
    are the only human-resolution observations that lift quarantine — the
    per-attempt reservation bookkeeping resolutions never do. Windows with
    reset evidence still require reset passage plus a post-reset probe."""
    now = time.time() if now is None else now
    problems = []
    for label, value in (("integration", integration), ("quota_group", quota_group),
                         ("actor", actor)):
        if not _nonempty_str(value):
            problems.append(f"{label} must be a non-empty string")
    if not _nonempty_str(note):
        problems.append("a recorded human resolution requires evidence notes; "
                        "an empty resolution would lift quarantine on nothing")
    if problems:
        raise CapacityValidationError(problems)
    if isinstance(windows, str) or not windows:
        raise CapacityValidationError(
            ["windows must be a non-empty sequence of window names"])
    try:
        materialized = list(windows)
    except TypeError:
        raise CapacityValidationError(
            ["windows must be a non-empty sequence of window names"]) from None
    if not all(isinstance(w, str) for w in materialized):
        raise CapacityValidationError(
            ["every window must be a string"])
    windows = [w.strip() for w in materialized]
    if not windows or not all(windows):
        raise CapacityValidationError(
            ["at least one non-empty window name is required"])

    def work():
        written = []
        for window in sorted(set(windows or [])):
            evidence = {
                "actor": actor, "note": note, "lifts_exhaustion": True,
                "resolution": "exhaustion-human-resolution",
            }
            obs_id = "obs-human-exh-" + uuid.uuid4().hex[:16]
            db.execute("""INSERT INTO quota_observations
                (id, integration, quota_group, window, kind, observed_ts, reset_ts,
                 evidence, created_ts)
                VALUES (?,?,?,?,?,?,?,?,?)""",
                (obs_id, integration, quota_group, window, "human-resolution",
                 now, None, _canonical_json(evidence), now))
            written.append(obs_id)
        return written

    return _write_transaction(db, work)


def stale_reservations(db, now=None):
    """Return every counted (active or reconciled) reservation visible to operators.

    Reconciled rows still block shared-group admission until superseded or
    human-resolved, so hiding them would misrepresent why a group is full.
    Nothing here applies time-only expiry."""
    now = time.time() if now is None else now
    rows = db.execute("""SELECT r.*, a.status AS attempt_status, a.ended_ts AS attempt_ended_ts
        FROM capacity_reservations r
        LEFT JOIN attempts a ON a.id=r.attempt_id
        WHERE r.status IN ('active','reconciled')
        ORDER BY r.created_ts, r.id""").fetchall()
    result = []
    for row in rows:
        item = dict(row)
        try:
            item["evidence"] = _decode_row_evidence(row)
        except CapacityReservationError as exc:
            item["evidence"] = {}
            item["evidence_error"] = str(exc)
        item["age_seconds"] = max(0.0, now - row["created_ts"])
        result.append(item)
    return result


def _decode_admission(row):
    record = dict(row)
    for key in ("windows", "cost_estimate", "alternatives", "blockers"):
        try:
            record[key] = json.loads(record[key])
        except (TypeError, json.JSONDecodeError) as exc:
            raise CapacityValidationError(
                [f"stored admission {record.get('id')} has malformed {key}"]) from exc
    return record


def get_admission(db, admission_id):
    row = db.execute("SELECT * FROM capacity_admissions WHERE id=?",
                     (admission_id,)).fetchone()
    return None if row is None else _decode_admission(row)


def admissions_for_attempt(db, attempt_id):
    rows = db.execute(
        "SELECT * FROM capacity_admissions WHERE attempt_id=? ORDER BY lineage_id, version",
        (attempt_id,)).fetchall()
    return [_decode_admission(row) for row in rows]
