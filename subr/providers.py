"""Read provider metadata without starting agent sessions."""

import fcntl
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path

from . import store


def orca():
    return os.getenv("ORCA_CLI_COMMAND") or (
        "orca-dev" if os.getenv("ORCA_DEV_REPO_ROOT") else
        "orca-ide" if sys.platform.startswith("linux") and not os.getenv("ORCA_TERMINAL_HANDLE")
        else "orca")


def probe(*args, timeout=12):
    result = subprocess.run([*args, "--json"], capture_output=True, timeout=timeout, check=True)
    return json.loads(result.stdout)


def free_swe_models():
    result = subprocess.run(["devin", "models", "list", "--format", "json"],
                            capture_output=True, timeout=12, check=True)
    models = {}
    for family in json.loads(result.stdout)["families"]:
        uid = family["family_uid"]
        if uid not in {"swe-2-1", "swe-2", "swe-2-flash"}:
            continue
        for variant in family["variants"]:
            model = variant["model_uid"]
            if variant.get("cost_tier") != "Free" or variant.get("cost_summary"):
                continue
            match = re.fullmatch(re.escape(uid) + r"(?:-(low|medium|high|xhigh|max))?", model)
            if not match:
                continue
            level = match.group(1) or "medium"
            caps = ["coding"]
            context = variant.get("max_context_tokens") or 0
            if context >= 128000:
                caps.append("long-context")
            if level in ("high", "xhigh", "max"):
                caps.append("reasoning")
            if uid == "swe-2-flash" or level in ("low", "medium"):
                caps.append("fast")
            models[model] = {"capabilities": caps, "level": level, "family": uid,
                             "max_context_tokens": context, "cost_tier": "Free"}
    return models


def discover_devin(cfg):
    sub = cfg["subscriptions"].get("devin")
    if not sub or not sub.get("enabled", True):
        return
    sub["models"] = {}
    try:
        sub["models"] = free_swe_models()
        if not sub["models"]:
            raise ValueError("no confirmed free SWE variants")
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError) as exc:
        sub["catalog_error"] = f"Skipping Devin: {exc}"
        print(sub["catalog_error"], file=sys.stderr)


class QuotaEvidenceError(ValueError):
    """Provider quota evidence is structurally malformed or unverifiable."""


def parse_reset_time(value):
    """Normalize provider reset evidence to epoch seconds when possible."""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and math.isfinite(value) and value > 0:
        return float(value)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError, OverflowError):
        return None


def _valid_fraction(value):
    return (not isinstance(value, bool) and isinstance(value, (int, float))
            and math.isfinite(value) and 0 <= value <= 1)


def normalize_antigravity_usage(models, groups):
    """Normalize Orca model labels and agy usage into shared-group evidence.

    Returns a mapping keyed by the exact provider group name. Models without one
    unambiguous valid group are returned in ``unmapped_models`` rather than being
    inventing a model-scoped fallback group.
    """
    if not isinstance(models, list):
        raise QuotaEvidenceError("Antigravity model catalog must be a list")
    catalog = {}
    for index, model in enumerate(models):
        if not isinstance(model, dict):
            raise QuotaEvidenceError(f"Antigravity model catalog entry {index} must be an object")
        model_id, label = model.get("id"), model.get("label")
        if not isinstance(model_id, str) or not model_id.strip():
            raise QuotaEvidenceError(f"Antigravity model catalog entry {index} lacks a model id")
        if not isinstance(label, str) or not label.strip():
            raise QuotaEvidenceError(f"Antigravity model {model_id} lacks a display label")
        if model_id in catalog:
            raise QuotaEvidenceError(f"duplicate Antigravity model id {model_id}")
        catalog[model_id] = label.strip()
    if not isinstance(groups, list):
        raise QuotaEvidenceError("agy usage groups must be a list")

    valid_groups, group_labels, label_claims = {}, {}, {}
    problems, seen, duplicate_names = [], set(), set()
    for index, group in enumerate(groups):
        prefix = f"agy usage group {index}"
        if not isinstance(group, dict):
            problems.append(prefix + " must be an object")
            continue
        name = group.get("name")
        if not isinstance(name, str) or not name.strip():
            problems.append(prefix + " lacks a non-empty name")
            continue
        name = name.strip()
        prefix = f"agy usage group {name}"
        if name in seen:
            duplicate_names.add(name)
            problems.append(prefix + " is duplicated")
            continue
        seen.add(name)
        buckets = group.get("buckets")
        if not isinstance(buckets, list):
            problems.append(prefix + " lacks a bucket list")
            continue
        windows, invalid = {}, []
        for bucket in buckets:
            if not isinstance(bucket, dict):
                invalid.append("bucket must be an object")
                continue
            window = bucket.get("window")
            if not isinstance(window, str) or not window.strip():
                invalid.append("bucket lacks a non-empty window")
                continue
            window = window.strip()
            if window in windows:
                invalid.append(f"duplicate {window} bucket")
                continue
            remaining = bucket.get("remaining_fraction")
            if not _valid_fraction(remaining):
                invalid.append(f"{window} remaining_fraction must be a number in 0..1")
                continue
            reset_time = bucket.get("reset_time")
            if reset_time is not None and not isinstance(reset_time, (str, int, float)):
                invalid.append(f"{window} reset_time is malformed")
                continue
            windows[window] = {
                "remaining_fraction": float(remaining),
                "reset_time": reset_time,
                "reset_ts": parse_reset_time(reset_time),
            }
        missing = sorted({"weekly", "5h"} - set(windows))
        if missing:
            invalid.append("missing windows: " + ", ".join(missing))
        if invalid:
            problems.append(prefix + " is invalid: " + "; ".join(invalid))
            continue
        valid_groups[name] = windows
        description = group.get("description")
        labels = []
        if isinstance(description, str) and ":" in description:
            labels = [part.strip() for part in description.partition(":")[2].split(",")
                      if part.strip()]
        if not labels:
            problems.append(prefix + " has no parseable model labels")
        group_labels[name] = sorted(labels)
        for label in labels:
            label_claims.setdefault(label, []).append(name)
    for name in sorted(duplicate_names):
        valid_groups.pop(name, None)
        group_labels.pop(name, None)

    mapped, unmapped = {}, {}
    for model_id, label in catalog.items():
        claims = label_claims.get(label, [])
        valid_claims = sorted({g for g in claims if g in valid_groups})
        if len(valid_claims) == 1:
            mapped[model_id] = valid_claims[0]
        elif len(valid_claims) > 1:
            reason = "ambiguous shared quota group labels: " + ", ".join(valid_claims)
            unmapped[model_id] = reason
            problems.append(f"model {model_id} has {reason}")
        elif claims:
            unmapped[model_id] = "shared quota group evidence is missing or invalid"
        else:
            unmapped[model_id] = "no resolvable shared quota group"
    return {
        "groups": valid_groups,
        "models": mapped,
        "catalog_models": catalog,
        "unmapped_models": unmapped,
        "group_labels": group_labels,
        "problems": problems,
    }


