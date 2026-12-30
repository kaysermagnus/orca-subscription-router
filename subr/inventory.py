"""Read-only inventory assembly for planning.

Merges ledger burns with unimported session-log usage and Devin deltas in
memory — nothing here writes to the ledger or any state. Live provider probes
(agy usage, devin models list, orca agent models) are read-only by design.
"""

import time
from datetime import datetime

from . import policy as P
from . import providers, store, sync as syncmod, windows as W

# subscriptions with no probe and no importable logs: usage is user-reported
MANUAL_ONLY = {"copilot"}


def unimported_usage(now=None):
    """In-memory claude/codex usage not yet in the ledger. Returns {sub: [burns]}.
    Mirrors sync.sync dedupe without writing anything."""
    now = time.time() if now is None else now
    existing = {}
    for b in store.load_burns():
        if b.get("key"):
            existing[b["key"]] = existing.get(b["key"], 0) + int(b.get("tokens", 0))
    out = {"claude": [], "codex": []}
    for source, candidates in (("claude", syncmod.scan_claude()), ("codex", syncmod.scan_codex())):
        for c in candidates:
            sub = syncmod.sub_for_model(c["model"])
            if sub not in out:
                continue
            already = existing.get(c["key"], 0)
            if c["key"] in existing and source == "claude":
                continue
            delta = c["tokens"] - already
            if delta <= 0:
                continue
            out[sub].append({"ts": c["ts"] or now, "sub": sub, "model": c["model"],
                             "tokens": int(delta), "key": c["key"]})
    return out


def merged_burns(sub, snapshot_extra=None):
    """Ledger burns for a subscription plus in-memory extras."""
    burns = store.load_burns(sub=sub)
    if snapshot_extra:
        burns = burns + list(snapshot_extra)
    return burns


