"""Phase-based planning: classification, impact rubric and read-only previews.

Pure logic — no network, ledger or subprocess access. The caller assembles an
inventory of candidate models with capacity metadata and passes it in.
"""

import re

from . import policy as P

# --- classification ---------------------------------------------------------

COMPLEXITY_SIGNALS = [
    ("critical", {"migration", "migrate", "rewrite", "redesign"}),
    ("high", {"refactor", "cross-service", "services", "orchestration", "integrate"}),
    ("medium", {"feature", "implement", "endpoint", "command", "support"}),
    ("low", {"test", "tests", "validation", "bump", "documentation", "docs"}),
    ("trivial", {"typo", "rename", "format", "spelling", "comment"}),
]

IMPACT_SIGNALS = [
    ("critical", {"production", "payment", "payments", "billing", "auth", "authentication",
                  "authorization", "password", "secret", "secrets", "irreversible", "delete",
                  "drop", "migration", "migrate", "deploy", "release", "database", "schema"}),
    ("high", {"across", "cross-service", "services", "contract", "api", "public", "protocol",
              "refactor", "architecture", "all"}),
    ("medium", {"feature", "endpoint", "command", "behavior", "behaviour", "user", "workflow"}),
    ("low", {"test", "tests", "internal", "validation", "logging"}),
    ("trivial", {"typo", "spelling", "comment", "docs", "documentation", "readme", "wording"}),
]

ROLE_CAPS = {
    "research": {"coding", "long-context"},
    "plan": {"reasoning", "long-context"},
    "implement": {"coding"},
    "review": {"reasoning"},
    "diagnose": {"reasoning"},
}

# rough input estimates per role; context fit requires ctx >= estimate + reserve
BRIEF_ESTIMATES = {"research": 14000, "plan": 14000, "implement": 14000,
                   "review": 10000, "diagnose": 10000, "correct": 12000}
OUTPUT_RESERVE = 4096


def _words(task):
    return set(re.findall(r"[a-z0-9-]+", (task or "").lower()))


def _level_from_signals(words, signals):
    best = None
    for level, keys in signals:
        if words & keys:
            best = level
            break  # signals are ordered strongest-first
    return best


def _complexity(words):
    """Mechanical-edit words beat low-level domain words but not feature work."""
    hits = {level for level, keys in COMPLEXITY_SIGNALS if words & keys}
    for strong in ("critical", "high", "medium"):
        if strong in hits:
            return strong
    if "trivial" in hits:
        return "trivial"
    if "low" in hits:
        return "low"
    return None


def classify(task, local_advice=None):
    """Return (complexity, impact, level, reasons, capabilities).
    local_advice: optional level string from the local model; it may raise but
    never lower the rule-based level."""
    words = _words(task)
    complexity = _complexity(words)
    impact = _level_from_signals(words, IMPACT_SIGNALS)
    reasons = []
    if complexity is None:
        complexity = "medium"
        reasons.append("unclear scope: complexity defaulted to medium")
    if impact is None:
        impact = "low"
        reasons.append("no impact signals: defaulted to low")
    level = max((complexity, impact), key=lambda x: P.LEVELS.index(x))
    if local_advice in P.LEVELS and P.LEVELS.index(local_advice) > P.LEVELS.index(level):
        reasons.append(f"local model raised level to {local_advice}")
        level = local_advice
    if impact != level and complexity != level:
        pass
    elif P.LEVELS.index(impact) > P.LEVELS.index(complexity):
        reasons.append(f"impact override: {impact} impact dominates {complexity} complexity")
    caps = {"coding"}
    if level in ("high", "critical"):
        caps.add("long-context")
        caps.add("reasoning")
    if words & {"screenshot", "image", "diagram", "visual", "ui", "pixel"}:
        caps.add("vision")
    if level in ("trivial", "low"):
        caps.add("fast")
    return complexity, impact, level, reasons, sorted(caps)


def phases_for(level):
    """Ordered phase list for the level, from the spec matrix."""
    row = P.MATRIX[level]
    out = []
    if row["research"]:
        out.append({"purpose": "research", "role": "research", "target": row["research"]})
    if row["plan"]:
        out.append({"purpose": "planning", "role": "plan", "target": row["plan"]})
    out.append({"purpose": "implementation", "role": "implement", "target": row["implement"]})
    out.append({"purpose": "validation", "role": "checks", "target": "checks"})
    if row["review"] != "checks":
        independent = row["review"] == "frontier-independent"
        out.append({"purpose": "review", "role": "review", "target": row["review"],
                    "independent_family": independent})
    return out


