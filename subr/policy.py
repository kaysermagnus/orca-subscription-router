"""Orchestration policy: quota bands, correction limits and their validation.

All policy is data from config['orchestration']; this module interprets it.
Nothing here touches the network, the ledger or provider CLIs.
"""

import math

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

CAPACITY_KEYS = {
    "quota_freshness_seconds", "probe_timeout_seconds", "failover_count",
    "artifact_settling_grace_seconds", "cost_weights", "unknown_conversion_fractions",
    "review_conservation", "output_reserve_tokens", "cost_class_thresholds",
    "quota_conversion_units_per_window",
}
REVIEW_CONSERVATION_KEYS = {
    "allow_focused_delta", "allow_lower_cost_independent",
    "require_exact_coverage_for_reduction", "lower_cost_effort",
}
REVIEW_CONSERVATION_BOOL_KEYS = {
    "allow_focused_delta", "allow_lower_cost_independent",
    "require_exact_coverage_for_reduction",
}
SWE_EFFORT_LEVELS = {"flash", "low", "medium", "high", "xhigh", "max"}
DEFAULT_COST_WEIGHTS = {
    "input_token": 1.0,
    "context_token": 1.0,
    "diff_token": 1.0,
    "output_token": 1.0,
}
DEFAULT_REVIEW_CONSERVATION = {
    "allow_focused_delta": True,
    "allow_lower_cost_independent": True,
    "require_exact_coverage_for_reduction": True,
    "lower_cost_effort": "medium",
}
DEFAULT_OUTPUT_RESERVE_TOKENS = 4096
DEFAULT_COST_CLASS_THRESHOLDS = {"medium": 20000, "large": 80000}
COST_CLASS_THRESHOLD_KEYS = {"medium", "large"}


def load_capacity_policy(raw):
    """Normalize capacity configuration while preserving invalid values for validation."""
    if not isinstance(raw, dict):
        return raw
    cap = dict(raw)
    cap.setdefault("quota_freshness_seconds", 30)
    cap.setdefault("probe_timeout_seconds", 10)
    cap.setdefault("failover_count", 1)
    cap.setdefault("artifact_settling_grace_seconds", 30)
    cap.setdefault("output_reserve_tokens", DEFAULT_OUTPUT_RESERVE_TOKENS)
    if "cost_class_thresholds" not in cap:
        cap["cost_class_thresholds"] = dict(DEFAULT_COST_CLASS_THRESHOLDS)
    elif isinstance(cap["cost_class_thresholds"], dict):
        cap["cost_class_thresholds"] = {
            **DEFAULT_COST_CLASS_THRESHOLDS, **cap["cost_class_thresholds"]}
    if "quota_conversion_units_per_window" not in cap:
        cap["quota_conversion_units_per_window"] = {}
    elif isinstance(cap["quota_conversion_units_per_window"], dict):
        cap["quota_conversion_units_per_window"] = dict(cap["quota_conversion_units_per_window"])
    if "cost_weights" not in cap:
        cap["cost_weights"] = dict(DEFAULT_COST_WEIGHTS)
    elif isinstance(cap["cost_weights"], dict):
        cap["cost_weights"] = {**DEFAULT_COST_WEIGHTS, **cap["cost_weights"]}
    if "unknown_conversion_fractions" not in cap:
        cap["unknown_conversion_fractions"] = {}
    elif isinstance(cap["unknown_conversion_fractions"], dict):
        cap["unknown_conversion_fractions"] = dict(cap["unknown_conversion_fractions"])
    if "review_conservation" not in cap:
        cap["review_conservation"] = dict(DEFAULT_REVIEW_CONSERVATION)
    elif isinstance(cap["review_conservation"], dict):
        cap["review_conservation"] = {
            **DEFAULT_REVIEW_CONSERVATION, **cap["review_conservation"]}
    return cap


