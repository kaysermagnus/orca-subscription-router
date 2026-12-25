"""Read provider metadata without starting agent sessions."""

import fcntl
import http.client
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
import time
import tomllib
import urllib.parse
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


def devin_model_families():
    """Live Devin CLI model catalog, exactly as the pin boundary consumes it."""
    result = subprocess.run(["devin", "models", "list", "--format", "json"],
                            capture_output=True, timeout=12, check=True)
    families = json.loads(result.stdout)["families"]
    if not isinstance(families, list):
        raise ValueError("Devin model catalog families must be a list")
    return families


def flatten_catalog_variants(families):
    """Flatten catalog families by exact model uid.

    A model uid appearing under more than one family is ambiguous exact-pin
    evidence: last-writer-wins would let catalog ordering shadow the intended
    family/cost metadata, so colliding uids are dropped entirely — the model
    becomes unverifiable rather than silently governed by the wrong entry."""
    variants = {}
    duplicates = set()
    for family in families:
        uid = family["family_uid"]
        for variant in family.get("variants") or []:
            model = variant.get("model_uid")
            if isinstance(model, str) and model:
                if model in variants:
                    duplicates.add(model)
                    continue
                merged = dict(variant)
                merged["hosted_family"] = uid
                merged["family_label"] = family.get("family_label")
                variants[model] = merged
    for model in duplicates:
        variants.pop(model, None)
    return variants


def devin_catalog_variants():
    """Flatten the live Devin catalog by exact model uid."""
    return flatten_catalog_variants(devin_model_families())


def free_swe_models(families=None):
    models = {}
    for family in (devin_model_families() if families is None else families):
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


DEVIN_FRONTIER_EFFORTS = ("low", "medium", "high", "xhigh", "max")
DEVIN_QUOTA_GROUP = "Devin self-serve quota"
_DEVIN_STATUS_RPC = "/exa.seat_management_pb.SeatManagementService/GetUserStatus"
_DEVIN_CLI_VERSION = "3000.18.2"
_DEVIN_TRUSTED_STATUS_HOSTS = {"server.codeium.com"}


def metered_frontier_config(cfg):
    """Operator opt-in for governed metered Devin frontier inventory."""
    sub = (cfg.get("subscriptions") or {}).get("devin") or {}
    conf = sub.get("metered_frontier")
    if not isinstance(conf, dict) or conf.get("enabled") is not True:
        return None
    families = conf.get("families")
    if not isinstance(families, dict) or not families:
        return None
    efforts = conf.get("efforts", ["medium"])
    if isinstance(efforts, str) or not isinstance(efforts, list):
        return None
    efforts = [e for e in efforts if e in DEVIN_FRONTIER_EFFORTS]
    if not efforts:
        return None
    return {"families": families, "efforts": efforts}


def valid_metered_catalog_variant(variant):
    """Strict schema check for metered catalog evidence.

    Context must be a positive integer token count and cost evidence must be
    explicit strings. Malformed types are unverifiable capacity — never
    coerced, never guessed."""
    if not isinstance(variant, dict):
        return False
    context = variant.get("max_context_tokens")
    if isinstance(context, bool) or not isinstance(context, int) or context <= 0:
        return False
    if variant.get("cost_tier") == "Free":
        return False
    if not isinstance(variant.get("cost_tier"), str) or not variant.get("cost_tier"):
        return False
    if not isinstance(variant.get("cost_summary"), str) or not variant.get("cost_summary"):
        return False
    return True


def metered_devin_frontier_models(cfg, variants=None):
    """Discover explicitly configured metered Devin frontier variants.

    Discovery is an intersection of operator opt-in and the live catalog. It
    deliberately skips Free, Priority and Lightning/Ultrafast variants; their
    pricing and rate-limit semantics differ from ordinary effort variants.
    """
    conf = metered_frontier_config(cfg)
    if conf is None:
        return {}
    variants = devin_catalog_variants() if variants is None else variants
    out = {}
    for hosted_family, fcfg in conf["families"].items():
        if not isinstance(hosted_family, str) or not hosted_family.strip():
            continue
        if not isinstance(fcfg, dict) or fcfg.get("tier") != "frontier":
            continue
        vendor_family = fcfg.get("family")
        if not isinstance(vendor_family, str) or not vendor_family.strip():
            continue
        for effort in conf["efforts"]:
            model = hosted_family + "-" + effort
            variant = variants.get(model)
            if not variant or variant.get("hosted_family") != hosted_family:
                continue
            # A metered frontier candidate must carry explicit, strictly typed
            # metered cost and context evidence. Free, priceless or malformed
            # variants belong to other governance paths or fail closed.
            if not valid_metered_catalog_variant(variant):
                continue
            context = variant["max_context_tokens"]
            raw_caps = fcfg.get("capabilities")
            if raw_caps is None:
                caps = ["coding", "reasoning", "long-context"]
            elif (isinstance(raw_caps, list)
                  and all(isinstance(c, str) and c for c in raw_caps)):
                caps = list(raw_caps)
            else:
                continue  # malformed operator config: family unverifiable
            pref = fcfg.get("preference") or 0
            if isinstance(pref, bool) or not isinstance(pref, (int, float)):
                continue
            out[model] = {
                "capabilities": caps,
                "level": effort,
                "effort": effort,
                "family": vendor_family,
                "tier": "frontier",
                "hosted_family": hosted_family,
                "max_context_tokens": context,
                "cost_tier": variant.get("cost_tier"),
                "cost_summary": variant.get("cost_summary"),
                "metered_frontier": True,
                "preference": int(pref),
            }
    return out