# --- selection ---------------------------------------------------------------

def context_fits(model_ctx, role):
    if not model_ctx:
        return False
    return model_ctx >= BRIEF_ESTIMATES.get(role, 12000) + OUTPUT_RESERVE


def role_capabilities(role, task_caps):
    caps = set(ROLE_CAPS.get(role, {"coding"}))
    if "vision" in task_caps:
        caps.add("vision")
    if "long-context" in task_caps:
        caps.add("long-context")
    return caps


SWE_ORDER = ["flash", "low", "medium", "high", "xhigh", "max"]


def select_swe(inventory, effort, role, task_caps):
    """Pick a verified free SWE variant for the effort tier, or (None, blocker).
    Exact effort first, then nearest higher, then nearest lower."""
    caps = role_capabilities(role, task_caps)
    capable = []
    for m in inventory:
        if m.get("source") != "swe" or not m.get("verified_free"):
            continue
        if not caps <= set(m.get("capabilities", [])):
            continue
        if not context_fits(m.get("max_context_tokens"), role):
            continue
        capable.append(m)
    if not capable:
        return None, f"no verified free SWE {effort} variant fits {sorted(caps)}"

    def rank(m):
        have = SWE_ORDER.index(m.get("effort")) if m.get("effort") in SWE_ORDER else 0
        want = SWE_ORDER.index(effort) if effort in SWE_ORDER else 2
        if effort == "flash":
            # flash tier means the swe-2-flash family at its lowest level
            fam = 0 if m.get("swe_family") == "swe-2-flash" else 1
            return (fam, have, m["model"])
        fam = 0 if m.get("swe_family") == "swe-2-1" else 1  # current generation first
        exact = 0 if have == want else 1
        direction = 0 if have >= want else 1  # prefer not under-powering
        return (exact, fam, direction, abs(have - want), m["model"])
    capable.sort(key=rank)
    return capable[0], None


def conservation_key(cand):
    """fixed-expiring first, then rolling aging-out, idle rolling, unknown last."""
    cons = cand.get("conservation") or {}
    kind = cons.get("kind")
    ts = cons.get("ts")
    if kind == "fixed":
        return (0, ts if ts is not None else float("inf"))
    if kind == "rolling":
        return (1, ts if ts is not None else float("inf"))
    if kind == "idle-rolling":
        return (2, 0)
    return (3, 0)


def select_frontier(inventory, role, level, task_caps, pol, exclude_families=(),
                    prefer_family=None, opt_in=False):
    """Pick an eligible frontier model. Returns (candidate, blocker, notes)."""
    caps = role_capabilities(role, task_caps)
    notes = []
    eligible = []
    for m in inventory:
        if m.get("tier") != "frontier":
            continue
        if m.get("family") in exclude_families or not m.get("family"):
            continue
        if not caps <= set(m.get("capabilities", [])):
            continue
        if not context_fits(m.get("max_context_tokens"), role):
            continue
        frac = m.get("frontier_fraction")
        if frac is None:
            continue
        ok, why = P.frontier_eligible(frac, level, "planning" if role == "plan" else role,
                                      pol["band_boundaries"], opt_in=opt_in)
        if not ok:
            continue
        eligible.append((m, why))
    if not eligible:
        return None, (f"no eligible frontier model for {role} at {level} "
                      f"(families excluded: {sorted(exclude_families) or 'none'})"), notes
    # prefer configured family prior, then conservation value, then headroom, then id
    def rank(item):
        m, why = item
        prior = 0 if prefer_family and m.get("family") == prefer_family else 1
        return (prior, conservation_key(m), -(m.get("frontier_fraction") or 0), m["model"])
    eligible.sort(key=rank)
    chosen, why = eligible[0]
    if why == "ok" and chosen.get("manual_evidence"):
        notes.append("manual-evidence: quota relies on user-recorded burns")
    if chosen.get("frontier_fraction", 1) < pol["band_boundaries"][0]:
        notes.append("opt-in band: per-phase user confirmation required")
    return chosen, None, notes


