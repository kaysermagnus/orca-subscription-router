"""Read provider metadata without starting agent sessions."""

import fcntl
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

from . import store


def orca():
    return os.getenv("ORCA_CLI_COMMAND") or (
        "orca-dev" if os.getenv("ORCA_DEV_REPO_ROOT") else
        "orca-ide" if sys.platform.startswith("linux") and not os.getenv("ORCA_TERMINAL_HANDLE")
        else "orca")


def probe(*args):
    result = subprocess.run([*args, "--json"], capture_output=True, timeout=12, check=True)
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


def antigravity():
    """Map Orca's live display labels to agy's shared quota groups."""
    catalog = probe(orca(), "agent", "models")["result"]
    models = next(a["models"] for a in catalog if a["agent"] == "antigravity")
    groups = probe("agy", "usage")["command"]["data"]["groups"]
    quotas, available = {}, {}
    for group in groups:
        buckets = {}
        for b in group["buckets"]:
            remaining = float(b["remaining_fraction"])
            if not 0 <= remaining <= 1:
                raise ValueError("invalid remaining fraction")
            buckets[b["window"]] = {"remaining_fraction": remaining, "reset_time": b.get("reset_time")}
        if not {"weekly", "5h"} <= buckets.keys():
            continue
        quotas[group["name"]] = buckets
        labels = {s.strip() for s in group["description"].partition(":")[2].split(",")}
        for model in models:
            if model["label"] in labels:
                available[model["id"]] = group["name"]
    if not available:
        raise ValueError("no Orca model matches a live quota group")
    return {"groups": quotas, "models": available}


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
        sub["models"] = {m: sub["models"][m] for m in live["models"] if m in sub["models"]}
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
