"""Capability-aware routing across subscriptions with local fallback.

Rules (hard):
- Only subscriptions whose windows ALL have headroom are candidates.
- Score = capability matches, then remaining headroom, then preference.
- If no subscription candidate exists -> local model (OpenAI-compatible probe).
- NEVER route to a paid API key or suggest buying tokens. Exit 2 if nothing works.
"""

import json
import re
import urllib.request

from . import windows as W
from . import store

CAP_ALIASES = {
    "code": "coding", "coding": "coding",
    "reason": "reasoning", "reasoning": "reasoning",
    "context": "long-context", "long-context": "long-context", "longcontext": "long-context",
    "vision": "vision", "image": "vision",
    "fast": "fast", "cheap": "fast", "speed": "fast",
}

# keyword -> capability heuristic (used when --capability is not given)
KEYWORD_HINTS = [
    (["review", "audit", "prove", "proof", "design", "architect", "plan", "why", "debug"], "reasoning"),
    (["repo", "codebase", "refactor", "whole", "entire", "context", "migrate", "summarize"], "long-context"),
    (["screenshot", "image", "photo", "diagram", "ui", "pixel", "visual"], "vision"),
    (["quick", "fast", "small", "rename", "typo", "format", "simple"], "fast"),
]


VALID_CAPABILITIES = sorted(set(CAP_ALIASES.values()))


def normalize_capability(capability):
    """Canonical capability name, or None if unknown."""
    return CAP_ALIASES.get((capability or "").lower())


def classify_task(task):
    """Cheap heuristic capability guess from the task text (whole-word match)."""
    words = set(re.findall(r"[a-z0-9-]+", (task or "").lower()))
    caps = set()
    for hints, cap in KEYWORD_HINTS:
        if any(w in words for w in hints):
            caps.add(cap)
    if not caps:
        caps.add("coding")  # default: coding agent work
    return sorted(caps)


def smart_classify(task, local_cfg, timeout=8):
    """Optional: ask the LOCAL small model to pick capabilities. Never spends money.
    Falls back to heuristic on any failure."""
    base = local_cfg.get("base_url", "").rstrip("/")
    if not base:
        return classify_task(task), "heuristic"
    models = list_local_models(local_cfg, timeout=3)
    if not models:
        return classify_task(task), "heuristic"
    forced = local_cfg.get("force_model")
    model = forced if forced in models else models[0]
    prompt = (
        "Classify this software task. Reply with ONLY a JSON array of capabilities "
        "from: coding, reasoning, long-context, vision, fast.\nTask: " + task[:2000]
    )
    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0,
        "max_tokens": 30,
    }).encode()
    try:
        req = urllib.request.Request(base + "/chat/completions", data=body,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode())
        text = data["choices"][0]["message"]["content"]
        start, end = text.find("["), text.rfind("]")
        caps = json.loads(text[start:end + 1])
        caps = [CAP_ALIASES.get(str(c).lower(), str(c).lower()) for c in caps]
        caps = [c for c in caps if c in CAP_ALIASES.values()]
        if caps:
            return sorted(set(caps)), "local-llm"
    except Exception:
        pass
    return classify_task(task), "heuristic"


def local_level_advice(task, local_cfg, timeout=8):
    """Ask the local model for a complexity level. Advisory only; None on failure."""
    base = local_cfg.get("base_url", "").rstrip("/")
    if not base:
        return None
    models = list_local_models(local_cfg, timeout=3)
    if not models:
        return None
    forced = local_cfg.get("force_model")
    model = forced if forced in models else models[0]
    prompt = (
        "Rate the complexity of this software task as exactly one word: "
        "trivial, low, medium, high or critical. Consider blast radius and "
        "irreversibility, not length. Reply with the single word only.\nTask: " + task[:2000]
    )
    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0, "max_tokens": 8,
    }).encode()
    try:
        req = urllib.request.Request(base + "/chat/completions", data=body,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode())
        word = data["choices"][0]["message"]["content"].strip().lower().split()[0].strip(".," + chr(39) + chr(34))
        return word if word in ("trivial", "low", "medium", "high", "critical") else None
    except Exception:
        return None


def list_local_models(local_cfg, timeout=4):
    """Probe the local OpenAI-compatible endpoint; returns model ids."""
    base = local_cfg.get("base_url", "").rstrip("/")
    if not base:
        return []
    try:
        with urllib.request.urlopen(base + "/models", timeout=timeout) as resp:
            data = json.loads(resp.read().decode())
        ids = []
        for m in data.get("data", []):
            mid = m.get("id") or m.get("name")
            if mid:
                ids.append(mid)
        return ids
    except Exception:
        return []


def sub_available(sub_cfg, burns, now=None):
    """All defined windows must have headroom. Returns (ok, states)."""
    states = {}
    ok = True
    for wname, wspec in sub_cfg.get("windows", {}).items():
        st = W.window_state(burns, wspec, now=now)
        states[wname] = st
        if st["exhausted"]:
            ok = False
    return ok, states


def swe_target(task, caps):
    words = set(re.findall(r"[a-z0-9]+", (task or "").lower()))
    if words & {"architecture", "architect", "refactor", "migration", "migrate", "redesign"}:
        return "max"
    if words & {"debug", "diagnose", "complex", "regression"}:
        return "xhigh"
    if "reasoning" in caps or words & {"implement", "feature", "review"}:
        return "high"
    if words & {"docs", "documentation", "readme"}:
        return "low"
    if "fast" in caps or words & {"summarize", "handoff", "classify"}:
        return "flash"
    return "medium"