def parse_reset_ts(value):
    """Normalize a provider reset_time (ISO string or epoch) to epoch float."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return None


def binding_conservation(states):
    """Conservation metadata from the most constrained window.
    Returns dict(kind, ts): fixed/rolling/idle-rolling/unknown."""
    worst = None
    for st in states.values():
        if not st["limit"]:
            continue
        frac = st["remaining"] / st["limit"]
        if worst is None or frac < worst[0]:
            worst = (frac, st)
    if worst is None:
        return {"kind": "unknown", "ts": None}
    st = worst[1]
    if st["type"] == "monthly":
        return {"kind": "fixed", "ts": st["frees_ts"]}
    if st["count"] == 0:
        return {"kind": "idle-rolling", "ts": None}
    return {"kind": "rolling", "ts": st["reset_ts"]}


def assemble(cfg, installed_only=False, now=None):
    """Build the planning inventory. Read-only: probes + in-memory usage.
    Returns (inventory, policy, problems, meta)."""
    now = time.time() if now is None else now
    pol = P.load_policy(cfg)
    problems = P.validate_policy(pol)

    live = providers.refresh(cfg, installed_only=installed_only)
    providers.discover_devin(cfg)
    # in-memory usage snapshots: never written to the ledger
    extras = unimported_usage(now=now)
    devin_snapshot = []
    devin_quota_live = None
    devin_quota_error = None
    devin_cfg = cfg["subscriptions"].get("devin", {})
    if devin_cfg.get("enabled"):
        providers.sync_devin(devin_snapshot)
        if providers.metered_frontier_config(cfg) is not None:
            try:
                devin_quota_live = providers.devin_quota(timeout=10)
            except Exception as exc:
                devin_quota_error = f"Devin self-serve quota probe failed: {exc or type(exc).__name__}"

    inventory = []
    meta = {"warnings": [], "live_error": live.get("error") if isinstance(live, dict) else None}
    if devin_quota_error:
        meta["warnings"].append(devin_quota_error)
    for sub, sub_cfg in cfg.get("subscriptions", {}).items():
        if not sub_cfg.get("enabled", True):
            continue
        extra = list(extras.get(sub, []))
        if sub == "devin":
            extra += devin_snapshot
        burns = merged_burns(sub, extra)
        states = {w: W.window_state(burns, wspec, now=now)
                  for w, wspec in sub_cfg.get("windows", {}).items()}
        exhausted = any(st["exhausted"] for st in states.values())
        positive = [st for st in states.values() if st["limit"]]
        frac = min((st["remaining"] / st["limit"] for st in positive), default=None)
        # Live shared-quota groups are the binding evidence for orchestrated
        # hosted inventory. Rolling manual token burns remain useful for
        # status/direct advisory routing, but they are not provider quota
        # units and do not participate in serialized admission, so they must
        # not dilute a live-bound hosted model's inventory fraction.
        live = sub_cfg.get("live") or {}
        live_map = live.get("models", {})
        groups = live.get("groups", {})
        unmapped_live = live.get("unmapped_models", {})
        catalog_models = live.get("catalog_models", {})
        cons = binding_conservation(states)
        manual = sub in MANUAL_ONLY
        for model, mcfg in sub_cfg.get("models", {}).items():
            entry = {
                "sub": sub, "model": model, "source": "subscription",
                "family": mcfg.get("family"), "tier": mcfg.get("tier"),
                "capabilities": mcfg.get("capabilities", []),
                "max_context_tokens": mcfg.get("max_context_tokens"),
                "exhausted": exhausted, "manual_evidence": manual,
                "conservation": cons, "quota_group": None,
                "provider_label": catalog_models.get(model),
                "quota_probe_ts": live.get("probe_ts"),
            }
            if sub == "devin":
                # discovered free SWE workers: metered windows do not apply
                if mcfg.get("cost_tier") == "Free":
                    entry.update(source="swe", verified_free=True,
                                 effort=mcfg.get("level"), frontier_fraction=None,
                                 family="swe", tier="swe", exhausted=False,
                                 swe_family=mcfg.get("family"))
                elif mcfg.get("metered_frontier"):
                    # Governed metered Devin frontier: manual ACU windows do
                    # not bind these variants; only fresh self-serve quota
                    # evidence makes them admissible.
                    entry.update(effort=mcfg.get("level"), metered_frontier=True,
                                 hosted_family=mcfg.get("hosted_family"),
                                 cost_tier=mcfg.get("cost_tier"),
                                 manual_evidence=False, exhausted=False,
                                 verified_free=False)
                    mf = None
                    if devin_quota_live is None:
                        entry["capacity_unmapped"] = True
                        entry["capacity_blocker"] = (devin_quota_error
                                                     or "Devin self-serve quota evidence unavailable")
                    elif model not in devin_quota_live.get("models", {}):
                        entry["capacity_unmapped"] = True
                        entry["capacity_blocker"] = "model not bound in Devin self-serve quota evidence"
                    else:
                        group = devin_quota_live["models"][model]
                        buckets = devin_quota_live["groups"].get(group)
                        if buckets is None:
                            entry["capacity_unmapped"] = True
                            entry["capacity_blocker"] = "no resolvable shared quota group"
                        else:
                            entry["quota_group"] = group
                            entry["quota_windows"] = buckets
                            entry["quota_probe_ts"] = devin_quota_live.get("probe_ts")
                            lf = min((b["remaining_fraction"] for b in buckets.values()), default=1.0)
                            mf = lf
                            if lf <= 0:
                                entry["exhausted"] = True
                            resets = [parse_reset_ts(b.get("reset_time")) for b in buckets.values()]
                            resets = [r for r in resets if r is not None]
                            entry["conservation"] = {"kind": "fixed", "ts": min(resets) if resets else None}
                    entry["frontier_fraction"] = mf
                else:
                    continue  # never use unverified/metered devin variants
            else:
                mf = frac
                if model in live_map:
                    group = live_map[model]
                    buckets = groups.get(group)
                    if buckets is None:
                        entry["capacity_unmapped"] = True
                        mf = None
                    else:
                        entry["quota_group"] = group
                        entry["quota_windows"] = buckets
                        lf = min((b["remaining_fraction"] for b in buckets.values()), default=1.0)
                        mf = lf
                        entry["exhausted"] = lf <= 0
                        resets = [parse_reset_ts(b.get("reset_time")) for b in buckets.values()]
                        resets = [r for r in resets if r is not None]
                        entry["conservation"] = {"kind": "fixed", "ts": min(resets) if resets else None}
                elif model in unmapped_live or model in catalog_models:
                    entry["capacity_unmapped"] = True
                    entry["capacity_blocker"] = unmapped_live.get(
                        model, "no resolvable shared quota group")
                    mf = None
                entry["frontier_fraction"] = mf
                if mf is not None and mf <= 0:
                    entry["exhausted"] = True
            inventory.append(entry)
    return inventory, pol, problems, meta