def antigravity():
    """Map Orca's live display labels to agy's shared quota groups."""
    catalog = probe(orca(), "agent", "models")["result"]
    models = next(a["models"] for a in catalog if a["agent"] == "antigravity")
    usage_payload = probe("agy", "usage")
    usage_ts = time.time()
    groups = usage_payload["command"]["data"]["groups"]
    live = normalize_antigravity_usage(models, groups)
    live["probe_ts"] = usage_ts
    if not live["models"]:
        raise ValueError("no Orca model matches a live quota group")
    return live


def refresh(cfg, installed_only=False):
    subs = cfg["subscriptions"]
    if installed_only:
        agents = probe(orca(), "agent", "installed")["result"]["agents"]
        installed = {a["id"] for a in agents}
        for name, sub in subs.items():
            if name not in installed or name not in {"antigravity", "devin", "claude", "codex"}:
                sub["enabled"] = False
    sub = subs.get("antigravity")
    if not sub or not sub.get("enabled", True):
        return {}
    try:
        live = antigravity()
        sub["live"] = live
        sub["models"] = {m: sub["models"][m] for m in live.get("catalog_models", {})
                         if m in sub["models"]}
        if not sub["models"]:
            raise ValueError("no configured Antigravity model is currently listed")
        return live
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError,
            AttributeError, StopIteration) as exc:
        sub["enabled"] = False
        return {"error": f"Antigravity unavailable: {exc or type(exc).__name__}"}


def sync_devin(snapshot=None):
    # Previews merge unrecorded deltas in memory; only sync appends them.
    with open(os.path.join(store.state_dir(), "devin.lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        burns = store.load_burns("devin")
        if snapshot is not None:
            snapshot.extend(burns)
        return _devin_deltas(burns, snapshot)


def _devin_deltas(burns, snapshot):
    # The CLI's SQLite schema is private. Read only session accounting fields.
    path = Path(os.getenv("SUBR_DEVIN_DB") or "~/.local/share/devin/cli/sessions.db").expanduser()
    report = {"imported": 0, "acus": 0, "unverified": 0}
    if not path.is_file():
        return dict(report, error="No Devin session database")
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            rows = db.execute("""
                SELECT id, last_activity_at,
                       CASE WHEN json_valid(metadata) THEN json_extract(metadata,'$.total_acu_cost') END
                FROM sessions ORDER BY last_activity_at
            """).fetchall()
    except sqlite3.Error as exc:
        return dict(report, error=str(exc))
    totals = {}
    for b in burns:
        if b.get("session"):
            sid = b["session"]
            totals[sid] = totals.get(sid, 0) + b.get("acus", b.get("tokens", 0))
    for sid, ts, cost in rows:
        if not (sid and isinstance(ts, int) and 0 < ts < 10**10 and
                isinstance(cost, (float, int)) and math.isfinite(cost) and cost > 0):
            report["unverified"] += 1
            continue
        delta = round(cost - totals.get(sid, 0), 12)
        if delta > 0:
            record = {"sub": "devin", "ts": ts, "session": sid, "model": "default",
                      "acus": delta, "unit": "ACU", "note": "Devin session delta"}
            if snapshot is None:
                store.append_burn(record)
            else:
                snapshot.append(record)
            report["imported"] += 1
            report["acus"] += delta
    return report


def preview_devin(cfg):
    sub = cfg["subscriptions"].get("devin", {})
    if sub.get("enabled") and sub.get("unit") == "ACU":
        sub["snapshot"] = []
        report = sync_devin(sub["snapshot"])
        if report.get("error") or report["unverified"]:
            detail = report.get("error") or f"{report['unverified']} sessions with missing or zero ACUs"
            sub["warning"] = f"Devin estimate only: {detail}. Verify /usage before launch."