def governed_devin_frontier_model(model, cfg=None):
    """Return configured metadata when model is an enabled metered Devin frontier."""
    if cfg is None:
        try:
            cfg = store.load_config()
        except (OSError, json.JSONDecodeError, TypeError, KeyError):
            return None
    conf = metered_frontier_config(cfg)
    if conf is None:
        return None
    for hosted_family, fcfg in conf["families"].items():
        if not isinstance(fcfg, dict):
            continue
        for effort in conf["efforts"]:
            if model == hosted_family + "-" + effort:
                return {"hosted_family": hosted_family, "effort": effort, **fcfg}
    return None


def _valid_status_endpoint(url):
    try:
        parsed = urllib.parse.urlparse(url)
    except (TypeError, ValueError):
        return None
    if parsed.scheme != "https" or parsed.username or parsed.password:
        return None
    if parsed.path not in ("", "/") or parsed.params or parsed.query or parsed.fragment:
        return None
    host = (parsed.hostname or "").lower().rstrip(".")
    if host not in _DEVIN_TRUSTED_STATUS_HOSTS:
        return None
    if parsed.port not in (None, 443):
        return None
    return host


def read_devin_credentials(path=None):
    """Read the local Devin login without exposing the token to callers' logs."""
    cred_path = Path(path or os.getenv("SUBR_DEVIN_CREDENTIALS")
                     or "~/.local/share/devin/credentials.toml").expanduser()
    try:
        with cred_path.open("rb") as f:
            data = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise QuotaEvidenceError(f"Devin credentials are unavailable or malformed: {type(exc).__name__}") from exc
    token = data.get("windsurf_api_key")
    server = data.get("api_server_url") or "https://server.codeium.com"
    if not isinstance(token, str) or not token.strip():
        raise QuotaEvidenceError("Devin credentials do not contain a session token")
    if not isinstance(server, str) or not server.strip():
        raise QuotaEvidenceError("Devin credentials contain a malformed API server URL")
    server = server.strip().rstrip("/")
    host = _valid_status_endpoint(server)
    if host is None:
        raise QuotaEvidenceError("Devin API server URL is not a validated HTTPS Codeium endpoint")
    return {"token": token, "server": server, "host": host}


def post_devin_user_status(server, token, timeout=10):
    """POST the read-only Connect JSON status RPC without following redirects."""
    parsed = urllib.parse.urlparse(server)
    body = json.dumps({"metadata": {
        "apiKey": token,
        "ideName": "devin-cli",
        "ideType": "chisel",
        "ideVersion": _DEVIN_CLI_VERSION,
        "extensionName": "chisel",
        "extensionVersion": _DEVIN_CLI_VERSION,
        "clientName": "chisel",
        "locale": "en",
        "os": "darwin" if sys.platform == "darwin" else sys.platform,
    }}).encode("utf-8")
    conn = http.client.HTTPSConnection(parsed.hostname, parsed.port or 443, timeout=timeout)
    try:
        conn.request("POST", _DEVIN_STATUS_RPC, body=body, headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "Accept": "application/json",
        })
        response = conn.getresponse()
        raw = response.read(1024 * 1024)
    finally:
        conn.close()
    if response.status != 200:
        raise QuotaEvidenceError(f"Devin status probe returned HTTP {response.status}")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise QuotaEvidenceError("Devin status probe returned malformed JSON") from exc
    if not isinstance(payload, dict):
        raise QuotaEvidenceError("Devin status probe returned a non-object JSON payload")
    return payload


def _status_number(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str) and re.fullmatch(r"-?\d+(?:\.\d+)?", value.strip()):
        try:
            number = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    return number if math.isfinite(number) else None


def _status_int(value):
    number = _status_number(value)
    if number is None or not number.is_integer():
        return None
    return int(number)