def build_preview(task, inventory, pol, local_advice=None, opt_in=False,
                  review_target_override=None, planner_family_override=None,
                  planner_family_required=False, use_preview_planner=True):
    """Assemble the full read-only preview object.

    review_target_override substitutes the review phase target (review
    conservation's bounded lower-cost reduction); it never applies to any
    other phase and callers compute it only within the assurance floor.
    planner_family_override binds independent review to the durable planner of
    an existing task instead of the hypothetical planner in this preview;
    planner_family_required fails closed when that durable evidence is absent.
    use_preview_planner is for hypothetical whole-task previews only; existing-task
    review/escalation dispatch passes False so a missing historical planner means
    no exclusion rather than rebinding independence to a planner that never ran.
    """
    complexity, impact, level, reasons, task_caps = classify(task, local_advice=local_advice)
    phases = []
    planner_family = None
    for ph in phases_for(level):
        role, target = ph["role"], ph["target"]
        if role == "review" and review_target_override:
            target = review_target_override
        entry = {"purpose": ph["purpose"], "role": role, "required_capabilities":
                 sorted(role_capabilities(role, set(task_caps))) if role in ROLE_CAPS else [],
                 "agent": None, "model": None, "allocation": None,
                 "reason": None, "blocker": None, "notes": []}
        if role == "checks":
            entry.update(agent="local", model="deterministic-checks", allocation="n/a",
                         reason="tests, build and lint run locally; no model involved")
        elif target.startswith("swe:"):
            effort = target.split(":", 1)[1]
            m, blocker = select_swe(inventory, effort, role, set(task_caps))
            if m:
                entry.update(agent=m["sub"], model=m["model"], allocation=effort,
                             reason=f"verified free SWE {effort} worker")
            else:
                sub, alt_blocker = select_subscription_fallback(inventory, role, set(task_caps))
                if sub:
                    entry.update(agent=sub["sub"], model=sub["model"], allocation=effort,
                                 reason=f"substitute: {blocker}; using subscription capacity",
                                 notes=["non-free fallback: consumes subscription quota"])
                else:
                    entry["blocker"] = blocker if not alt_blocker else f"{blocker}; {alt_blocker}"
        elif target.startswith("frontier"):
            excl = set()
            prefer = pol["family_priors"].get("planning" if role == "plan" else "review")
            if ph.get("independent_family"):
                if planner_family_override is not None or planner_family_required:
                    if planner_family_override:
                        excl.add(planner_family_override)
                    else:
                        entry["blocker"] = ("planner family evidence unavailable for "
                                            "independent review")
                        phases.append(entry)
                        continue
                elif use_preview_planner and planner_family:
                    excl.add(planner_family)
            m, blocker, notes = select_frontier(inventory, role, level, set(task_caps), pol,
                                                exclude_families=excl, prefer_family=prefer,
                                                opt_in=opt_in)
            if m:
                entry.update(agent=m["sub"], model=m["model"], allocation="frontier",
                             reason=f"frontier {role} ({m.get('family')})", notes=notes)
                if role == "plan":
                    planner_family = m.get("family")
            else:
                entry["blocker"] = blocker
        phases.append(entry)
    blocked = any(p["blocker"] for p in phases if p["role"] != "checks")
    return {
        "task": task,
        "complexity": complexity,
        "impact": impact,
        "level": level,
        "reasons": reasons,
        "phases": phases,
        "blocked": blocked,
    }


def select_subscription_fallback(inventory, role, task_caps):
    """Any capable non-frontier or frontier subscription model when SWE is missing."""
    caps = role_capabilities(role, task_caps)
    best = None
    for m in inventory:
        if m.get("source") in (None, "swe") or not m.get("capabilities"):
            continue
        if not caps <= set(m["capabilities"]):
            continue
        if not context_fits(m.get("max_context_tokens"), role):
            continue
        if m.get("exhausted"):
            continue
        # Quota-unmapped metered capacity is unverifiable: it is excluded from
        # routing exactly like missing quota evidence, never a fallback.
        if m.get("capacity_unmapped"):
            continue
        if m.get("metered_frontier") and m.get("frontier_fraction") is None:
            continue
        if best is None or (m.get("frontier_fraction") or 0) > (best.get("frontier_fraction") or 0):
            best = m
    return best, "no capable subscription fallback" if best is None else None