def route(cfg, task=None, capability=None, smart=False, now=None):
    """Pick the best model. Returns dict with sub, model, capabilities, source,
    reason, alternatives, local_fallback bool."""
    now = now if now is not None else W.now_ts()
    local_cfg = cfg.get("local", {})

    if capability:
        cap = normalize_capability(capability)
        if cap is None:
            return {
                "sub": None, "model": None, "source": "none",
                "reason": f"unknown capability '{capability}'. "
                          f"Valid: {', '.join(VALID_CAPABILITIES)}",
                "alternatives": [], "classifier": "flag",
                "capabilities_requested": [],
            }
        caps = [cap]
        classifier = "flag"
    elif smart:
        caps, classifier = smart_classify(task or "", local_cfg)
    else:
        caps, classifier = classify_task(task or ""), "heuristic"
    capset = set(caps)
    target = swe_target(task, capset)

    candidates = []
    for sub, sub_cfg in cfg.get("subscriptions", {}).items():
        if not sub_cfg.get("enabled", True):
            continue
        burns = sub_cfg["snapshot"] if "snapshot" in sub_cfg else store.load_burns(sub=sub)
        ok, states = sub_available(sub_cfg, burns, now=now)
        # min headroom across windows (fraction)
        headroom = 1.0
        for st in states.values():
            if st["limit"]:
                headroom = min(headroom, st["remaining"] / st["limit"])
        for model, mcfg in sub_cfg.get("models", {}).items():
            free = sub == "devin" and mcfg.get("cost_tier") == "Free"
            # Governed metered Devin frontier variants bind only to fresh
            # self-serve quota evidence, which this advisory path never probes.
            # Manual ACU windows must not advertise them as available capacity;
            # the orchestrated inventory/admission path is their only route.
            if mcfg.get("metered_frontier"):
                continue
            if not ok and not free:
                continue
            mcaps = set(mcfg.get("capabilities", []))
            matches = len(capset & mcaps)
            if not matches or ("vision" in capset and "vision" not in mcaps):
                continue
            room = headroom
            quota = {"warning": sub_cfg["warning"]} if "warning" in sub_cfg else {}
            if "live" in sub_cfg:
                live = sub_cfg["live"]
                group = live.get("models", {}).get(model)
                buckets = live.get("groups", {}).get(group) if group else None
                if buckets is None:
                    continue
                room = min(room, min(b["remaining_fraction"] for b in buckets.values()))
                if room <= 0:
                    continue
                quota = {"quota_group": group, "quota": buckets}
            pref = mcfg.get("preference", 0)
            if free:
                levels = ["low", "medium", "high", "xhigh", "max"]
                level = "medium" if target == "flash" else target
                family = "swe-2-flash" if target == "flash" else "swe-2-1"
                pref = 20 * (mcfg["family"] == family) - 3 * abs(
                    levels.index(level) - levels.index(mcfg["level"]))
                pref += model != mcfg["family"]
                room = 1.0
                quota = {"cost_tier": "Free", "max_context_tokens": mcfg["max_context_tokens"]}
            score = matches * 100 + pref + room * 10
            candidates.append({
                "sub": sub, "model": model, "source": "subscription",
                "unit": None if free else sub_cfg.get("unit", "tokens"), **quota,
                "capabilities": sorted(mcaps), "matches": matches,
                "score": round(score, 2), "headroom": round(room, 3),
                "windows": {} if free else {k: {"used": v["used"], "limit": v["limit"],
                                "pct": v["pct"], "reset_in_s": v["reset_in_s"]}
                            for k, v in states.items()},
            })

    candidates.sort(key=lambda c: (-c["matches"], c.get("cost_tier") != "Free", -c["score"]))
    if candidates:
        best = candidates[0]
        if best.get("cost_tier") == "Free":
            best["reason"] = f"Devin CLI confirms Free; closest capability fit for SWE {target}"
        else:
            best["reason"] = (f"no equally suitable verified free SWE model; "
                              f"subscription match {best['matches']}/{len(capset)}")
        best["alternatives"] = candidates[1:5]
        best["classifier"] = classifier
        best["capabilities_requested"] = sorted(capset)
        return best

    # No subscription window has headroom -> LOCAL fallback (never paid APIs)
    if local_cfg.get("enabled", True):
        models = list_local_models(local_cfg)
        if models:
            forced = local_cfg.get("force_model")
            model = forced if forced in models else models[0]
            lcaps = local_cfg.get("capabilities", ["coding", "fast"])
            return {
                "sub": "local", "model": model, "source": "local",
                "capabilities": lcaps, "matches": len(capset & set(lcaps)),
                "reason": "no eligible subscription model; using local model (no spend)",
                "alternatives": [], "classifier": classifier,
                "capabilities_requested": sorted(capset),
                "local_fallback": True,
            }

    return {
        "sub": None, "model": None, "source": "none",
        "reason": "no eligible subscription model or local endpoint; "
                  "nothing was spent. Wait for a window to free up.",
        "alternatives": [], "classifier": classifier,
        "capabilities_requested": sorted(capset),
    }