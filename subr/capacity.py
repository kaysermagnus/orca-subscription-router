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
    if db.in_transaction:
        return _record_admission(db, record)
    try:
        db.execute("BEGIN IMMEDIATE")
        result = _record_admission(db, record)
        db.commit()
        return result
    except Exception:
        if db.in_transaction:
            db.rollback()
        raise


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