def normalize_devin_user_status(payload, probe_ts=None):
    """Normalize GetUserStatus into account-wide shared-quota evidence.

    The response is authoritative only as a whole: partial quota evidence is
    malformed capacity, not a smaller window set invented by the router.
    """
    if not isinstance(payload, dict):
        raise QuotaEvidenceError("Devin status payload must be an object")
    status = payload.get("userStatus")
    if not isinstance(status, dict):
        raise QuotaEvidenceError("Devin status payload lacks userStatus")
    plan = status.get("planStatus")
    if not isinstance(plan, dict):
        raise QuotaEvidenceError("Devin status payload lacks planStatus")
    info = plan.get("planInfo")
    if not isinstance(info, dict):
        raise QuotaEvidenceError("Devin planStatus lacks planInfo")
    if info.get("isDevin") is not True:
        raise QuotaEvidenceError("Devin status response is not marked as Devin plan evidence")
    if info.get("billingStrategy") != "BILLING_STRATEGY_QUOTA":
        raise QuotaEvidenceError("Devin plan is not using self-serve quota billing")

    windows = {}
    window_specs = (
        ("daily", "dailyQuotaRemainingPercent", "dailyQuotaResetAtUnix", "hideDailyQuota"),
        ("weekly", "weeklyQuotaRemainingPercent", "weeklyQuotaResetAtUnix", "hideWeeklyQuota"),
    )
    for name, percent_key, reset_key, hide_key in window_specs:
        if info.get(hide_key) is True or plan.get(hide_key) is True:
            continue
        percent = _status_number(plan.get(percent_key))
        reset_ts = _status_number(plan.get(reset_key))
        if percent is None or not 0 <= percent <= 100:
            raise QuotaEvidenceError(f"Devin {name} quota remaining percent is missing or malformed")
        if reset_ts is None or reset_ts <= 0:
            raise QuotaEvidenceError(f"Devin {name} quota reset timestamp is missing or malformed")
        windows[name] = {
            "remaining_fraction": percent / 100.0,
            "reset_time": int(reset_ts),
            "reset_ts": float(reset_ts),
        }
    if "weekly" not in windows:
        raise QuotaEvidenceError("Devin weekly quota evidence is required")

    cascade = status.get("cascadeModelConfigData")
    if not isinstance(cascade, dict):
        raise QuotaEvidenceError("Devin status response lacks model configuration evidence")
    configs = cascade.get("clientModelConfigs")
    if not isinstance(configs, list) or not configs:
        raise QuotaEvidenceError("Devin status response lacks model configuration evidence")
    models, catalog = {}, {}
    for index, entry in enumerate(configs):
        if not isinstance(entry, dict):
            raise QuotaEvidenceError(f"Devin model configuration {index} must be an object")
        uid = entry.get("modelUid")
        if not isinstance(uid, str) or not uid.strip():
            raise QuotaEvidenceError(f"Devin model configuration {index} lacks a model uid")
        uid = uid.strip()
        if uid in models:
            raise QuotaEvidenceError(f"Devin model configuration duplicates model uid {uid}")
        models[uid] = DEVIN_QUOTA_GROUP
        catalog[uid] = entry.get("label") if isinstance(entry.get("label"), str) else uid

    overage = _status_int(plan.get("overageBalanceMicros"))
    normalized = {
        "groups": {DEVIN_QUOTA_GROUP: windows},
        "models": models,
        "catalog_models": catalog,
        "unmapped_models": {},
        "problems": [],
        "quota_group": DEVIN_QUOTA_GROUP,
        "plan_name": info.get("planName"),
        "teams_tier": info.get("teamsTier"),
        "billing_strategy": info.get("billingStrategy"),
        "overage_balance_micros": overage,
        "probe_ts": probe_ts if probe_ts is not None else time.time(),
    }
    return normalized


def devin_quota(timeout=10, post_fn=None, credentials_path=None):
    """Fetch and normalize fresh Devin self-serve quota evidence."""
    creds = read_devin_credentials(credentials_path)
    poster = post_fn or post_devin_user_status
    if post_fn is None:
        payload = poster(creds["server"], creds["token"], timeout=timeout)
    else:
        payload = poster(creds["server"], creds["token"], timeout)
    probe_ts = time.time()
    return normalize_devin_user_status(payload, probe_ts=probe_ts)


def discover_devin(cfg):
    sub = cfg["subscriptions"].get("devin")
    if not sub or not sub.get("enabled", True):
        return
    sub["models"] = {}
    try:
        families = devin_model_families()
        free = free_swe_models(families=families)
        if not free:
            raise ValueError("no confirmed free SWE variants")
        metered = metered_devin_frontier_models(
            cfg, variants=flatten_catalog_variants(families))
        sub["models"] = {**metered, **free}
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
