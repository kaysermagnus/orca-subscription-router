"""Orchestration policy: quota bands, correction limits and their validation.

All policy is data from config['orchestration']; this module interprets it.
Nothing here touches the network, the ledger or provider CLIs.
"""

LEVELS = ["trivial", "low", "medium", "high", "critical"]

# spec matrix: level -> (researcher, planner, implementer, reviewer)
MATRIX = {
    "trivial":  {"research": None,       "plan": None,       "implement": "swe:flash",  "review": "checks"},
    "low":      {"research": None,       "plan": "swe:medium", "implement": "swe:medium", "review": "checks"},
    "medium":   {"research": "swe:high", "plan": "swe:high", "implement": "swe:high",   "review": "swe:max"},
    "high":     {"research": "swe:max",  "plan": "frontier", "implement": "swe:max",    "review": "frontier"},
    "critical": {"research": "swe:max",  "plan": "frontier", "implement": "swe:max",    "review": "frontier-independent"},
}

FRONTIER_ROLES = {"plan", "review", "diagnose"}


def load_policy(cfg):
    pol = cfg.get("orchestration") or {}
    return {
        "state_home": pol.get("state_home"),
        "band_boundaries": pol.get("band_boundaries") or [0.05, 0.20, 0.50, 0.80],
        "corrections": {
            "same_signature_limit": 2, "post_diagnosis_limit": 1, "total_attempts_cap": 5,
            **(pol.get("corrections") or {}),
        },
        "brief_budget_tokens": int(pol.get("brief_budget_tokens") or 14000),
        "history_budget_tokens": int(pol.get("history_budget_tokens") or 2000),
        "family_priors": {"planning": "anthropic", "review": "openai",
                         "long-context": "google", "vision": "google",
                         **(pol.get("family_priors") or {})},
        "swe_efforts": {"trivial": "flash", "low": "medium", "medium": "high",
                        "high": "max", "critical": "max", **(pol.get("swe_efforts") or {})},
        "validation_commands": list(pol.get("validation_commands") or []),
    }


def validate_policy(policy):
    """Return a list of problems; empty means valid."""
    problems = []
    b = policy["band_boundaries"]
    if len(b) != 4 or any(not isinstance(x, (int, float)) or not 0 < x < 1 for x in b):
        problems.append("band_boundaries must be four fractions in (0, 1)")
    elif sorted(b) != b:
        problems.append("band_boundaries must be strictly ascending")
    corr = policy["corrections"]
    for key in ("same_signature_limit", "post_diagnosis_limit", "total_attempts_cap"):
        if not isinstance(corr.get(key), int) or corr[key] < 1 or corr[key] > 20:
            problems.append(f"corrections.{key} must be an integer in 1..20")
    if corr.get("post_diagnosis_limit", 1) > corr.get("total_attempts_cap", 5):
        problems.append("post_diagnosis_limit cannot exceed total_attempts_cap")
    for key in ("brief_budget_tokens", "history_budget_tokens"):
        if policy[key] < 1000:
            problems.append(f"{key} must be at least 1000")
    if policy["history_budget_tokens"] > policy["brief_budget_tokens"]:
        problems.append("history budget cannot exceed total brief budget")
    return problems


def band_of(frac, boundaries):
    """Map an unrounded remaining fraction to a band name.
    boundaries = [critical_only, required, high_work, all_work]."""
    if frac <= 0:
        return "never"
    crit, req, high, allw = boundaries
    if frac < crit:
        return "opt-in"
    if frac < req:
        return "critical-only"
    if frac < high:
        return "required"
    if frac < allw:
        return "high-work"
    return "all"


def frontier_eligible(frac, level, kind, boundaries, opt_in=False):
    """kind: planning/review/escalation/second-opinion. Returns (ok, reason).
    reason is one of: ok, opt-in-required, band-critical-only, band-required-only,
    band-no-optional, exhausted."""
    band = band_of(frac, boundaries)
    if band == "never":
        return False, "exhausted"
    if band == "opt-in":
        return (opt_in, "ok" if opt_in else "opt-in-required")
    if band == "critical-only":
        ok = level == "critical"
        return ok, "ok" if ok else "band-critical-only"
    if band == "required":
        if kind == "second-opinion":
            return False, "band-no-optional"
        return level in ("high", "critical"), "ok" if level in ("high", "critical") else "band-required-only"
    if band == "high-work":
        return level in ("high", "critical"), "ok" if level in ("high", "critical") else "band-required-only"
    return True, "ok"