def _finite_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def validate_capacity_policy(capacity):
    """Return capacity-configuration problems; empty means valid."""
    if not isinstance(capacity, dict):
        return ["capacity must be an object"]
    problems = []
    unknown = sorted((k for k in capacity
                     if k not in CAPACITY_KEYS and not str(k).startswith("_")), key=str)
    if unknown:
        problems.append("unknown capacity keys: " + ", ".join(map(str, unknown)))

    freshness = capacity.get("quota_freshness_seconds")
    if not _finite_number(freshness) or not 0 <= freshness <= 120:
        problems.append("quota_freshness_seconds must be a number in 0..120")
    timeout = capacity.get("probe_timeout_seconds")
    if not _finite_number(timeout) or not 1 <= timeout <= 30:
        problems.append("probe_timeout_seconds must be a number in 1..30")
    failover = capacity.get("failover_count")
    if not isinstance(failover, int) or isinstance(failover, bool) or not 0 <= failover <= 3:
        problems.append("failover_count must be an integer in 0..3")
    grace = capacity.get("artifact_settling_grace_seconds")
    if not _finite_number(grace) or not 1 <= grace <= 300:
        problems.append("artifact_settling_grace_seconds must be a number in 1..300")

    reserve = capacity.get("output_reserve_tokens")
    if (not isinstance(reserve, int) or isinstance(reserve, bool)
            or not 1 <= reserve <= 32768):
        problems.append("output_reserve_tokens must be an integer in 1..32768")

    thresholds = capacity.get("cost_class_thresholds")
    if not isinstance(thresholds, dict):
        problems.append("cost_class_thresholds must be an object with medium and large integer thresholds")
    else:
        unknown_thresholds = sorted(set(thresholds) - COST_CLASS_THRESHOLD_KEYS, key=str)
        if unknown_thresholds:
            problems.append("unknown cost_class_thresholds keys: "
                            + ", ".join(map(str, unknown_thresholds)))
        for key in sorted(COST_CLASS_THRESHOLD_KEYS):
            value = thresholds.get(key)
            if (not isinstance(value, int) or isinstance(value, bool)
                    or not 1 <= value <= 10000000):
                problems.append(f"cost_class_thresholds.{key} must be an integer in 1..10000000")
        if (isinstance(thresholds.get("medium"), int) and not isinstance(thresholds.get("medium"), bool)
                and isinstance(thresholds.get("large"), int) and not isinstance(thresholds.get("large"), bool)
                and thresholds["medium"] >= thresholds["large"]):
            problems.append("cost_class_thresholds.medium must be lower than cost_class_thresholds.large")

    conversion = capacity.get("quota_conversion_units_per_window")
    if not isinstance(conversion, dict):
        problems.append("quota_conversion_units_per_window must be an integration->group->window object")
    else:
        for integration, groups in conversion.items():
            if not isinstance(integration, str) or not integration.strip():
                problems.append("quota_conversion_units_per_window integration keys must be non-empty strings")
            if not isinstance(groups, dict):
                problems.append(f"quota_conversion_units_per_window.{integration} must be an object")
                continue
            for group, windows in groups.items():
                prefix = f"quota_conversion_units_per_window.{integration}.{group}"
                if not isinstance(group, str) or not group.strip():
                    problems.append(f"quota_conversion_units_per_window.{integration} group keys must be non-empty strings")
                if not isinstance(windows, dict):
                    problems.append(prefix + " must be an object keyed by window")
                    continue
                if not windows:
                    problems.append(prefix + " must not be empty")
                for window, units in windows.items():
                    if not isinstance(window, str) or not window.strip():
                        problems.append(prefix + " window keys must be non-empty strings")
                    if not _finite_number(units) or units <= 0:
                        problems.append(f"{prefix}.{window} must be a positive finite number")

    weights = capacity.get("cost_weights")
    if not isinstance(weights, dict):
        problems.append("cost_weights must be an object of non-negative numeric weights")
    else:
        for key, value in weights.items():
            if not isinstance(key, str) or not key.strip():
                problems.append("cost_weights keys must be non-empty strings")
            if not _finite_number(value) or value < 0:
                problems.append(f"cost_weights.{key} must be a non-negative finite number")

    fractions = capacity.get("unknown_conversion_fractions")
    if not isinstance(fractions, dict):
        problems.append("unknown_conversion_fractions must be an object keyed by window")
    else:
        for window, fraction in fractions.items():
            if not isinstance(window, str) or not window.strip():
                problems.append("unknown_conversion_fractions keys must be non-empty window names")
            if not _finite_number(fraction) or not 0 < fraction <= 0.25:
                problems.append(
                    f"unknown_conversion_fractions.{window} must be in (0, 0.25]")

    review = capacity.get("review_conservation")
    if not isinstance(review, dict):
        problems.append("review_conservation must be an object")
    else:
        unknown_review = sorted((k for k in review
                                if k not in REVIEW_CONSERVATION_KEYS and not str(k).startswith("_")), key=str)
        if unknown_review:
            problems.append("unknown review_conservation keys: " + ", ".join(map(str, unknown_review)))
        for key in sorted(REVIEW_CONSERVATION_BOOL_KEYS):
            if not isinstance(review.get(key), bool):
                problems.append(f"review_conservation.{key} must be a boolean")
        effort = review.get("lower_cost_effort")
        if not isinstance(effort, str) or effort not in SWE_EFFORT_LEVELS:
            problems.append("review_conservation.lower_cost_effort must be one of "
                            + ", ".join(sorted(SWE_EFFORT_LEVELS)))
        if review.get("require_exact_coverage_for_reduction") is False:
            problems.append("review_conservation.require_exact_coverage_for_reduction cannot be disabled")
    return problems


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
        # the operator rollback knob the memory design promised: "rollback means
        # disabling recall — task execution is unaffected because memory never
        # authorizes anything". absent means enabled — the shipped default —
        # and the knob only gates RECALL; retention and consolidation continue,
        # so re-enabling picks the memory back up exactly where it was. the raw
        # value is carried unconverted: bool() coercion would turn the string
        # "false" into True — the dangerous direction for a safety knob, the
        # operator believing memory is off while it quietly stays on
        "recall_enabled": pol.get("recall_enabled", True),
        # the opt-in Hindsight declaration, carried raw — validation is a data-
        # boundary decision made at the adapter boundary, not a routing concern
        "hindsight": pol.get("hindsight"),
        "family_priors": {"planning": "anthropic", "review": "openai",
                         "long-context": "google", "vision": "google",
                         **(pol.get("family_priors") or {})},
        "swe_efforts": {"trivial": "flash", "low": "medium", "medium": "high",
                        "high": "max", "critical": "max", **(pol.get("swe_efforts") or {})},
        # validation commands are machine-selected shell gates. Preserve malformed
        # values for validate_policy rather than coercing them: list("cmd") would
        # turn one bad string into many one-character commands.
        "validation_commands": (list(pol["validation_commands"])
                                if isinstance(pol.get("validation_commands"), list)
                                else pol.get("validation_commands", [])),
        "capacity": load_capacity_policy(pol.get("capacity", {})),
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
    if policy["history_budget_tokens"] > 2000:
        # the memory spec caps historical recall at 2,000 tokens within the
        # brief budget — the knob tightens that ceiling, it never loosens it
        problems.append("history budget cannot exceed 2000 (the spec ceiling)")

    commands = policy.get("validation_commands")
    if (not isinstance(commands, list)
            or any(not isinstance(command, str) or not command.strip()
                   for command in commands)):
        problems.append("validation_commands must be a list of non-empty strings")

    if not isinstance(policy["recall_enabled"], bool):
        problems.append("recall_enabled must be a boolean — true or false, not "
                        f"{policy['recall_enabled']!r}; the dispatch gate treats "
                        "anything but literal true as disabled")
    problems.extend(validate_capacity_policy(policy.get("capacity")))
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
