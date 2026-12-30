"""Supervised execution: dispatch, reconciliation and correction loops.

The coordinator (this module) is the only writer of orchestrator state.
Workers are processes launched through Orca; they communicate results ONLY
through validated result artifacts. Dispatch is asynchronous: `run` launches
and returns; `resume` reconciles. Tests inject fake launchers — nothing here
launches a real agent unless wired through the CLI.
"""

import copy
import hashlib
import inspect
import json
import math
import os
import re
import stat
import sys
import time
import uuid

from . import capacity as CAP
from . import contexts, integrations, launch as launchmod, plan as planmod
from . import terminal as terminalmod
from . import policy as P
from . import reviewcons
from . import hindsight as hsmod
from . import memory as memmod
from . import taskstore as TS

RESULT_NAME = "result.json"
MALFORMED_ARTIFACT_GRACE_SECONDS = 2.0
ARTIFACT_MTIME_GRACE_SECONDS = 2.0


class OperatorReactivationError(RuntimeError):
    """A requested human reactivation does not satisfy the zero-effect contract."""


class OperatorAcceptanceError(RuntimeError):
    """A requested operator acceptance of an invalid artifact is not admissible."""


class OperatorContinuationError(RuntimeError):
    """A requested correction-cap continuation does not satisfy its evidence contract."""


def new_attempt_id():
    return "att-" + uuid.uuid4().hex[:8]


def evidence_dir(root, repo_id, task_id):
    path = os.path.join(root, "repositories", repo_id, "tasks", task_id)
    os.makedirs(path, exist_ok=True)
    return path


def artifact_path(root, repo_id, task_id, attempt_id):
    return os.path.join(evidence_dir(root, repo_id, task_id), f"{attempt_id}.{RESULT_NAME}")


def path_within(path, parent):
    """True when path is the parent or inside it after symlink resolution."""
    try:
        real_path = os.path.realpath(path)
        real_parent = os.path.realpath(parent)
        return os.path.commonpath([real_path, real_parent]) == real_parent
    except (OSError, TypeError, ValueError):
        return False


def invoke_launcher(launcher, agent, model, prompt, checkout, **metadata):
    """Call injected launchers while preserving the old four-argument test seam."""
    try:
        signature = inspect.signature(launcher)
    except (TypeError, ValueError):
        return launcher(agent, model, prompt, checkout)
    params = signature.parameters
    if not any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        metadata = {k: v for k, v in metadata.items() if k in params}
    return launcher(agent, model, prompt, checkout, **metadata)


def validate_receipt_capacity_binding(receipt, admission):
    """Require launcher receipts to preserve the exact final admission identity."""
    if admission is None:
        return
    if not isinstance(receipt, dict):
        raise launchmod.AmbiguousLaunch(
            "launch receipt is unstructured and cannot bind final capacity admission")
    bound = receipt.get("capacity_admission")
    if not isinstance(bound, dict):
        raise launchmod.AmbiguousLaunch(
            "launch receipt does not bind final capacity admission",
            receipt=receipt)
    mismatches = []
    for key in ("id", "lineage_id", "version", "probe_ts", "integration",
                "quota_group", "instruction_fingerprint"):
        if bound.get(key) != admission.get(key):
            mismatches.append(key)
    if mismatches:
        raise launchmod.AmbiguousLaunch(
            "launch receipt capacity admission mismatches final evidence: "
            + ", ".join(mismatches), receipt=receipt)


def normalize_receipt(receipt):
    """Store launcher evidence without confusing it with completion evidence."""
    if isinstance(receipt, dict):
        return receipt
    return {"format": "unstructured", "raw": str(receipt)[:1000]}


def inventory_pin(agent, model, inventory):
    """Verify the assignment is still an exact, eligible inventory entry."""
    entry = next((m for m in inventory if m.get("sub") == agent and m.get("model") == model), None)
    if entry is None:
        return None, f"no exact inventory entry for {agent}/{model}"
    if agent == "devin":
        free_pin = entry.get("source") == "swe" and entry.get("verified_free") is True
        metered_pin = bool(entry.get("metered_frontier"))
        if not free_pin and not metered_pin:
            return None, ("Devin pin is neither a verified-free standalone SWE variant "
                          "nor a governed metered frontier variant")
        if metered_pin:
            if entry.get("capacity_unmapped") or entry.get("frontier_fraction") is None:
                return None, ("Devin metered frontier pin lacks verifiable shared-quota "
                              "binding in the current inventory")
    return {
        "agent": agent,
        "model": model,
        "method": "exact-inventory-id",
        "source": entry.get("source"),
        "family": entry.get("family"),
        "verified_free": entry.get("verified_free"),
        "metered_frontier": bool(entry.get("metered_frontier")),
        "frontier_fraction": entry.get("frontier_fraction"),
    }, None


def pending_attempt(db, task_id):
    return db.execute(
        "SELECT id, phase, role, agent, model, started_ts, status, evidence "
        "FROM attempts WHERE task_id=? AND status IN ('dispatched','launch-ambiguous') "
        "ORDER BY started_ts DESC LIMIT 1", (task_id,)).fetchone()


def active_state_for_role(role):
    return {"research": "researching", "plan": "planning", "implement": "implementing",
            "correct": "correcting", "diagnose": "diagnosing", "review": "reviewing"}.get(role, "planned")


def preimplementation_recovery_target(db, task):
    """First pre-implementation phase still unproven for a task, if any.

    Correction after implementation returns to validation, but a failure before
    an accepted plan revision must re-enter research/planning rather than skip
    ahead to checks. `plan_revision` is the durable acceptance evidence for the
    plan phase; a successful research attempt is the durable evidence for
    research. Contradictory or missing evidence simply re-runs the earlier
    phase instead of inferring approval-sensitive completion.
    """
    if (task.get("plan_revision") or 0) != 0:
        return None
    seq = phase_sequence(task.get("level") or "medium")
    if "plan" not in seq:
        return None
    if "research" in seq:
        row = db.execute(
            "SELECT 1 FROM attempts WHERE task_id=? AND role='research' "
            "AND status='success' LIMIT 1", (task["id"],)).fetchone()
        if row is None:
            return "research"
    return "plan"




def finish_terminal_attempt(db, attempt_id, status, usage=None, evidence=None,
                            zero_usage=False, proof=None, terminal_ts=None,
                            probe_cache=None, usage_fractions=None):
    """Close an attempt and reconcile any capacity reservation exactly once.

    ``zero_usage`` is accepted only with explicit host/launcher proof. Without
    that proof a terminal worker is accounted as consumed conservatively. The
    proof is merged into the same atomic close write so a crash before
    reconciliation still leaves durable zero-consumption evidence; the restart
    sweep never infers consumption outcomes from bare status strings.
    """
    # once-only close: a terminal attempt is immutable. concurrent or repeated
    # close paths must never overwrite the first close's status, timestamps or
    # evidence. The check, the evidence read-modify-write, the close write and
    # the reservation reconciliation are one write transaction — the dispatch
    # error paths call this outside any caller transaction, and BEGIN IMMEDIATE
    # is the only barrier that keeps a concurrent coordinator's close from
    # racing between the check and the write (write_transaction composes via
    # savepoints where a caller already holds one).
    with TS.write_transaction(db):
        prior = db.execute("SELECT ended_ts FROM attempts WHERE id=?", (attempt_id,)).fetchone()
        if prior is not None and prior["ended_ts"] is not None:
            raise CAP.CapacityReservationError(
                [f"attempt {attempt_id} is already closed; terminal closes are once-only"])
        if evidence or (zero_usage and proof is not None):
            # TS.finish_attempt writes evidence wholesale; closing an attempt must
            # never erase the dispatch evidence chain, so new evidence is always
            # merged over the durable record rather than replacing it.
            row = db.execute("SELECT evidence FROM attempts WHERE id=?", (attempt_id,)).fetchone()
            merged = {}
            if row is not None and row["evidence"]:
                try:
                    loaded = json.loads(row["evidence"])
                    if isinstance(loaded, dict):
                        merged = loaded
                except (TypeError, json.JSONDecodeError):
                    merged = {}
            if evidence:
                merged.update(evidence)
            if zero_usage and proof is not None:
                merged["capacity_zero_usage_proof"] = proof
            evidence = merged
        TS.finish_attempt(db, attempt_id, status, usage=usage, evidence=evidence)
        try:
            return CAP.reconcile_attempt_reservations(
                db, attempt_id, terminal=True, zero_usage=zero_usage, proof=proof,
                terminal_ts=terminal_ts, probe_cache=probe_cache, usage_fractions=usage_fractions)
        except (CAP.CapacityReservationError, CAP.CapacityValidationError) as exc:
            # Reconciliation failure must never free or duplicate capacity. Leave the
            # reservation in its prior counted state and make the operator-visible
            # failure part of the attempt evidence instead of crashing resume.
            # The merge is inline rather than update_attempt_evidence: this write
            # happens inside the close transaction where ended_ts is already set,
            # and the immutability guard on the shared helper exists precisely to
            # reject writes that are not part of the closing transaction.
            row = db.execute("SELECT evidence FROM attempts WHERE id=?", (attempt_id,)).fetchone()
            merged = {}
            if row is not None and row["evidence"]:
                try:
                    loaded = json.loads(row["evidence"])
                    if isinstance(loaded, dict):
                        merged = loaded
                except (TypeError, json.JSONDecodeError):
                    merged = {}
            merged["capacity_reconciliation_error"] = str(exc)
            merged["capacity_reservation_fail_closed"] = True
            db.execute("UPDATE attempts SET evidence=? WHERE id=?",
                       (json.dumps(merged, sort_keys=True), attempt_id))
            return {"status": "reconciliation-error", "error": str(exc), "changed": 0}


def zero_usage_proof(kind, error):
    proof = {"kind": kind, "error": str(error), "authoritative": "launcher-pre-effect-contract"}
    evidence = getattr(error, "evidence", None)
    if isinstance(evidence, dict) and evidence:
        proof["evidence"] = evidence
    return proof


def latest_task(db, task_id):
    return TS.get_task(db, task_id)


def normalize_signature(check):
    """Failure signature: check name + failing test/error class, never raw output."""
    test = check.get("test") or check.get("test_id") or ""
    err = check.get("error_class") or ""
    if test:
        return f"{check.get('name', '?')}:{test}"
    if err:
        return f"{check.get('name', '?')}:{err}"
    return str(check.get("name", "?"))


def run_task(db, task_text, checkout, inventory, pol, launcher, root=None, now=None,
             allow_supervised_read_only=False, capacity_probe=None, quota_probe_cache=None):
    """Create a task and start execution. Critical levels gate on plan approval
    before any edit phase; planning may proceed. Returns (task_id, action, detail)."""
    now = time.time() if now is None else now
    root = root or TS.orch_root()
    checkout = contexts.canonical_checkout(checkout)
    execution_inventory = integrations.execution_inventory(inventory)
    preview = planmod.build_preview(task_text, execution_inventory, pol)
    if preview["blocked"]:
        # Inventory-time band eligibility is opt-in blind. Metered frontier
        # capacity in the opt-in band is assignable in principle: exact
        # per-phase admission decides at dispatch on fresh evidence. Accept the
        # relaxed preview only when every frontier assignment is metered and
        # therefore governed by serialized capacity admission.
        relaxed = planmod.build_preview(task_text, execution_inventory, pol, opt_in=True)
        if not relaxed["blocked"] and all(
                metered_capacity_assignment(ph.get("agent"), ph.get("model"), execution_inventory)
                for ph in relaxed["phases"]
                if ph.get("allocation") == "frontier"):
            preview = relaxed
    if preview["blocked"]:
        return None, "blocked", "preview has unassignable phases; nothing created"
    contexts.checkpoint(checkout)  # fail before creating anything if the checkout is unusable
    repo_id = TS.resolve_repo(db, checkout)
    tid = TS.create_task(db, repo_id, task_text, level=preview["level"])
    # record the preview as the plan-of-record for phase sequencing
    task = TS.get_task(db, tid)
    first = phase_sequence(preview["level"])[0]
    TS.transition(db, tid, task["version"], "coordinator", "planned",
                  {"level": preview["level"], "sequence": phase_sequence(preview["level"]),
                   "phases": [{"role": p["role"], "agent": p["agent"], "model": p["model"]}
                              for p in preview["phases"]]},
                  phase=first, level=preview["level"],
                  state={"research": "researching", "plan": "planning",
                         "implement": "implementing"}.get(first, "planned"),
                  next_action=f"dispatch {first}")
    task = TS.get_task(db, tid)
    if preview["level"] == "critical":
        # critical changes require explicit plan approval before edits;
        # research/planning may proceed first, edits wait for `subr approve`.
        pass
    ok, detail = dispatch(db, task, checkout, inventory, pol, launcher, root=root,
                          allow_supervised_read_only=allow_supervised_read_only,
                          capacity_probe=capacity_probe, quota_probe_cache=quota_probe_cache)
    return tid, "dispatched" if ok else "deferred", detail


def edits_gated(task, pol, db=None):
    """Critical implementation and post-plan corrections require plan approval.

    A correction before the first successful plan revision is legacy initial
    plan repair only when durable evidence shows a failed/invalidated planning
    attempt and no implementation, validation, review or prior correction
    attempt. Anything less exact fails closed to the historical approval gate.
    """
    if task.get("level") != "critical":
        return False
    if task.get("phase") not in ("implement", "correct"):
        return False
    if (task.get("phase") == "correct" and (task.get("plan_revision") or 0) == 0
            and db is not None):
        row = db.execute(
            "SELECT 1 FROM attempts WHERE task_id=? AND ("
            "role IN ('implement', 'checks', 'review') OR "
            "(role='correct' AND status IN ('success', 'failed', 'invalid-artifact'))"
            ") LIMIT 1",
            (task["id"],)).fetchone()
        if row is None:
            # Legacy pre-plan correction evidence must name planning itself,
            # and no post-planning or prior correction attempt may exist.
            # Without that narrow evidence there is no proof this correction is
            # initial plan repair rather than unapproved implementation, so the
            # approval gate stays closed.
            plan_row = db.execute(
                "SELECT 1 FROM attempts WHERE task_id=? AND role='plan' "
                "AND status IN ('failed','invalid-artifact') LIMIT 1",
                (task["id"],)).fetchone()
            if plan_row is not None:
                return False
    return task["approved_plan_revision"] < max(1, task["plan_revision"])



# --- capacity admission ----------------------------------------------------------

def metered_capacity_agent(agent):
    """Agents whose hosted launch capacity requires first-class admission."""
    return agent == "antigravity"


def metered_capacity_entry(entry):
    """Inventory entries whose hosted launch capacity requires admission.

    Antigravity hosted models are always metered. Devin free SWE workers are
    not; only catalog-verified, operator-enabled metered frontier variants are.
    """
    if entry.get("sub") == "antigravity":
        return True
    return entry.get("sub") == "devin" and bool(entry.get("metered_frontier"))


def metered_capacity_assignment(agent, model, inventory):
    """Whether this exact agent+model assignment requires capacity admission."""
    if agent == "antigravity":
        return True
    if agent != "devin" or not model:
        return False
    entry = next((m for m in inventory
                  if m.get("sub") == "devin" and m.get("model") == model), None)
    return bool(entry and entry.get("metered_frontier"))


def capacity_role(role):
    if role == "correct":
        return "implement"
    if role == "diagnose":
        return "review"
    return role


def copy_window_evidence(windows):
    try:
        return copy.deepcopy(windows)
    except (TypeError, ValueError):
        return None


def model_quota_binding(quota_evidence, model):
    """Resolve fresh evidence to an exact shared group/window binding."""
    group = (quota_evidence.get("models") or {}).get(model)
    if not group:
        reason = (quota_evidence.get("unmapped_models") or {}).get(
            model, "model has no resolvable shared quota group")
        return None, None, reason
    windows = copy_window_evidence((quota_evidence.get("groups") or {}).get(group))
    if windows is None:
        return group, None, f"shared quota group {group} is missing from fresh evidence"
    problems = CAP.window_evidence_problems(windows)
    if problems:
        return group, None, "malformed fresh quota evidence: " + "; ".join(problems)
    return group, windows, None


POST_LAUNCH_PLANNER_STATUSES = {
    "success", "failed", "blocked", "invalid-artifact", "terminal-failure",
    "missing-completion-evidence", "capacity-exhausted", "pin-mismatch",
    "integrity-violation", "insufficient-coverage",
}


def planner_attempt_carried_worker(row):
    """Whether a planner-attempt row is evidence a worker existed or may have existed.

    Admission and launcher dispositions are recorded in the same attempts table
    before any worker exists. They must not become planner-family evidence:
    doing so can both fabricate an exclusion when no planner ever ran and hide
    the family of an earlier planner that really did run. `pin-unverified` is
    ambiguous across the launch boundary: the launcher's pre-effect contract
    proves the pre-launch case, while every other pin-unverified row is treated
    conservatively as possible worker evidence rather than weakening family
    independence on missing or corrupted receipt data.
    """
    if row["status"] in POST_LAUNCH_PLANNER_STATUSES:
        return True
    if row["status"] != "pin-unverified":
        return False
    try:
        evidence = json.loads(row["evidence"] or "{}")
    except (TypeError, json.JSONDecodeError):
        evidence = {}
    if not isinstance(evidence, dict):
        evidence = {}
    proof = evidence.get("capacity_zero_usage_proof")
    if isinstance(proof, dict) and proof.get("kind") == "pin-verification-pre-effect":
        return False
    return True


def planner_family_for_task(db, task_id, inventory):
    """Resolve the planner family from durable evidence before live inventory.

    Independence constraints must survive catalog churn: a planner model that
    leaves the live catalog must not silently drop the exclusion. Returns
    (family, attempt_found) so callers can fail closed when independence is
    required but the family cannot be determined for an existing plan attempt.
    """
    # The planner whose artifact actually feeds the pipeline is the latest
    # successful plan attempt; otherwise use the latest planner attempt with
    # post-launch or conservatively ambiguous worker evidence. Pre-launch
    # admission/launcher dispositions are operational evidence only and never
    # rebind independence.
    # started_ts ties break deterministically by rowid.
    row = db.execute("""SELECT id, agent, model, status, evidence FROM attempts
        WHERE task_id=? AND role='plan' AND status='success'
        ORDER BY started_ts DESC, rowid DESC LIMIT 1""", (task_id,)).fetchone()
    if row is None:
        rows = db.execute("""SELECT id, agent, model, status, evidence FROM attempts
            WHERE task_id=? AND role='plan' ORDER BY started_ts DESC, rowid DESC""",
            (task_id,)).fetchall()
        row = next((candidate for candidate in rows if planner_attempt_carried_worker(candidate)), None)
    if row is None:
        return None, False
    admission = db.execute(
        "SELECT family FROM capacity_admissions WHERE attempt_id=? AND status='final' "
        "ORDER BY version DESC LIMIT 1", (row["id"],)).fetchone()
    if admission is not None and admission["family"]:
        return admission["family"], True
    try:
        evidence = json.loads(row["evidence"] or "{}")
    except (TypeError, json.JSONDecodeError):
        evidence = {}
    if not isinstance(evidence, dict):
        evidence = {}
    pin = evidence.get("model_pin")
    if not isinstance(pin, dict):
        pin = {}
    if pin.get("family"):
        return pin["family"], True
    entry = next((m for m in inventory
                  if m.get("sub") == row["agent"] and m.get("model") == row["model"]), None)
    return (entry or {}).get("family"), True


def independent_review_required(task):
    level = task.get("level") or "medium"
    return any(ph["role"] == "review" and ph.get("independent_family")
               for ph in planmod.phases_for(level))


def capacity_candidates(db, task, role, assignment, inventory, pol):
    """Ordered same-integration candidates, preserving planner/independence constraints."""
    if not metered_capacity_assignment(assignment["agent"], assignment.get("model"), inventory):
        return []
    caprole = capacity_role(role)
    _, _, level, _, task_caps = planmod.classify(task["request"])
    caps = planmod.role_capabilities(caprole, set(task_caps))
    excluded = set()
    if role in ("review", "diagnose") and independent_review_required(task):
        planner_family, plan_attempt_found = planner_family_for_task(db, task["id"], inventory)
        if planner_family:
            excluded.add(planner_family)
        elif plan_attempt_found:
            # Independence is required but the planner family cannot be proven
            # from durable evidence or live inventory. Fail closed rather than
            # weakening family independence through catalog churn.
            return []
    prefer = pol["family_priors"].get("planning" if caprole == "plan" else "review")
    frontier_required = assignment.get("allocation") == "frontier"
    candidates = []
    for entry in inventory:
        if entry.get("sub") != assignment["agent"]:
            continue  # fresh quota evidence is per-integration: same-integration candidates only
        if not metered_capacity_entry(entry):
            continue
        if frontier_required and entry.get("tier") != "frontier":
            continue
        if not entry.get("family") or entry.get("family") in excluded:
            continue
        if not caps <= set(entry.get("capabilities", [])):
            continue
        if not planmod.context_fits(entry.get("max_context_tokens"), caprole):
            continue
        candidates.append(entry)

    def rank(entry):
        initial = 0 if (entry.get("sub"), entry.get("model")) == (assignment["agent"], assignment["model"]) else 1
        prior = 0 if prefer and entry.get("family") == prefer else 1
        return (initial, prior, planmod.conservation_key(entry),
                -(entry.get("frontier_fraction") or 0), entry["model"])

    candidates.sort(key=rank)
    return candidates


def capacity_cost(prompt, evidence, role, pol, integration, quota_group, windows):
    return CAP.estimate_cost(
        prompt, evidence, capacity_role(role), pol["capacity"],
        integration=integration, quota_group=quota_group,
        windows=list((windows or {}).keys()))


def capacity_kind(role):
    if role == "plan":
        return "planning"
    if role == "diagnose":
        return "escalation"
    return "review" if role in ("review", "correct") else role


def fresh_band_status(headroom, task, role, pol, frontier_required):
    """Return (fraction, band, hard blocker) for fresh effective headroom.

    The opt-in band is not a hard refusal here: issue #8 makes it an explicit
    per-phase approval decision rather than an unattended launch.
    """
    if not frontier_required:
        return None, None, None
    fractions = []
    for state in (headroom.get("windows") or {}).values():
        value = state.get("effective_remaining")
        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
            fractions.append(value)
    if not fractions:
        return None, None, "no usable fresh capacity fraction"
    fraction = min(fractions)
    band = P.band_of(fraction, pol["band_boundaries"])
    if band == "opt-in":
        return fraction, band, None
    ok, why = P.frontier_eligible(
        fraction, task.get("level") or "medium", capacity_kind(role),
        pol["band_boundaries"], opt_in=False)
    if not ok:
        return fraction, band, (
            f"fresh shared-capacity band refuses admission ({why}, remaining {fraction:.3f})")
    return fraction, band, None


def capacity_cost_fingerprint(prompt):
    """Stable cost-relevant instruction fingerprint.

    Attempt ids are same-length ephemeral routing identifiers embedded in the
    exact prompt and artifact path. They do not change token cost or task
    semantics, so approval keys on a canonicalized prompt while the final
    admission still binds the exact prompt hash.
    """
    canonical = re.sub(r"att-[0-9a-f]{8}", "att-00000000", prompt)
    return hashlib.sha256(canonical.encode()).hexdigest()


def capacity_approval_match(db, task_id, role, cost_fingerprint, candidate, quota_group):
    """Return the matching unconsumed approval event item, or None.

    An approval is valid only while it is the latest requirement/approval pair,
    no newer capacity-approval-required event supersedes it, and no admission
    has consumed it. One approval therefore authorizes exactly one finalized
    admission: consumption is written atomically inside the finalize
    transaction, so even a crash or a concurrent coordinator cannot reuse it.
    """
    state = TS.capacity_approval_state(db, task_id)
    if state is None or state["approved"] is None:
        return None
    approved = state["approved"]
    data = approved["data"]
    if not (data.get("role") == role
            and data.get("capacity_cost_fingerprint") == cost_fingerprint
            and data.get("agent") == candidate.get("sub")
            and data.get("model") == candidate.get("model")
            and data.get("quota_group") == quota_group):
        return None
    # An approval authorizes one expenditure of the exact approved cost. Any
    # finalized admission for this phase recorded after the approval — in any
    # band, opt-in or not — means that expenditure already happened. Because
    # only final admissions create reservations, reservation existence is the
    # durable proof; this holds even when the band was green and no opt-in
    # consumption event was written.
    row_ts = db.execute("SELECT ts FROM events WHERE id=?", (approved["id"],)).fetchone()
    approval_ts = row_ts["ts"] if row_ts is not None else None
    if approval_ts is not None:
        spent = db.execute(
            """SELECT COUNT(*) c FROM capacity_reservations r
               JOIN capacity_admissions a ON a.id=r.admission_id
               WHERE a.task_id=? AND a.role=? AND r.created_ts>=?""",
            (task_id, role, approval_ts)).fetchone()["c"]
        if spent:
            return None
    rows = db.execute(
        "SELECT data FROM events WHERE task_id=? AND kind='capacity-approval-consumed' "
        "AND id>=?", (task_id, approved["id"])).fetchall()
    for row in rows:
        try:
            cdata = json.loads(row["data"] or "{}")
        except (TypeError, json.JSONDecodeError):
            cdata = None
        if not isinstance(cdata, dict):
            # A consumption row that cannot be read proves nothing either way.
            # Fail closed exactly like malformed reservation evidence: the
            # approval stays unusable until an operator resolves the evidence.
            return None
        if cdata.get("approval_event") == approved["id"]:
            return None
    return approved


def capacity_approval_valid(db, task_id, role, cost_fingerprint, candidate, quota_group):
    return capacity_approval_match(
        db, task_id, role, cost_fingerprint, candidate, quota_group) is not None


def unknown_conversion_blocker(cost, task):
    fractions = cost.get("estimated_quota_fractions") or {}
    if (cost.get("cost_class") == "large" and (task.get("level") or "medium") != "critical"
            and any(fraction is None for fraction in fractions.values())):
        return "large noncritical work has unknown conversion and no bounded estimate"
    return None


def alternative_evidence(candidate, quota_group, reason):
    return {
        "agent": candidate.get("sub"),
        "model": candidate.get("model"),
        "family": candidate.get("family"),
        "integration": candidate.get("sub"),
        "quota_group": quota_group,
        "rejected_reason": reason or "not selected",
    }


def admission_record(task, attempt_id, role, candidate, quota_group, windows,
                     quota_evidence, cost, fingerprint, status, version, lineage_id,
                     alternatives=None, blockers=None):
    return {
        "id": "adm-" + uuid.uuid4().hex[:16],
        "lineage_id": lineage_id,
        "version": version,
        "task_id": task["id"],
        "attempt_id": attempt_id,
        "role": role,
        "agent": candidate["sub"],
        "model": candidate["model"],
        "family": candidate["family"],
        "integration": candidate["sub"],
        "quota_group": quota_group,
        "windows": windows,
        "probe_ts": quota_evidence["probe_ts"],
        "cost_estimate": cost,
        "alternatives": alternatives or [],
        "blockers": blockers or [],
        "instruction_fingerprint": fingerprint,
        "status": status,
    }


def provisional_admission(task, attempt_id, role, entry, prompt, evidence,
                          fingerprint, lineage_id, pol, now):
    """Best-effort inventory-time provisional record; launch evidence supersedes it."""
    quota_group = entry.get("quota_group")
    windows = copy_window_evidence(entry.get("quota_windows"))
    if not quota_group or not windows or CAP.window_evidence_problems(windows):
        return None
    quota_evidence = {"probe_ts": entry.get("quota_probe_ts") or now}
    cost = capacity_cost(prompt, evidence, role, pol, entry["sub"], quota_group, windows)
    return admission_record(
        task, attempt_id, role, entry, quota_group, windows, quota_evidence,
        cost, fingerprint, "provisional", 1, lineage_id)


# --- dispatch ------------------------------------------------------------------

def phase_sequence(level):
    return [p["role"] for p in planmod.phases_for(level)]


def write_instructions(path, brief, artifact_target, role, read_only,
                       task_id=None, attempt_id=None, phase=None):
    """The worker prompt: brief + output contract. Returns the prompt text."""
    lines = [
        "You are a phase worker in a supervised multi-agent workflow.",
        f"Your role: {role}.",
    ]
    if read_only:
        lines.append("READ-ONLY PHASE: do not create, modify or delete any file "
                     "except the result artifact. Any other modification is an integrity violation.")
        lines += [
            "Readable input boundary: the checkout plus coordinator-protected input references "
            "explicitly identified in the brief.",
            "Do not probe sibling repositories or other outside paths unless they are explicitly "
            "supplied as coordinator inputs.",
            "If outside evidence is needed but unavailable inside that boundary, record the "
            "limitation or exclusion in the result artifact and continue with the supplied evidence. "
            "A permission denial is never a reason to finish without writing the result artifact; "
            "if the phase cannot be completed, write it as failed or blocked instead.",
        ]
    coverage_clause = (
        ', "coverage": {"files": [...], "excluded": [{"path": ..., "reason": ...}], '
        '"limitations": ...}' if role == "review" else "")
    lines += [
        "",
        "When finished you MUST write a JSON result artifact to this exact path:",
        artifact_target,
        "Copy these identifying fields exactly into the artifact:",
        f'  "schema_version": 1, "task_id": "{task_id}", "attempt_id": "{attempt_id}",',
        f'  "phase": "{phase}", "role": "{role}",',
        "Schema: {\"schema_version\": 1, \"task_id\": ..., \"attempt_id\": ..., "
        "\"phase\": ..., \"role\": ..., \"status\": \"success|failed|blocked\", "
        "\"summary\": ..., \"decisions\": [...], \"checks\": [{\"name\": ..., "
        "\"result\": \"pass|fail|error\", \"test\": ..., \"error_class\": ...}], "
        "\"failures\": [...], \"findings\": [...]" + coverage_clause + "}",
        "",
        "The status field reflects the phase outcome, not whether you finished writing:",
        "a result whose own checks fail or which carries blocking findings is NEVER",
        "success — a review that requests changes is a failed outcome. A success claim",
        "contradicted by your own evidence is rejected as invalid completion evidence",
        "and the work does not count.",
    ]
    if role == "review":
        lines += [
            "",
            "As a reviewer you MUST report your exact coverage in the coverage object:",
            "  files: every file you actually reviewed (paths relative to the checkout)",
            "  excluded: any file you did not or could not review, with the reason",
            "  limitations: everything this review does not cover",
            "The coverage contract, exactly: zero findings with an empty file selection",
            "is not clean coverage; every production file of the review scope must appear",
            "in files (excluding one voids coverage whatever the reason); every other",
            "in-scope file must be accounted — reviewed in files, or excluded with a",
            "non-empty reason. The coordinator rejects insufficient coverage and the",
            "review does not count as approval.",
            "Phase-scoped constraints quoted inside the brief (for example,",
            "research-phase operational constraints) are historical context for those",
            "phases, not a prohibition on read-only inspection during this review.",
            "If no file-reading tool is available, read-only shell inspection is permitted;",
            "creating, modifying or deleting files remains forbidden.",
        ]
    lines += [
        "",
        "=== BRIEF ===",
        brief,
    ]
    prompt = "\n".join(lines)
    with open(path, "w") as f:
        f.write(prompt)
    return prompt


def dispatch(db, task, checkout, inventory, pol, launcher, root=None, now=None,
             allow_supervised_read_only=False, capacity_probe=None, quota_probe_cache=None):
    """Dispatch the current phase of a task. Returns (ok, detail).

    Revalidates eligibility and the exact model pin at dispatch time.  The
    attempt row, artifact path, checkpoint fingerprint and enforcement evidence
    are persisted before the launcher is invoked.  A missing or ambiguous Orca
    receipt blocks reconciliation; it never authorizes a second fresh launch.
    """
    now = time.time() if now is None else now
    root = root or TS.orch_root()
    checkout = contexts.canonical_checkout(checkout)
    task_id = task["id"]
    role = task["phase"]
    pending = pending_attempt(db, task_id)
    if pending is not None:
        return False, (f"cannot dispatch while attempt {pending['id']} is still pending "
                       "or launch-ambiguous")
    if edits_gated(task, pol, db):
        TS.transition(db, task_id, task["version"], "coordinator", "approval-required",
                      {"plan_revision": task["plan_revision"]},
                      state="waiting_user", return_phase=role,
                      next_action="approve the plan with `subr approve`")
        return False, "critical plan approval required before edits"

    # Preview-time inventory may contain subscriptions for which subr has no
    # verified launch/receipt integration.  Execution reselects only from
    # launchable integrations; unsupported capacity is never silently used.
    execution_inventory = integrations.execution_inventory(inventory)
    # review conservation (ws6): classify the smallest scope satisfying the
    # assurance floor before selection, so a permitted lower-cost reduction
    # shapes the preview. Binding or classification failure fails closed:
    # conservation stays None and the review dispatches full.
    conservation = None
    conservation_error = None
    if role == "review":
        try:
            conservation = review_conservation_decision(db, task, checkout, pol)
        except Exception as exc:
            # failing closed toward full review is correct, but silence is not:
            # the degradation must be visible in the attempt evidence so
            # operators can distinguish "no prior coverage" from a broken
            # conservation path quietly costing frontier quota on every review
            conservation = None
            conservation_error = f"{type(exc).__name__}: {exc}"
    review_override = None
    if conservation and conservation["decision"].get("target_override"):
        review_override = conservation["decision"]["target_override"]
    historical_planner_family = None
    historical_planner_required = False
    if role in ("review", "diagnose") and independent_review_required(task):
        historical_planner_family, historical_planner_required = planner_family_for_task(
            db, task["id"], execution_inventory)
    preview = planmod.build_preview(
        task["request"], execution_inventory, pol,
        review_target_override=review_override,
        planner_family_override=historical_planner_family,
        planner_family_required=historical_planner_required,
        use_preview_planner=False)

    def phase_assignment(preview_obj):
        if role == "correct":
            # corrections use the implementation assignment (same or higher effort)
            return next((ph for ph in preview_obj["phases"] if ph["role"] == "implement"), None)
        if role == "diagnose":
            found = next((ph for ph in preview_obj["phases"] if ph["role"] == "review"), None)
            if found and not found.get("blocker") and found.get("model"):
                return dict(found, allocation="frontier")
            return found
        return next((ph for ph in preview_obj["phases"] if ph["role"] == role), None)

    assignment = phase_assignment(preview)
    if (assignment is None or assignment.get("blocker") or not assignment.get("model")):
        # The preview's band eligibility is inventory-time and opt-in blind.
        # Metered capacity admission is the authoritative gate for shared-quota
        # launches: it re-evaluates band policy on fresh probe evidence and
        # gates the opt-in band on exact per-phase approval. Rebuild with the
        # opt-in band visible so that work can reach that gate; accept the
        # looser assignment only when it is metered and therefore governed.
        relaxed = planmod.build_preview(
            task["request"], execution_inventory, pol, opt_in=True,
            review_target_override=review_override,
            planner_family_override=historical_planner_family,
            planner_family_required=historical_planner_required,
            use_preview_planner=False)
        relaxed_assignment = phase_assignment(relaxed)
        if (relaxed_assignment is not None and not relaxed_assignment.get("blocker")
                and relaxed_assignment.get("model")
                and metered_capacity_assignment(relaxed_assignment.get("agent"),
                                                relaxed_assignment.get("model"),
                                                execution_inventory)):
            assignment = relaxed_assignment
    if assignment is None or assignment.get("blocker") or not assignment.get("model"):
        blocker = (assignment or {}).get("blocker") or "phase not assignable"
        TS.transition(db, task_id, task["version"], "coordinator", "deferred",
                      {"role": role, "reason": blocker},
                      state="deferred", return_phase=role, next_action="resume when capacity returns")
        return False, f"deferred: {blocker}"

    agent = assignment["agent"]
    model = assignment["model"]
    if not integrations.launch_supported(agent):
        TS.transition(db, task_id, task["version"], "coordinator", "unsupported-integration",
                      {"role": role, "agent": agent},
                      state="blocked", owner=None, return_phase=role,
                      next_action="use a supported integration or abandon the task")
        return False, f"unsupported launch integration: {agent}"

    pin, pin_problem = inventory_pin(agent, model, execution_inventory)
    if pin_problem:
        TS.transition(db, task_id, task["version"], "coordinator", "pin-unverified",
                      {"role": role, "agent": agent, "model": model, "reason": pin_problem},
                      state="deferred", owner=None, return_phase=role,
                      next_action="resume when the live catalog verifies the exact pin")
        return False, f"model pin not verified: {pin_problem}"

    read_only = role in integrations.READ_ONLY_ROLES
    enforcement_mode = integrations.readonly_mode(agent)
    supervised = False
    if read_only:
        if enforcement_mode == integrations.UNSUPPORTED:
            TS.transition(db, task_id, task["version"], "coordinator", "readonly-unsupported",
                          {"role": role, "agent": agent},
                          state="blocked", owner=None, return_phase=role,
                          next_action="use an integration with a verified read-only path")
            return False, f"no verified read-only path for {agent}"
        if enforcement_mode != integrations.ENFORCED and not allow_supervised_read_only:
            TS.transition(db, task_id, task["version"], "coordinator", "supervision-required",
                          {"role": role, "agent": agent, "mode": enforcement_mode},
                          state="waiting_user", owner=None, return_phase=role,
                          next_action="watch the worker and resume with --supervised-read-only")
            return False, (f"read-only {role} has no enforceable sandbox for {agent}; "
                           "explicit supervision is required before launch")
        supervised = enforcement_mode != integrations.ENFORCED

    cp = contexts.checkpoint(checkout)
    if (role == "review" and conservation is not None
            and conservation.get("checkpoint")
            and cp["fingerprint"] != conservation["checkpoint"]["fingerprint"]):
        # single-snapshot binding: the revision binding, scoped diff and
        # dispatch fingerprint must describe one tree state. A mutation
        # mid-dispatch means none of them can be trusted to match the others
        TS.transition(db, task_id, task["version"], "coordinator", "dispatch-tree-mutation",
                      {"role": role}, state="deferred", owner=None, return_phase=role,
                      next_action="checkout mutated during dispatch; resume for a consistent snapshot")
        return False, "checkout mutated during review dispatch; deferred for a consistent snapshot"
    attempt_id = new_attempt_id()
    task_evidence_dir = os.path.join(root, "repositories", task["repo_id"], "tasks", task_id)
    target = os.path.join(task_evidence_dir, f"{attempt_id}.{RESULT_NAME}")
    inst_path = os.path.join(task_evidence_dir, f"{attempt_id}.instructions.md")
    pin_path = os.path.join(task_evidence_dir, f"{attempt_id}.pin.json")
    if read_only and any(path_within(p, checkout) for p in
                         (task_evidence_dir, target, inst_path, pin_path)):
        TS.transition(db, task_id, task["version"], "coordinator", "readonly-evidence-inside-checkout",
                      {"role": role, "evidence_dir": task_evidence_dir},
                      state="deferred", owner=None, return_phase=role,
                      next_action="move SUBR_HOME/orchestrator evidence outside the checkout and resume")
        return False, ("read-only completion evidence must live outside the checkout; "
                       "refusing to let evidence writes invalidate the fingerprint")
    os.makedirs(task_evidence_dir, exist_ok=True)
    evidence = collect_evidence(
        db, root, task, role, checkout=checkout,
        diff_text=conservation["diff_text"] if conservation is not None else None)
    if conservation is not None and evidence.get("diff"):
        # reduced-scope reviews receive exactly the delta sections under review
        # plus the scope statement; the full-revision binding stays in the
        # attempt evidence regardless of what the brief carries
        evidence = dict(evidence)
        evidence["diff"] = reviewcons.scope_review_diff(
            conservation["decision"], conservation["diff_text"])
    # bounded historical recall: best-effort because memory is advisory and
    # never authorizes anything — a recall failure degrades the brief (no
    # history section) and records the degradation, never blocks dispatch
    recall_meta = None
    if pol.get("recall_enabled") is not True:
        # the operator rollback knob: recall is fully off — no retrieval, no
        # history section, and the dispatch evidence says so honestly rather
        # than looking like an empty memory. strict `is True`: a malformed
        # config value disables rather than half-applying, and validation
        # surfaces the shape problem at plan time. memory is advisory, so
        # execution is unaffected — exactly the design's rollback promise
        recall_meta = {"source": "disabled",
                       "detail": "recall disabled by operator configuration "
                                 "(orchestration.recall_enabled) — the brief carries "
                                 "no history; retention and consolidation are unaffected",
                       "recall_selected_ids": [], "recall_omitted_ids": [],
                       "token_estimate": 0}
    try:
        if recall_meta is None:
            # the stale-provider exclusion needs the current provider catalog.
            # that catalog is the live routing inventory already in hand —
            # probed, refreshed, the same truth this dispatch routes on. the
            # static config file is NOT it: devin models exist only after
            # runtime discovery and cost facts exist only on verified-live
            # workers, so a static read verifies nothing (the exact theater
            # this mechanism exists to avoid). construction is pure in-memory
            # projection, but the guard stays: recall degradation must never
            # block dispatch, whatever breaks
            try:
                catalog = memmod.catalog_from_inventory(inventory)
            except Exception:
                catalog = None
            recall = memmod.recall_lessons(
                db, task["repo_id"], task["request"], phase=role, task_id=task_id,
                budget_tokens=pol["history_budget_tokens"],
                hindsight=hsmod.adapter_from_policy(pol), catalog=catalog)
            history_text = memmod.recall_brief_text(recall)
            if history_text:
                evidence = dict(evidence)
                evidence["history"] = history_text
            recall_meta = {
                "source": recall["source"],
                "terms": recall["terms"],
                "token_estimate": recall["token_estimate"],
                "budget": recall["budget"],
                "recall_selected_ids": [s["id"] for s in recall["selected"]],
                "recall_omitted_ids": [o["id"] for o in recall["omitted"]],
            }
            if recall.get("excluded"):
                # bounded evidence: exclusions persist inside attempt evidence per
                # dispatch forever, and a large memory could make every foreign
                # lesson an entry. the count preserves completeness; the cap
                # preserves the evidence store
                recall_meta["excluded"] = recall["excluded"][:20]
                recall_meta["excluded_count"] = len(recall["excluded"])
            if recall.get("conflicts"):
                # cross-scope conflicts are dispatch evidence exactly like
                # exclusions: the brief notes them inline, and the record shows
                # which scope controlled without text-scraping the brief
                recall_meta["conflicts"] = recall["conflicts"]
            if recall.get("detail"):
                recall_meta["detail"] = recall["detail"]
            if recall.get("degraded"):
                # the outage is evidence: degraded recall is reported, never
                # silently absorbed — dispatch continues either way because memory
                # is advisory and the local chain is always available
                recall_meta["degraded"] = recall["degraded"]
    except Exception as exc:
        # deliberately broad, same contract as consolidation: the degradation
        # IS the report — a broken memory layer must never break execution
        recall_meta = {"source": "error", "detail": f"recall degraded: {exc}",
                       "recall_selected_ids": [], "recall_omitted_ids": [],
                       "token_estimate": 0}
    cost_evidence = evidence
    brief_task = {"request": task["request"], "level": task.get("level"),
                  "plan_revision": task.get("plan_revision", 0)}
    brief = contexts.assemble_brief(
        brief_task, role, evidence, budget_tokens=pol["brief_budget_tokens"],
        model_context=None)
    protected_inputs = []
    if brief["overflow"] and role == "review" and evidence.get("diff"):
        # Budget policy permits replacing bulky evidence with an accessible
        # reference. The reference is coordinator-written outside the checkout
        # and then write-protected in the worker boundary, so the reviewer is
        # still bound to the exact diff rather than a worker-reconstructed one.
        diff_path = os.path.join(task_evidence_dir, f"{attempt_id}.diff.patch")
        diff_text = evidence["diff"]
        digest = hashlib.sha256(diff_text.encode()).hexdigest()
        with open(diff_path, "x") as f:
            f.write(diff_text)
        evidence = dict(evidence)
        evidence["diff"] = (
            "The complete coordinator-generated diff under review is too large to embed "
            "within the brief budget. Read this exact file before reviewing; do not use "
            "a worker-reconstructed diff as a substitute. If no file-reading tool is "
            "available, read-only shell inspection of this exact file and checkout files "
            "is permitted:\n"
            f"{diff_path}\nsha256: {digest}"
        )
        protected_inputs.append(diff_path)
        brief = contexts.assemble_brief(
            brief_task, role, evidence, budget_tokens=pol["brief_budget_tokens"],
            model_context=None)
    if brief["overflow"]:
        detail = ("mandatory brief context exceeds the configured model capacity; "
                  "reselect a larger-context worker or reduce required context")
        TS.transition(db, task_id, task["version"], "coordinator", "brief-overflow",
                      {"role": role, "tokens": brief["tokens"], "budget": brief["budget"]},
                      state="deferred", owner=None, return_phase=role,
                      next_action=("mandatory brief context does not fit; increase the brief/model "
                                   "capacity or reduce required context, then resume"))
        return False, detail
    # the recorded recall truth is what the brief actually carries. inclusion
    # is computed from evidence presence and the assembly's omissions — never
    # text scraping: a diff or task request can carry the literal section
    # header string, and error-path recall produces no evidence at all.
    # computed against the final brief: the overflow path may re-assemble with
    # the diff replaced by a reference
    if recall_meta is not None:
        had_history = bool(evidence.get("history"))
        included = had_history and "history" not in brief["omissions"]
        recall_meta["brief_section_included"] = included
        if included:
            recall_meta["selected_ids"] = recall_meta["recall_selected_ids"]
        else:
            recall_meta["selected_ids"] = []
            if had_history:
                # the brief budget dropped a non-empty history section: every
                # lesson recall selected is a recorded omission of exactly the
                # same kind as a recall-level budget omission — never a claim
                # of recall the worker did not receive, and the delivered
                # estimate is zero because nothing was delivered
                recall_meta["brief_omitted"] = True
                recall_meta["recall_omitted_ids"] = (recall_meta["recall_omitted_ids"]
                                                     + recall_meta["recall_selected_ids"])
                recall_meta["token_estimate"] = 0
                # conflict annotations live inside the dropped section too:
                # evidence that claims them would describe a brief the worker
                # never saw — exactly the phantom contract recall-level
                # reconciliation enforces within the section
                recall_meta.pop("conflicts", None)
    if "history" in brief["omissions"] and "history" in cost_evidence:
        # capacity honesty: a dropped section never reaches the worker, so the
        # admission charge must not include it. the recall evidence above is
        # already truthful about delivery; this is the matching arithmetic —
        # conservative overestimation is still dishonest accounting when the
        # section simply does not exist for the worker
        cost_evidence = {key: value for key, value in cost_evidence.items()
                         if key != "history"}
    prompt = write_instructions(inst_path, brief["text"], target, role, read_only,
                                task_id=task_id, attempt_id=attempt_id, phase=role)

    initial_recovery = {"kind": "inspect-only"}
    if agent in ("devin", "antigravity"):
        initial_recovery = {"kind": "terminal-title", "title": f"subr-{attempt_id}"}
    base_evidence = {
        "schema": 1,
        "attempt": attempt_id,
        "artifact": target,
        "instructions": inst_path,
        "pin_evidence": pin_path,
        "evidence_dir": task_evidence_dir,
        "dispatch_ts": now,
        "fingerprint": cp["fingerprint"],
        "head": cp["head"],
        "role": role,
        "phase": role,
        "read_only": read_only,
        "model_pin": pin,
        "enforcement": integrations.readonly_enforcement_evidence(agent),
        "supervised": supervised,
        "recovery": initial_recovery,
        "completion_channel": {"kind": "result-artifact", "path": target},
        "protected_inputs": protected_inputs,
    }
    if recall_meta is not None:
        base_evidence["recall"] = recall_meta
    if conservation_error:
        base_evidence["review_conservation_error"] = conservation_error
    if conservation is not None:
        base_evidence["review_revision"] = conservation["revision"]
        base_evidence["review_scope"] = {
            "scope": conservation["decision"]["scope"],
            "rationale": conservation["decision"]["rationale"],
            "base_head": conservation.get("base_head"),
            "base_coverage_id": conservation["decision"]["base_coverage_id"],
            "review_files": conservation["decision"]["review_files"],
            "chain_carried_files": conservation["decision"]["chain_carried_files"],
            "target_override": conservation["decision"]["target_override"],
            "matrix_target": conservation["matrix_target"],
            # the audit surface: conservation exists to make review spend
            # accountable, and the decision's operative details must be
            # inspectable — what changed, what obligations carried forward,
            # and which records the chain relied on
            "delta_kinds": conservation["decision"].get("delta_kinds") or {},
            "open_findings": conservation["decision"].get("open_findings") or [],
            "contributing_coverage_ids": conservation["decision"].get("contributing_coverage_ids") or [],
        }

    # Record the attempt BEFORE launching: a lost receipt never means lost state.
    TS.record_attempt(db, task_id, attempt_id, role, role, agent, model, evidence=base_evidence)

    final_admission = None
    if metered_capacity_assignment(agent, model, execution_inventory):
        def close_dispatched(attempt, status):
            row = db.execute("SELECT status FROM attempts WHERE id=?", (attempt,)).fetchone()
            if row is not None and row["status"] == "dispatched":
                TS.finish_attempt(db, attempt, status)

        def defer_capacity(attempt, reason, data, status="capacity-deferred"):
            try:
                with TS.write_transaction(db):
                    close_dispatched(attempt, status)
                    TS.transition(db, task_id, task["version"], "coordinator", "capacity-deferred",
                                  data, state="deferred", owner=None, return_phase=role,
                                  next_action="resume when shared quota capacity returns: " + reason)
                    # a failover chain whose replacement could not be admitted is
                    # deferred, not lost: a later retry rebinds it to the attempt
                    # that actually launches
                    db.execute("""UPDATE failover_lineage SET status='deferred', updated_ts=?
                        WHERE task_id=? AND phase=? AND status='pending'""",
                               (time.time(), task_id, role))
            except TS.TransitionError:
                # The task moved concurrently, rolling back the attempt close —
                # but a never-launched attempt must never remain 'dispatched'
                # without a receipt, or pending_attempt would wedge it in
                # recover_ambiguous_launch. Close it zero-usage outside the
                # conflicted transaction, mirroring the dispatch-superseded path.
                close_dispatched(attempt, status)
                raise
            return False, "capacity admission deferred: " + reason

        lineage_id = "adl-" + uuid.uuid4().hex[:16]
        fingerprint = hashlib.sha256(prompt.encode()).hexdigest()
        inventory_entry = next((m for m in execution_inventory
                                if m.get("sub") == agent and m.get("model") == model), None)
        provisional_id = None
        provisional = provisional_admission(
            task, attempt_id, role, inventory_entry or {"sub": agent, "model": model, "family": "unknown"},
            prompt, cost_evidence, fingerprint, lineage_id, pol, now)
        if provisional is not None:
            try:
                CAP.record_admission(db, provisional)
                provisional_id = provisional["id"]
            except (CAP.CapacityValidationError, CAP.CapacityReservationError) as exc:
                return defer_capacity(attempt_id, "invalid provisional capacity evidence",
                                      {"role": role, "error": str(exc)})

        if capacity_probe is None:
            def capacity_probe(timeout=10, _integration=agent):
                return CAP.probe_integration_quota(_integration, timeout=timeout)
        quota_probe_cache = quota_probe_cache or CAP.QuotaProbeCache()
        admission_now = time.time()
        try:
            quota_evidence = CAP.fresh_quota_evidence(
                agent, quota_probe_cache, pol["capacity"], capacity_probe, now=admission_now)
        except CAP.QuotaProbeError as exc:
            return defer_capacity(attempt_id, "fresh quota probe unavailable",
                                  {"role": role, "error": str(exc)})

        # Bounded failover backstop: every capacity-exhausted closure for this
        # task+phase is durable evidence of one worker that consumed shared
        # quota and died. Dispatching again replaces it, so the closure count
        # must stay within the configured bound — regardless of which group
        # currently appears to have capacity, and no matter how much time has
        # passed. Recovery past the bound is an operator decision, never an
        # automatic retry.
        closures = db.execute("""SELECT COUNT(*) c FROM attempts
            WHERE task_id=? AND phase=? AND status='capacity-exhausted'""",
            (task_id, role)).fetchone()["c"]
        failover_bound = pol["capacity"].get("failover_count", 1)
        if closures > failover_bound:
            return defer_capacity(
                attempt_id,
                f"bounded failover count exhausted ({closures - 1}/{failover_bound} replacements); "
                "automatic replacement stopped",
                {"role": role, "failover_closures_used": closures,
                 "failover_count_bound": failover_bound})

        candidates = capacity_candidates(db, task, role, assignment, execution_inventory, pol)
        if not candidates:
            return defer_capacity(attempt_id, "no independent capable metered candidate",
                                  {"role": role, "agent": agent, "model": model})

        chosen = None
        chosen_binding = None
        chosen_fit = None
        alternatives = []
        approval_candidate = None
        frontier_required = assignment.get("allocation") == "frontier"
        for candidate in candidates:
            group, windows, problem = model_quota_binding(quota_evidence, candidate["model"])
            if problem:
                alternatives.append(alternative_evidence(candidate, group, problem))
                continue
            cost = capacity_cost(prompt, cost_evidence, role, pol, candidate["sub"], group, windows)
            try:
                fit = CAP.evaluate_capacity_fit(
                    db, candidate["sub"], group, windows, cost,
                    quota_evidence["probe_ts"], now=admission_now)
                blockers = list(fit["blockers"])
            except (CAP.CapacityValidationError, CAP.CapacityReservationError) as exc:
                alternatives.append(alternative_evidence(candidate, group, str(exc)))
                continue
            fraction, band, band_blocker = fresh_band_status(
                fit["headroom"], task, role, pol, frontier_required)
            if band_blocker:
                blockers.append(band_blocker)
            conversion = unknown_conversion_blocker(cost, task)
            if conversion:
                blockers.append(conversion)
            if blockers:
                alternatives.append(alternative_evidence(candidate, group, "; ".join(blockers)))
                continue
            if band == "opt-in" and not capacity_approval_valid(
                    db, task_id, role, capacity_cost_fingerprint(prompt), candidate, group):
                alternatives.append(alternative_evidence(
                    candidate, group, "explicit capacity approval required for opt-in band"))
                if approval_candidate is None:
                    approval_candidate = {
                        "candidate": candidate, "group": group, "cost": cost,
                        "fraction": fraction, "band": band,
                    }
                continue
            chosen = candidate
            chosen_binding = (group, windows, cost)
            chosen_fit = fit
            break

        if chosen is None and approval_candidate is not None:
            candidate = approval_candidate["candidate"]
            cost = approval_candidate["cost"]
            TS.finish_attempt(db, attempt_id, "capacity-approval-pending")
            data = {
                "role": role,
                "instruction_fingerprint": fingerprint,
                "capacity_cost_fingerprint": capacity_cost_fingerprint(prompt),
                "cost_class": cost.get("cost_class"),
                "estimated_total_tokens": (cost.get("instruction_tokens", 0)
                                            + cost.get("context_tokens", 0)
                                            + cost.get("diff_tokens", 0)
                                            + cost.get("output_reserve_tokens", 0)),
                "band": approval_candidate["band"],
                "remaining_fraction": approval_candidate["fraction"],
                "agent": candidate.get("sub"),
                "model": candidate.get("model"),
                "quota_group": approval_candidate["group"],
                "provisional_admission": provisional_id,
                "alternatives": alternatives,
            }
            TS.transition(db, task_id, task["version"], "coordinator",
                          "capacity-approval-required", data,
                          state="waiting_user", owner=None, return_phase=role,
                          next_action="approve this exact capacity cost with `subr approve`")
            return False, ("capacity approval required for opt-in band; "
                           "run `subr approve` to approve this exact phase and prompt")

        if chosen is None:
            reason = "; ".join(alt["rejected_reason"] for alt in alternatives) or "no capacity candidate"
            return defer_capacity(attempt_id, reason,
                                  {"role": role, "alternatives": alternatives})

        if (chosen["sub"], chosen["model"]) != (agent, model):
            close_dispatched(attempt_id, "capacity-superseded")
            attempt_id = new_attempt_id()
            agent, model = chosen["sub"], chosen["model"]
            target = os.path.join(task_evidence_dir, f"{attempt_id}.{RESULT_NAME}")
            inst_path = os.path.join(task_evidence_dir, f"{attempt_id}.instructions.md")
            pin_path = os.path.join(task_evidence_dir, f"{attempt_id}.pin.json")
            prompt = write_instructions(inst_path, brief["text"], target, role, read_only,
                                        task_id=task_id, attempt_id=attempt_id, phase=role)
            pin, pin_problem = inventory_pin(agent, model, execution_inventory)
            if pin_problem:
                return defer_capacity(attempt_id, "reselected model pin is unverified",
                                      {"role": role, "reason": pin_problem}, status="capacity-deferred")
            base_evidence = dict(base_evidence)
            base_evidence.update({
                "attempt": attempt_id,
                "artifact": target,
                "instructions": inst_path,
                "pin_evidence": pin_path,
                "model_pin": pin,
                "recovery": {"kind": "terminal-title", "title": f"subr-{attempt_id}"},
                "completion_channel": {"kind": "result-artifact", "path": target},
            })
            TS.record_attempt(db, task_id, attempt_id, role, role, agent, model,
                              evidence=base_evidence)
            fingerprint = hashlib.sha256(prompt.encode()).hexdigest()
            group, windows, _ = chosen_binding
            cost = capacity_cost(prompt, cost_evidence, role, pol, agent, group, windows)
            chosen_binding = (group, windows, cost)

        group, windows, cost = chosen_binding
        version = 2 if provisional_id else 1
        final_record = admission_record(
            task, attempt_id, role, chosen, group, windows, quota_evidence, cost,
            fingerprint, "final", version, lineage_id, alternatives=alternatives)

        def capacity_eligibility(locked_headroom):
            """Authoritative band/conversion/approval gates inside the write lock.

            The advisory candidate loop classifies with the same functions, but
            only this in-transaction evaluation is serialized against concurrent
            coordinators. Approval consumption is written in the same atomic
            transaction as the admission it authorizes, so one approval can
            never authorize two admissions.
            """
            blockers = []
            fraction, band, band_blocker = fresh_band_status(
                locked_headroom, task, role, pol, frontier_required)
            if band_blocker:
                blockers.append(band_blocker)
            conversion = unknown_conversion_blocker(cost, task)
            if conversion:
                blockers.append(conversion)
            if not blockers and band == "opt-in":
                approval = capacity_approval_match(
                    db, task_id, role, capacity_cost_fingerprint(prompt), chosen, group)
                if approval is None:
                    blockers.append("explicit capacity approval required for opt-in band")
                else:
                    db.execute(
                        "INSERT INTO events (task_id, ts, kind, actor, data) VALUES (?,?,?,?,?)",
                        (task_id, time.time(), "capacity-approval-consumed", "coordinator",
                         json.dumps({"approval_event": approval["id"],
                                     "admission": final_record["id"],
                                     "attempt_id": attempt_id,
                                     "role": role})))
            return blockers

        try:
            CAP.finalize_admission(db, final_record, supersedes=provisional_id, now=admission_now,
                                   eligibility=capacity_eligibility)
        except CAP.CapacityAdmissionRejected as exc:
            return defer_capacity(attempt_id, "; ".join(exc.blockers),
                                  {"role": role, "blockers": exc.blockers})
        except (CAP.CapacityValidationError, CAP.CapacityReservationError) as exc:
            return defer_capacity(attempt_id, "final capacity evidence is invalid",
                                  {"role": role, "error": str(exc)})
        final_admission = final_record
        TS.update_attempt_evidence(db, attempt_id, {"capacity_admission": {
            "id": final_record["id"], "lineage_id": final_record["lineage_id"],
            "version": final_record["version"], "quota_group": final_record["quota_group"],
            "probe_ts": final_record["probe_ts"],
            "instruction_fingerprint": final_record["instruction_fingerprint"],
        }})

    state = active_state_for_role(role)
    try:
        with TS.write_transaction(db):
            TS.transition(db, task_id, task["version"], "coordinator", "dispatched",
                          {"attempt": attempt_id, "model": model, "agent": agent,
                           "fingerprint": cp["fingerprint"], "read_only": read_only,
                           "enforcement_mode": enforcement_mode},
                          state=state, owner=agent,
                          next_action=f"await result artifact for {attempt_id}")
            # a pending/deferred failover lineage row means this dispatch IS the
            # bounded replacement; binding is atomic with the dispatch transition
            finalize_pending_lineage(db, task_id, role, attempt_id)
    except TS.TransitionError:
        finish_terminal_attempt(db, attempt_id, "dispatch-superseded", zero_usage=True,
                                proof=zero_usage_proof("dispatch-superseded", "task transition conflict"),
                                probe_cache=quota_probe_cache)
        raise
    try:
        receipt = invoke_launcher(launcher, agent, model, prompt, checkout,
                                  attempt_id=attempt_id, read_only=read_only,
                                  supervised=supervised, artifact_path=target,
                                  evidence_dir=task_evidence_dir,
                                  instructions_path=inst_path,
                                  pin_evidence_path=pin_path,
                                  protected_paths=protected_inputs,
                                  capacity_admission=final_admission)
        validate_receipt_capacity_binding(receipt, final_admission)
    except launchmod.AmbiguousLaunch as exc:
        patch = {"launch_error": str(exc), "recovery": exc.recovery}
        if exc.receipt is not None:
            patch["partial_receipt"] = exc.receipt
        TS.update_attempt_evidence(db, attempt_id, patch)
        TS.set_attempt_status(db, attempt_id, "launch-ambiguous")
        fresh = latest_task(db, task_id)
        TS.transition(db, task_id, fresh["version"], "coordinator", "launch-receipt-lost",
                      {"attempt": attempt_id, "error": str(exc)},
                      state="blocked", owner=None, return_phase=role,
                      next_action="run `subr resume` to reconcile the original launch; "
                                  "do not start another worker")
        return False, f"launch receipt lost: {exc}"
    except launchmod.PinVerificationError as exc:
        finish_terminal_attempt(db, attempt_id, "pin-unverified", zero_usage=True,
                            proof=zero_usage_proof("pin-verification-pre-effect", exc),
                            probe_cache=quota_probe_cache)
        unbind_dispatched_lineage(db, task_id, role, attempt_id)
        fresh = latest_task(db, task_id)
        TS.transition(db, task_id, fresh["version"], "coordinator", "pin-unverified",
                      {"error": str(exc)}, state="deferred", owner=None,
                      return_phase=role,
                      next_action="resume when the live catalog verifies the exact pin")
        return False, f"model pin not verified: {exc}"
    except launchmod.PinMismatchError as exc:
        finish_terminal_attempt(db, attempt_id, "pin-mismatch", probe_cache=quota_probe_cache)
        fresh = latest_task(db, task_id)
        TS.transition(db, task_id, fresh["version"], "coordinator", "pin-mismatch",
                      {"error": str(exc)}, state="blocked", owner=None,
                      return_phase=role, next_action="human review required: wrong model evidence")
        return False, f"pinned model mismatch: {exc}"
    except launchmod.UnsupportedIntegration as exc:
        finish_terminal_attempt(db, attempt_id, "launch-unsupported", zero_usage=True,
                            proof=zero_usage_proof("unsupported-before-effect", exc),
                            probe_cache=quota_probe_cache)
        unbind_dispatched_lineage(db, task_id, role, attempt_id)
        fresh = latest_task(db, task_id)
        TS.transition(db, task_id, fresh["version"], "coordinator", "unsupported-integration",
                      {"error": str(exc)}, state="blocked", owner=None,
                      return_phase=role, next_action="use a supported integration or abandon")
        return False, f"unsupported integration: {exc}"
    except launchmod.LaunchError as exc:
        # LaunchError is the launcher contract for a verified pre-effect failure.
        # Since no worker can exist, the phase may be retried after the host or
        # checkout registration problem is fixed. Unexpected exceptions remain blocked.
        finish_terminal_attempt(db, attempt_id, "launch-failed", zero_usage=True,
                            proof=zero_usage_proof("launcher-pre-effect", exc),
                            probe_cache=quota_probe_cache)
        unbind_dispatched_lineage(db, task_id, role, attempt_id)
        fresh = latest_task(db, task_id)
        TS.transition(db, task_id, fresh["version"], "coordinator", "launch-failed",
                      {"error": str(exc)}, state="deferred", owner=None,
                      return_phase=role, next_action="resolve launcher error and resume")
        return False, f"launch failed: {exc}"
    except Exception as exc:
        # An unexpected exception is not a verified pre-effect failure: the
        # terminal may already exist and a worker may be running. Preserve the
        # ambiguity exactly like a lost receipt — no ended_ts, no terminal
        # reconciliation, active reservations stay counted — and reconcile the
        # original launch before anything else may happen on this task.
        TS.update_attempt_evidence(db, attempt_id,
                                   {"launch_error": str(exc), "unexpected_launch_exception": True})
        TS.set_attempt_status(db, attempt_id, "launch-ambiguous")
        if quota_probe_cache is not None:
            quota_probe_cache.invalidate(agent)
        fresh = latest_task(db, task_id)
        TS.transition(db, task_id, fresh["version"], "coordinator", "launch-receipt-lost",
                      {"attempt": attempt_id, "error": str(exc)},
                      state="blocked", owner=None, return_phase=role,
                      next_action="run `subr resume` to reconcile the original launch; "
                                  "do not start another worker")
        return False, f"launch outcome ambiguous after unexpected error: {exc}"

    patch = {"receipt": normalize_receipt(receipt)}
    if isinstance(receipt, dict) and receipt.get("recovery"):
        patch["recovery"] = receipt["recovery"]
    TS.update_attempt_evidence(db, attempt_id, patch)
    detail = f"dispatched {agent}/{model} as {attempt_id}"
    if read_only and supervised:
        detail += " (SUPERVISED read-only launch: no enforceable sandbox; watch the focused worker)"
    return True, detail

def artifact_acceptances(db, task_id):
    """Operator-accepted invalid artifacts: attempt_id -> sha256 of the accepted bytes.

    The acceptance event is the only authority: content is reinterpreted exactly
    as it existed when the operator inspected it, so a later-modified artifact
    file never silently flows downstream under a stale acceptance."""
    rows = db.execute(
        "SELECT data FROM events WHERE task_id=? AND kind='operator-artifact-acceptance' "
        "ORDER BY id", (task_id,)).fetchall()
    accepted = {}
    for row in rows:
        try:
            data = json.loads(row["data"] or "{}")
        except json.JSONDecodeError:
            continue
        if data.get("attempt_id") and data.get("artifact_sha256"):
            accepted[data["attempt_id"]] = data["artifact_sha256"]
    return accepted


def collect_evidence(db, root, task, role, checkout=None, diff_text=None):
    """Assemble phase evidence from prior validated artifacts in this task.
    The planner's output reaches the implementer; failures reach corrections.

    Invalid artifacts never reach downstream briefs on their own — validation
    is never weakened. The single exception is explicit operator acceptance:
    when a human checkpoint reinterprets a contradictory artifact with a
    recorded rationale, the accepted content feeds downstream phases exactly
    as validated failure content would, bound to the sha256 of the bytes the
    operator actually inspected. The original file is never modified."""
    evidence = {}
    rows = db.execute(
        "SELECT id, role, status, evidence FROM attempts WHERE task_id=? "
        "AND status IN ('success','failed','invalid-artifact') "
        "ORDER BY started_ts", (task["id"],)).fetchall()
    accepted = artifact_acceptances(db, task["id"])
    decisions, failures, check_results = [], [], []
    for row in rows:
        meta = json.loads(row["evidence"] or "{}")
        target = meta.get("artifact")
        accepted_failure = False
        if row["status"] == "invalid-artifact":
            want = accepted.get(row["id"])
            if not want or not target:
                continue
            raw = read_regular_file(target)
            if raw is None or hashlib.sha256(raw).hexdigest() != want:
                continue
            try:
                data = json.loads(raw.decode())
            except (UnicodeDecodeError, RecursionError, json.JSONDecodeError):
                continue
            if not isinstance(data, dict):
                continue
            # operator acceptance is always a reinterpretation as a failure
            # outcome (a request-changes verdict); the contradiction in the
            # original bytes is exactly what the human checkpoint overrode
            accepted_failure = True
        else:
            data = read_artifact(target) if target else None
        if not data:
            continue
        if row["role"] == "plan" and data.get("summary"):
            evidence["plan"] = data["summary"]
        for d in data.get("decisions", []):
            decisions.append(str(d))
        for c in data.get("checks", []):
            check_results.append(f"{c.get('name')}: {c.get('result')}")
        if data.get("status") == "failed" or accepted_failure:
            failure_parts = []
            for f in data.get("failures", []):
                if isinstance(f, dict):
                    failure_parts.append(str(f.get("summary") or f.get("title") or ""))
                elif f:
                    failure_parts.append(str(f))
            sigs = "; ".join(part for part in failure_parts if part)
            finding_parts = []
            for f in data.get("findings", []):
                if not isinstance(f, dict):
                    plain = str(f).strip() if f else ""
                    if plain:
                        finding_parts.append(plain)
                    continue
                title = str(f.get("summary") or f.get("title") or "")
                if not title:
                    continue
                location = str(f.get("path") or f.get("file") or "")
                line_no = f.get("start_line") or f.get("line")
                if location and line_no:
                    location = f"{location}:{line_no}"
                severity = str(f.get("severity") or "")
                if f.get("blocking"):
                    badge = f"[{severity + '/' if severity else ''}blocking]"
                elif severity:
                    badge = f"[{severity}]"
                else:
                    badge = ""
                prefix = " ".join(part for part in [
                    str(f.get("id") or ""),
                    badge,
                    location,
                ] if part)
                detail = str(f.get("description") or f.get("content") or "")
                recommendation = str(f.get("recommendation") or "")
                text = f"{prefix + ' ' if prefix else ''}{title}"
                if detail:
                    text += f" — {detail}"
                if recommendation:
                    text += f" Recommendation: {recommendation}"
                finding_parts.append(text)
            finding_text = "\n".join(finding_parts)
            line = f"{row['role']} attempt failed: {data.get('summary', '')} {sigs}".strip()
            if finding_text:
                line += f" | findings:\n{finding_text}"
            failures.append(line)
    if decisions:
        evidence["decisions"] = "\n".join(dict.fromkeys(decisions))
    if failures:
        evidence["failures"] = "\n".join(failures)
    if check_results and role == "review":
        evidence["check_results"] = "\n".join(check_results[-10:])
    # the diff under review: coordinator-computed, never worker-supplied.
    # callers pass the single-snapshot computation when one exists so binding,
    # brief and fingerprint all describe the same tree state
    if role == "review" and checkout:
        base_head = task_initial_head(db, task["id"])
        evidence["diff"] = (diff_text if diff_text is not None
                            else contexts.checkout_diff(checkout, base_rev=base_head))
    return evidence


# --- reconciliation --------------------------------------------------------------

def read_regular_file(path):
    try:
        fd = os.open(path or "", os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        return None
    try:
        stream = os.fdopen(fd, "rb")
    except OSError:
        os.close(fd)
        return None
    try:
        with stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return None
            return stream.read()
    except OSError:
        return None


def read_artifact(path):
    raw = read_regular_file(path)
    if raw is None:
        return None
    try:
        return json.loads(raw.decode())
    except (UnicodeDecodeError, RecursionError, json.JSONDecodeError):
        return None


def failed_checks(artifact):
    return [c for c in artifact.get("checks", []) if c.get("result") in ("fail", "error")]


def validation_evidence_ok(db, task_id, checkout=None):
    """Whether execution evidence validating the current correction cycle exists:
    the latest checks-phase artifact succeeded with at least one passing check
    AND binds the checkout fingerprint it ran against. Any amendment after
    validation changes the fingerprint, so stale cycles cannot satisfy the
    gate — the spec's "execution evidence validates those tests" is exact.

    Worker-reported checks count — they are the evidence this system accepts
    everywhere — but an entirely empty validation does not. Absent or unreadable
    artifacts fail closed: no validation evidence, no reduction.
    """
    row = db.execute(
        "SELECT evidence FROM attempts WHERE task_id=? AND role='checks' "
        "ORDER BY started_ts DESC, rowid DESC LIMIT 1", (task_id,)).fetchone()
    if row is None:
        return False
    try:
        meta = json.loads(row["evidence"] or "{}")
    except (TypeError, json.JSONDecodeError):
        return False
    target = meta.get("artifact")
    data = read_artifact(target) if target else None
    if not isinstance(data, dict):
        return False
    if data.get("status") != "success":
        return False
    checks = data.get("checks")
    if not isinstance(checks, list):
        return False
    if not any(isinstance(c, dict) and c.get("result") == "pass" for c in checks):
        return False
    if checkout is not None:
        bound = meta.get("checkout_fingerprint")
        if not bound:
            return False
        try:
            cp = contexts.checkpoint(checkout)
        except RuntimeError:
            return False
        if cp["fingerprint"] != bound:
            return False
    return True


def task_initial_head(db, task_id):
    """Earliest durable checkout head for this task, used as the review base.

    Implementation workers are allowed to commit. Binding review diffs to HEAD
    would erase exactly those committed changes in a clean checkout, so review
    evidence must instead be computed from the head recorded before the first
    phase launched. Malformed legacy evidence falls back to HEAD semantics.
    """
    rows = db.execute(
        "SELECT evidence FROM attempts WHERE task_id=? ORDER BY started_ts, rowid",
        (task_id,)).fetchall()
    for row in rows:
        try:
            evidence = json.loads(row["evidence"] or "{}")
        except json.JSONDecodeError:
            continue
        if not isinstance(evidence, dict):
            continue
        head = evidence.get("head")
        if isinstance(head, str) and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head):
            return head
    return None


def review_conservation_decision(db, task, checkout, pol):
    """Compute the review-scope classification for a review dispatch, or None
    when conservation does not apply (non-review phases, checks-only levels).

    The returned dict carries the revision binding, the classification and the
    original coordinator diff; dispatch wires them into selection, brief and
    attempt evidence. Any failure in binding or classification must fail closed
    toward full review, so exceptions here are the caller's cue to proceed
    unscoped rather than skip review.
    """
    level = task.get("level") or "medium"
    target = P.MATRIX.get(level, P.MATRIX["medium"])["review"]
    if target == "checks":
        return None
    # checkpoint BEFORE the diff: a mutation between fingerprint and diff
    # computation must be visible as a fingerprint mismatch at dispatch's
    # single-snapshot comparison, not silently bound as a stale diff under a
    # fresh fingerprint. compute_revision then hashes exactly the paths the
    # diff binds, in the same tree state.
    checkpoint = contexts.checkpoint(checkout)
    base_head = task_initial_head(db, task["id"])
    diff_text = contexts.checkout_diff(checkout, base_rev=base_head)
    revision = reviewcons.compute_revision(diff_text, checkout)
    records = TS.review_coverage_for_task(db, task["id"])
    config = (pol.get("capacity") or {}).get("review_conservation") or {}
    validation_ok = validation_evidence_ok(db, task["id"], checkout=checkout)
    decision = reviewcons.classify_review_scope(
        target, records, revision, validation_ok, config,
        current_diff_text=diff_text,
        independent_required=(target == "frontier-independent"))
    return {
        "matrix_target": target,
        "base_head": base_head,
        "diff_text": diff_text,
        "revision": revision,
        "checkpoint": checkpoint,
        "validation_ok": validation_ok,
        "decision": decision,
    }


def reconcile(db, task, artifact, pol, now=None):
    """Advance the state machine from a validated artifact. Returns (action, detail)."""
    now = time.time() if now is None else now
    task_id = task["id"]
    role = artifact["role"]
    corr = pol["corrections"]
    counts = dict(task["failure_counts"])
    total = task["corrections_total"]
    seq = phase_sequence(task.get("level") or "medium")

    if artifact["status"] == "blocked":
        return _transition_detail(db, task, "waiting_user", "worker-blocked",
                                  {"summary": artifact.get("summary", "")},
                                  next_action="answer", return_phase=role)

    failures = failed_checks(artifact)
    blocking_findings = [f for f in artifact.get("findings", [])
                         if reviewcons.is_blocking_finding(f)]

    if artifact["status"] == "failed" or failures or blocking_findings:
        if total >= corr["total_attempts_cap"]:
            return _transition_detail(db, task, "waiting_user", "correction-cap",
                                      {"total": total, "attempt_id": artifact.get("attempt_id")},
                                      next_action="human decision required",
                                      return_phase=role)
        new_sigs = []
        for check in failures:
            sig = normalize_signature(check)
            counts[sig] = counts.get(sig, 0) + 1
            new_sigs.append(sig)
        worst = max((counts[s] for s in new_sigs), default=0)
        preplan_recovery = (preimplementation_recovery_target(db, task)
                            if role in ("diagnose", "correct") else None)
        if role == "review":
            target_state, target_role = "correcting", "correct"
        elif preplan_recovery:
            # Diagnosis and legacy correction can themselves fail before the
            # first accepted plan. That failure is still planning-lifecycle
            # repair evidence, not a license to launch an unapproved mutable
            # correction worker (nor a reason to wedge on approval of a
            # nonexistent plan revision). This boundary must win over the
            # repeated-signature diagnosis branch too: diagnosing a failed
            # pre-plan diagnosis would otherwise loop repair evidence in the
            # diagnosis role instead of restoring the missing plan evidence.
            target_state, target_role = (active_state_for_role(preplan_recovery),
                                         preplan_recovery)
        elif worst >= corr["same_signature_limit"] and not task["post_diagnosis_used"]:
            return _transition_detail(db, task, "diagnosing", "diagnosis-needed",
                                      {"signatures": new_sigs, "origin_role": role}, phase="diagnose",
                                      next_action="frontier diagnosis", owner=None,
                                      failure_counts=json.dumps(counts),
                                      corrections_total=total + 1)
        elif task["post_diagnosis_used"] >= corr["post_diagnosis_limit"] and worst >= corr["same_signature_limit"]:
            return _transition_detail(db, task, "waiting_user", "post-diagnosis-exhausted",
                                      {"signatures": new_sigs}, failure_counts=json.dumps(counts),
                                      next_action="human decision required", return_phase=role)
        elif role in ("research", "plan"):
            # Pre-implementation failures are repaired by re-entering the phase
            # whose evidence is missing, with the failure carried forward in its
            # brief. Routing them through the post-implementation correction
            # role would let a critical task skip the accepted-plan/approval
            # boundary entirely.
            target_state, target_role = active_state_for_role(role), role
        else:
            target_state, target_role = "correcting", "correct"
        return _transition_detail(db, task, target_state, "correction-needed",
                                  {"signatures": new_sigs, "origin_role": role},
                                  phase=target_role,
                                  owner=None, next_action=f"dispatch {target_role}",
                                  failure_counts=json.dumps(counts),
                                  corrections_total=total + 1)

    # success path: advance to the next phase in sequence
    if role == "diagnose":
        recovery = preimplementation_recovery_target(db, task)
        target_role = recovery or "correct"
        return _transition_detail(db, task, active_state_for_role(target_role), "diagnosis-complete",
                                  {"summary": artifact.get("summary", "")},
                                  phase=target_role, owner=None,
                                  next_action=(f"dispatch {target_role}" if recovery
                                               else "apply diagnosed fix"),
                                  post_diagnosis_used=task["post_diagnosis_used"] + 1)
    try:
        idx = seq.index(role)
    except ValueError:
        idx = -1
    nxt = seq[idx + 1] if 0 <= idx + 1 < len(seq) else None
    if role == "correct":
        # Ordinary corrections go back to validation. A legacy/pre-plan
        # correction instead re-enters the first unproven pre-implementation
        # phase; it must never skip accepted planning and approval by jumping
        # directly to checks with plan_revision zero.
        recovery = preimplementation_recovery_target(db, task)
        nxt = recovery or (seq[seq.index("implement") + 1] if "implement" in seq else None)
    if nxt is None or role == "review":
        outcome = _transition_detail(db, task, "complete", "task-complete",
                                     {"summary": artifact.get("summary", "")},
                                     phase=None, owner=None, next_action="none")
        # completion-time consolidation is part of the lifecycle per spec —
        # best-effort here because memory is advisory and never blocks
        # execution; failure names the retry path
        cons = memmod.consolidate_best_effort(db, task["id"], actor="coordinator")
        adapter = hsmod.adapter_from_policy(pol)
        if adapter is not None:
            # publication mirror follows the local commit, never precedes or
            # blocks it — retries reconcile the same lesson ids idempotently.
            # the report is never silently absorbed: mirror trouble surfaces
            # exactly like consolidation trouble does, as one stderr line
            rep = hsmod.reconcile_best_effort(db, adapter)
            if rep.get("failed") or rep.get("skipped"):
                detail = rep.get("detail") or (
                    f"{len(rep['failed'])} publication(s) failed — retry with "
                    "'subr memory hindsight publish'")
                print(f"hindsight mirror: {detail}", file=sys.stderr)
        if cons.get("error"):
            print(f"memory consolidation: {cons['detail']}", file=sys.stderr)
        return outcome
    state = {"research": "researching", "plan": "planning", "implement": "implementing",
             "checks": "validating", "review": "reviewing"}.get(nxt, "planned")
    extra = {}
    if role == "plan":
        extra["plan_revision"] = (task.get("plan_revision") or 0) + 1
    return _transition_detail(db, task, state, "phase-complete",
                              {"finished": role, "next": nxt},
                              phase=nxt, owner=None, next_action=f"dispatch {nxt}", **extra)


def _transition_detail(db, task, state, kind, data, **fields):
    # Artifact-driven state advances supersede the reason any earlier phase was
    # waiting or deferred. Unless this transition itself records a fresh return
    # binding (worker-blocked, correction-cap, ...), stale return-phase state
    # must not leak into the new active/terminal phase.
    fields.setdefault("return_phase", None)
    TS.transition(db, task["id"], task["version"], "coordinator", kind, data,
                  state=state, **fields)
    return kind, json.dumps(data)


def reactivate_return_phase(db, task, kind, data=None):
    back = task["return_phase"]
    state = active_state_for_role(back)
    TS.transition(db, task["id"], task["version"], "coordinator", kind,
                  data or {"return_phase": back}, state=state, phase=back,
                  return_phase=None, next_action=f"dispatch {back}")
    return TS.get_task(db, task["id"])


def accept_invalid_artifact(db, task, attempt_id=None, note=None,
                            actor="user", pol=None, now=None):
    """Operator reinterpretation of a formally invalid artifact as a failure outcome.

    Validation is never weakened: the artifact remains formally invalid, the
    original file is byte-for-byte untouched, and only the human checkpoint can
    perform this reinterpretation — always with a recorded rationale. The
    operator may reinterpret only verdict contradictions (a success claim
    contradicted by the artifact's own failing checks or blocking findings);
    identity, binding or shape problems mean there is nothing trustworthy to
    accept. The accepted bytes are sha256-bound so downstream evidence carries
    exactly what the operator inspected. Faithful bookkeeping then runs through
    the ordinary reconcile path — failure signatures, correction caps and
    corrections_total are accounted exactly as for a validated failure.
    """
    now = time.time() if now is None else now
    if pol is None:
        pol = P.load_policy()
    if not note or not str(note).strip():
        raise OperatorAcceptanceError(
            "acceptance requires --note recording the operator's rationale")
    if task["state"] != "blocked":
        raise OperatorAcceptanceError(
            f"task is {task['state']}, not blocked on invalid completion evidence")
    rows = db.execute(
        "SELECT kind, data FROM events WHERE task_id=? ORDER BY id DESC", (task["id"],)).fetchall()
    blocking = None
    for event in rows:
        if event["kind"] in RECOVERY_BLOCKING_EVENTS:
            blocking = event
            break
    if blocking is None or blocking["kind"] != "invalid-artifact":
        raise OperatorAcceptanceError(
            "task is not blocked on an invalid-artifact transition")
    if attempt_id:
        row = db.execute(
            "SELECT * FROM attempts WHERE id=? AND task_id=?", (attempt_id, task["id"])).fetchone()
    else:
        row = db.execute(
            "SELECT * FROM attempts WHERE task_id=? AND status='invalid-artifact' "
            "ORDER BY ended_ts DESC, started_ts DESC LIMIT 1", (task["id"],)).fetchone()
    if row is None:
        raise OperatorAcceptanceError("no invalid-artifact attempt exists for this task")
    if row["status"] != "invalid-artifact":
        raise OperatorAcceptanceError(
            f"attempt {row['id']} is {row['status']}, not invalid-artifact")
    if row["id"] in artifact_acceptances(db, task["id"]):
        raise OperatorAcceptanceError(
            f"attempt {row['id']} already carries an operator acceptance")

    try:
        meta = json.loads(row["evidence"] or "{}")
    except json.JSONDecodeError:
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    target = meta.get("artifact")
    raw = read_regular_file(target) if target else None
    if raw is None:
        raise OperatorAcceptanceError(
            "artifact file is missing or unreadable; there is no content to accept")
    digest = hashlib.sha256(raw).hexdigest()
    try:
        data = json.loads(raw.decode())
    except (UnicodeDecodeError, RecursionError, json.JSONDecodeError):
        raise OperatorAcceptanceError(
            "artifact is not parseable JSON; there is no content to accept")
    if not isinstance(data, dict):
        raise OperatorAcceptanceError("artifact is not a JSON object; there is no content to accept")
    problems = contexts.validate_result_artifact(
        data, task["id"], row["id"], expected_phase=row["phase"], expected_role=row["role"])
    non_verdict = [p for p in problems if not p.startswith("success contradicts")]
    if non_verdict:
        raise OperatorAcceptanceError(
            "only verdict contradictions can be operator-accepted; this artifact has "
            "identity or shape problems: " + "; ".join(non_verdict))
    if not problems:
        raise OperatorAcceptanceError(
            "artifact validates cleanly; there is no contradiction to reinterpret")

    payload = {
        "attempt_id": row["id"],
        "role": row["role"],
        "phase": row["phase"],
        "artifact": target,
        "artifact_sha256": digest,
        "rationale": str(note).strip(),
        "reinterpreted_as": "failed",
        "contradiction": problems,
        "summary": data.get("summary", ""),
    }
    with TS.write_transaction(db):
        # the human decision is durable BEFORE the coordinator acts on it, and
        # both live in one write unit: a crash between them never leaves a
        # correction cycle whose acceptance evidence is missing
        TS.transition(db, task["id"], task["version"], actor,
                      "operator-artifact-acceptance", payload)
        fresh = TS.get_task(db, task["id"])
        reinterpreted = dict(data)
        reinterpreted["status"] = "failed"
        reinterpreted["summary"] = (
            str(data.get("summary", "")) + " [operator-accepted as a failure outcome: "
            + str(note).strip() + "]").strip()
        action, detail = reconcile(db, fresh, reinterpreted, pol, now=now)
    return TS.get_task(db, task["id"]), action, detail


def correction_cap_checkpoint(db, task_id):
    """Latest correction-cap checkpoint, ignoring later operator answer notes.

    Answers are audit input, not state transitions that consume the checkpoint.
    Any other newer event means the task has moved on and the cap artifact must
    not be replayed through this path.
    """
    rows = db.execute(
        "SELECT kind, data FROM events WHERE task_id=? ORDER BY id DESC", (task_id,)).fetchall()
    for event in rows:
        if event["kind"] == "answer":
            continue
        if event["kind"] == "correction-cap":
            return event
        return None
    return None


def continue_correction_cap(db, task, pol, note=None, actor="user", root=None, now=None):
    """Operator continuation after a correction-cap human checkpoint.

    Raising the cap is not itself enough evidence of what to do: the cap fired
    while reconciling one concrete failed artifact, and blindly resuming the
    return phase would merely repeat that phase against unchanged code. This
    path records the operator rationale, revalidates that exact artifact, and
    reconciles it under the current policy so failure signatures and
    corrections_total advance exactly once through the ordinary state machine.
    """
    now = time.time() if now is None else now
    root = root or TS.orch_root()
    if pol is None:
        pol = P.load_policy()
    if not note or not str(note).strip():
        raise OperatorContinuationError(
            "continuation requires --note recording the operator's rationale")
    if task["state"] != "waiting_user" or not task.get("return_phase"):
        raise OperatorContinuationError(
            f"task is {task['state']}, not waiting at a correction-cap return phase")
    if pending_attempt(db, task["id"]) is not None:
        raise OperatorContinuationError("a pending or launch-ambiguous attempt still exists")

    blocking = correction_cap_checkpoint(db, task["id"])
    if blocking is None:
        raise OperatorContinuationError("task is not waiting at a correction-cap transition")
    try:
        blocking_data = json.loads(blocking["data"] or "{}")
    except json.JSONDecodeError:
        raise OperatorContinuationError("correction-cap checkpoint payload is not parseable")
    if not isinstance(blocking_data, dict):
        raise OperatorContinuationError("correction-cap checkpoint payload is not a JSON object")

    cap = (pol.get("corrections") or {}).get("total_attempts_cap")
    if task["corrections_total"] >= cap:
        raise OperatorContinuationError(
            f"corrections_total {task['corrections_total']} still reaches cap {cap}; "
            "raise the machine-local correction cap before continuing")

    role = task["return_phase"]
    row = db.execute(
        "SELECT * FROM attempts WHERE task_id=? AND role=? AND status='failed' "
        "ORDER BY ended_ts DESC, started_ts DESC, rowid DESC LIMIT 1",
        (task["id"], role)).fetchone()
    if row is None:
        raise OperatorContinuationError(f"no failed {role} artifact exists for the capped correction loop")
    checkpoint_attempt = blocking_data.get("attempt_id")
    if isinstance(checkpoint_attempt, str) and checkpoint_attempt and checkpoint_attempt != row["id"]:
        raise OperatorContinuationError(
            f"correction-cap checkpoint binds {checkpoint_attempt}, but latest failed {role} attempt is {row['id']}")
    try:
        evidence = json.loads(row["evidence"] or "{}")
    except json.JSONDecodeError:
        raise OperatorContinuationError("capped attempt evidence is not parseable")
    if not isinstance(evidence, dict):
        raise OperatorContinuationError("capped attempt evidence is not a JSON object")
    expected_target = artifact_path(root, task["repo_id"], task["id"], row["id"])
    target = evidence.get("artifact") or expected_target
    artifact = read_artifact(target)
    if artifact is None:
        raise OperatorContinuationError("the artifact that caused the correction cap is missing or invalid JSON")
    problems = contexts.validate_result_artifact(
        artifact, task["id"], row["id"], expected_phase=row["phase"], expected_role=row["role"])
    problems.extend(artifact_file_problems(target, expected_target, row, evidence))
    if problems:
        raise OperatorContinuationError(
            "the capped artifact no longer validates as completion evidence: " + "; ".join(problems))
    blocking_findings = [f for f in artifact.get("findings", [])
                         if reviewcons.is_blocking_finding(f)]
    if artifact.get("status") != "failed" and not failed_checks(artifact) and not blocking_findings:
        raise OperatorContinuationError("the capped artifact carries no failure evidence to correct")

    payload = {
        "attempt_id": row["id"],
        "role": role,
        "phase": row["phase"],
        "artifact": target,
        "rationale": str(note).strip(),
        "corrections_total_before": task["corrections_total"],
        "total_attempts_cap": cap,
    }
    with TS.write_transaction(db):
        # the human decision is durable before the state machine consumes it;
        # reconcile then uses the ordinary path, so counters and signatures are
        # never special-cased or double-counted
        TS.transition(db, task["id"], task["version"], actor,
                      "operator-correction-cap-continuation", payload)
        fresh = TS.get_task(db, task["id"])
        action, detail = reconcile(db, fresh, artifact, pol, now=now)
    return TS.get_task(db, task["id"]), action, detail


RECOVERY_BLOCKING_EVENTS = {
    "terminal-failure", "missing-completion-evidence", "invalid-artifact",
    "integrity-violation", "pin-mismatch", "pin-unverified",
}

REACTIVATABLE_TERMINAL_STATUSES = {"terminal-failure", "missing-completion-evidence"}


def _terminal_failure_reactivation_candidate(db, task, attempt_id=None):
    if task["state"] != "blocked":
        raise OperatorReactivationError(
            f"task is {task['state']}, not blocked on a terminal failure")
    rows = db.execute(
        "SELECT kind, data FROM events WHERE task_id=? ORDER BY id DESC", (task["id"],)).fetchall()
    blocking = None
    for event in rows:
        if event["kind"] in RECOVERY_BLOCKING_EVENTS:
            blocking = event
            break
    if blocking is None or blocking["kind"] not in REACTIVATABLE_TERMINAL_STATUSES:
        raise OperatorReactivationError(
            "task is not blocked on a reactivatable terminal-evidence transition")
    if attempt_id:
        row = db.execute(
            "SELECT * FROM attempts WHERE id=? AND task_id=?", (attempt_id, task["id"])).fetchone()
    else:
        row = db.execute(
            "SELECT * FROM attempts WHERE task_id=? "
            "AND status IN ('terminal-failure', 'missing-completion-evidence') "
            "ORDER BY ended_ts DESC, started_ts DESC LIMIT 1", (task["id"],)).fetchone()
    if row is None:
        raise OperatorReactivationError("no terminal-failure attempt exists for this task")
    if row["status"] not in REACTIVATABLE_TERMINAL_STATUSES:
        raise OperatorReactivationError(
            f"attempt {row['id']} is {row['status']}, not reactivatable terminal evidence")
    if pending_attempt(db, task["id"]) is not None:
        raise OperatorReactivationError("a pending or launch-ambiguous attempt still exists")
    try:
        blocking_data = json.loads(blocking["data"] or "{}")
    except json.JSONDecodeError:
        raise OperatorReactivationError(
            "effect evidence is ambiguous: the blocking terminal-failure event payload is not parseable")
    if not isinstance(blocking_data, dict):
        raise OperatorReactivationError(
            "effect evidence is ambiguous: the blocking terminal-failure event payload is not a JSON object")
    return row, blocking_data


def validate_zero_effect_reactivation(db, task, row, checkout, root=None):
    """Machine-check the parts of zero effect the coordinator can prove.

    The human operator remains the authority for externally visible effects,
    exactly as a checkpointed handoff is a human decision. This validator is
    deliberately fail-closed about what the machine can contradict: an artifact
    appearing after close, mutation evidence, corrupt scan evidence, a missing
    dispatch fingerprint, or any checkout drift all make the death ambiguous.
    """
    root = root or TS.orch_root()
    try:
        evidence = json.loads(row["evidence"] or "{}")
    except json.JSONDecodeError:
        raise OperatorReactivationError(
            "effect evidence is ambiguous: attempt evidence is not parseable")
    if not isinstance(evidence, dict):
        raise OperatorReactivationError(
            "effect evidence is ambiguous: attempt evidence is not a JSON object")
    machine = {
        "attempt_id": row["id"],
        "attempt_status": row["status"],
        "role": row["role"],
        "agent": row["agent"],
        "model": row["model"],
    }
    expected_target = artifact_path(root, task["repo_id"], task["id"], row["id"])
    machine["expected_artifact"] = expected_target
    if os.path.lexists(expected_target):
        raise OperatorReactivationError(
            "effect evidence is ambiguous: a result artifact now exists at the assigned path")
    machine["artifact_absent"] = True

    outcome = evidence.get("terminal_outcome")
    outcome = outcome if isinstance(outcome, dict) else {}
    machine["terminal_outcome"] = {
        "outcome": outcome.get("outcome"),
        "method": outcome.get("method"),
        "detail": outcome.get("detail"),
        "terminal_ts": outcome.get("terminal_ts"),
    }
    mutating = outcome.get("mutating_actions") or []
    if mutating:
        raise OperatorReactivationError(
            "effect evidence is ambiguous: terminal evidence records mutating actions")
    machine["mutating_actions"] = []
    if outcome.get("scan_error"):
        raise OperatorReactivationError(
            "effect evidence is ambiguous: terminal mutation scan is incomplete")
    malformed = outcome.get("malformed_events") or 0
    if malformed:
        raise OperatorReactivationError(
            "effect evidence is ambiguous: terminal evidence contains malformed events")
    machine["mutation_scan"] = ("empty" if outcome.get("method") == "agy-stream-json"
                                else "unavailable; operator attestation required")

    expected = {"head": evidence.get("head"), "fingerprint": evidence.get("fingerprint")}
    if not expected["head"] or not expected["fingerprint"]:
        raise OperatorReactivationError(
            "effect evidence is ambiguous: dispatch lacks coordinator checkout fingerprint evidence")
    ok, detail = contexts.verify_checkpoint(checkout, expected)
    machine["checkout_verification"] = detail
    machine["head"] = expected["head"]
    machine["fingerprint"] = expected["fingerprint"]
    if not ok:
        raise OperatorReactivationError(
            "effect evidence is ambiguous: checkout fingerprint changed since dispatch")
    machine["checkout_unchanged"] = True
    return machine, evidence, outcome


def reactivate_terminal_failure(db, task, checkout, attempt_id=None, note=None,
                                confirm_zero_effect=False, actor="user", root=None):
    """Explicit operator re-entry after verified zero-effect terminal evidence.

    This is never an automatic retry. The operator must positively confirm zero
    effect and supply the evidence they inspected; the machine additionally
    verifies artifact absence, mutation-scan cleanliness and an unchanged
    checkout fingerprint before recording the user-actor transition.
    """
    if not confirm_zero_effect:
        raise OperatorReactivationError(
            "reactivation requires explicit --confirm-zero-effect; silent retry is never allowed")
    if not note or not str(note).strip():
        raise OperatorReactivationError(
            "reactivation requires --note describing the zero-effect evidence inspected")
    row, blocking = _terminal_failure_reactivation_candidate(db, task, attempt_id=attempt_id)
    machine, evidence, outcome = validate_zero_effect_reactivation(
        db, task, row, checkout, root=root)
    role = row["role"]
    payload = {
        "attempt_id": row["id"],
        "role": role,
        "phase": row["phase"],
        "blocking_event": blocking,
        "machine_checks": machine,
        "operator_attestation": {
            "actor": actor,
            "zero_effect_confirmed": True,
            "note": str(note).strip(),
            "scope": ("checkout absence/fingerprint machine-verified; externally visible "
                      "effects attested by the operator"),
        },
    }
    TS.transition(db, task["id"], task["version"], actor, "operator-reactivation",
                  payload, state=active_state_for_role(role), phase=role,
                  owner=None, return_phase=None, next_action=f"dispatch {role}")
    return TS.get_task(db, task["id"])


def completion_catalog_pin(row, evidence, checkout=None):
    """Extract exact pre-launch catalog evidence and the runtime pin to expect."""
    receipt = evidence.get("receipt") if isinstance(evidence.get("receipt"), dict) else {}
    recovery = evidence.get("recovery") if isinstance(evidence.get("recovery"), dict) else {}
    pin_path = evidence.get("pin_evidence")
    stored = read_artifact(pin_path) if pin_path else None
    if not isinstance(stored, dict):
        return None, None, "missing or unreadable stored pre-launch pin evidence"
    if stored.get("schema") != 1:
        return None, None, "stored pre-launch pin evidence has an unsupported schema"
    if stored.get("agent") != row["agent"] or stored.get("model") != row["model"]:
        return None, None, "stored pre-launch pin evidence is for a different agent/model"
    if stored.get("attempt_id") != row["id"]:
        return None, None, "stored pre-launch pin evidence has the wrong attempt id"
    if checkout is None or not launchmod._same_path(stored.get("checkout"), checkout):
        return None, None, "stored pre-launch pin evidence has the wrong checkout binding"
    instructions = evidence.get("instructions")
    instruction_bytes = read_regular_file(instructions)
    if instruction_bytes is None:
        return None, None, "stored pre-launch pin evidence cannot bind to missing worker instructions"
    prompt_hash = hashlib.sha256(instruction_bytes).hexdigest()
    if stored.get("prompt_sha256") != prompt_hash:
        return None, None, "stored pre-launch pin evidence does not match the attempt instructions"
    stored_verification = stored.get("verification")
    if not isinstance(stored_verification, dict):
        return None, None, "stored pre-launch pin evidence lacks catalog verification"
    verification = receipt.get("model_verification") or recovery.get("model_verification")
    if verification and verification != stored_verification:
        return None, None, "receipt catalog pin evidence is inconsistent with the stored pre-launch evidence"
    verification = verification or stored_verification
    if not isinstance(verification, dict):
        return None, None, "missing pre-launch catalog pin verification evidence"
    if verification.get("model") != row["model"]:
        return None, None, "catalog pin evidence is for a different model"
    if verification.get("agent") not in (None, row["agent"]):
        return None, None, "catalog pin evidence is for a different agent"
    expected_pin = verification.get("cli_model") if row["agent"] == "antigravity" else row["model"]
    if row["agent"] == "antigravity" and not expected_pin:
        return None, None, "catalog pin evidence lacks the exact agy CLI model slug"
    return verification, expected_pin, None


def completion_runtime_pin(row, evidence, expected_pin=None):
    """Return receipt runtime evidence, reconstructing deterministic paths if needed.

    A hard coordinator crash can lose the terminal-create receipt before the
    launcher's recovery object reaches SQLite. The attempt row still contains the
    deterministic evidence locations, so recovery can rebind the stream/session
    audit channel without trusting the worker or launching a duplicate.
    """
    receipt = evidence.get("receipt") if isinstance(evidence.get("receipt"), dict) else {}
    recovery = evidence.get("recovery") if isinstance(evidence.get("recovery"), dict) else {}
    existing = receipt.get("runtime_pin") or recovery.get("runtime_pin")
    if isinstance(existing, dict):
        return existing
    if row["agent"] == "devin":
        return {"method": "devin-session-db", "status": "pending", "pin": row["model"]}
    if row["agent"] != "antigravity" or not expected_pin:
        return None
    evidence_dir = evidence.get("evidence_dir")
    if not evidence_dir and evidence.get("artifact"):
        evidence_dir = os.path.dirname(evidence["artifact"])
    if not evidence_dir:
        return None
    attempt = row["id"]
    return {
        "method": "agy-stream-json-init",
        "status": "pending",
        "pin": expected_pin,
        "stream_log": os.path.join(evidence_dir, f"{attempt}.agy-stream.jsonl"),
        "stderr_log": os.path.join(evidence_dir, f"{attempt}.agy-stderr.log"),
        "settings": os.path.join(evidence_dir, f"{attempt}.agy-settings.json"),
        "sandbox_profile": os.path.join(evidence_dir, f"{attempt}.agy-sandbox.sb"),
    }


def completion_pin_status(row, evidence, checkout, pin_auditor):
    """Evaluate catalog + runtime model-pin evidence for a completed artifact."""
    verification, expected_pin, problem = completion_catalog_pin(row, evidence, checkout)
    if problem:
        return {"status": "unsupported", "detail": problem}
    runtime = completion_runtime_pin(row, evidence, expected_pin=expected_pin)
    if not isinstance(runtime, dict):
        return {"status": "unsupported", "detail": "missing runtime model pin evidence"}
    prompt = None
    instruction_bytes = read_regular_file(evidence.get("instructions"))
    if instruction_bytes is not None:
        try:
            prompt = instruction_bytes.decode()
        except UnicodeDecodeError:
            prompt = None
    if prompt is None and runtime.get("status") != "verified":
        return {"status": "unsupported",
                "detail": "worker instructions needed for runtime pin correlation are missing"}
    audit = pin_auditor(row["agent"], row["model"], prompt or "", checkout, runtime,
                        expected_pin=expected_pin)
    status = audit.get("status") if isinstance(audit, dict) else None
    if status == "verified":
        return {"status": "verified", "detail": "runtime model pin verified",
                "audit": audit, "catalog": verification}
    if status == "pending":
        return {"status": "pending", "detail": audit.get("reason", "runtime pin evidence is pending"),
                "audit": audit, "catalog": verification}
    reason = audit.get("reason", "runtime pin evidence is unsupported") if isinstance(audit, dict) else "runtime pin auditor returned malformed evidence"
    return {"status": "unsupported", "detail": reason, "audit": audit, "catalog": verification}


def artifact_file_problems(target, expected_target, row, evidence):
    """Filesystem-level completion evidence checks beyond JSON schema shape."""
    problems = []
    recorded = evidence.get("artifact")
    if recorded and os.path.abspath(recorded) != os.path.abspath(expected_target):
        problems.append("dispatch evidence artifact path does not match the attempt id")
    if os.path.abspath(target) != os.path.abspath(expected_target):
        problems.append("result artifact is not at the coordinator-assigned path")
    try:
        stat = os.lstat(target)
    except OSError:
        return problems
    if os.path.islink(target):
        problems.append("result artifact must be a regular file, not a symlink")
    elif not os.path.isfile(target):
        problems.append("result artifact is not a regular file")
    try:
        dispatch_ts = float(evidence.get("dispatch_ts") or row["started_ts"])
    except (TypeError, ValueError):
        dispatch_ts = row["started_ts"]
    if stat.st_mtime + ARTIFACT_MTIME_GRACE_SECONDS < dispatch_ts:
        problems.append("result artifact predates this dispatch")
    return problems


def recover_ambiguous_launch(db, task, checkout, row, evidence, recovery_launcher):
    """Reconcile one ambiguous launch. Never launches a fresh worker."""
    if recovery_launcher is None:
        return False, "ambiguous-launch", ("launch receipt is missing/ambiguous and no recovery "
                                           "launcher is available; inspect the original worker")
    recovery = evidence.get("recovery") or {"kind": "inspect-only"}
    try:
        receipt = recovery_launcher(recovery, checkout)
    except launchmod.AmbiguousLaunch as exc:
        TS.update_attempt_evidence(db, row["id"],
                                   {"recovery": exc.recovery, "recovery_error": str(exc)})
        return False, "ambiguous-launch", str(exc)
    except Exception as exc:
        # A recovery failure does not prove the original launch had no effects.
        TS.update_attempt_evidence(db, row["id"], {"recovery_error": str(exc)})
        return False, "ambiguous-launch", f"could not reconcile original launch: {exc}"
    patch = {"receipt": normalize_receipt(receipt), "recovery_resolved": True,
             "recovery_error": None}
    if isinstance(receipt, dict) and receipt.get("recovery"):
        patch["recovery"] = receipt["recovery"]
    TS.update_attempt_evidence(db, row["id"], patch)
    TS.set_attempt_status(db, row["id"], "dispatched")
    fresh = TS.get_task(db, task["id"])
    if fresh["state"] == "blocked" and fresh.get("return_phase"):
        reactivate_return_phase(db, fresh, "launch-receipt-recovered",
                                {"attempt": row["id"]})
    handle = receipt.get("handle") if isinstance(receipt, dict) else None
    return True, "receipt-recovered", f"launch receipt recovered for {row['id']}" + (
        f" (handle {handle})" if handle else "")


def finish_with_usage(db, row, evidence, status, pol, probe_cache=None,
                      session_probe=None, now=None, extracted=None, extra_evidence=None):
    """Close a post-launch attempt with usage accounting in the caller's transaction.

    Every terminal close of a launched metered worker records whatever provider
    counters the evidence chain carries — malformed artifacts, pin failures and
    integrity violations all consume real capacity before the evidence problem
    is detected. Extraction and accounting degrade conservatively: failures are
    evidence, never a wedge, never zero cost."""
    now = time.time() if now is None else now
    if extracted is not None:
        usage, partial, conversation, extraction_error = extracted
    else:
        usage, partial, conversation, extraction_error = \
            extract_close_usage(row, evidence, session_probe=session_probe)
    fractions, patch = usage_accounting_for_close(
        db, row["id"], usage, partial, conversation, pol, now, agent=row["agent"])
    close_evidence = dict(patch) if patch else {}
    if extraction_error:
        close_evidence["usage_extraction_error"] = extraction_error
    if isinstance(extra_evidence, dict):
        close_evidence.update(extra_evidence)
    finish_terminal_attempt(db, row["id"], status,
                            usage=usage if isinstance(usage, dict) else None,
                            evidence=close_evidence or None,
                            probe_cache=probe_cache,
                            usage_fractions=fractions)


def block_invalid_artifact(db, task_id, attempt_id, detail, probe_cache=None,
                           row=None, evidence=None, pol=None, session_probe=None, now=None):
    """Close a malformed/inconsistent completion channel without silent retry."""
    extracted = None
    if row is not None and isinstance(evidence, dict):
        extracted = extract_close_usage(row, evidence, session_probe=session_probe)
    with TS.write_transaction(db):
        if row is not None and isinstance(evidence, dict):
            finish_with_usage(db, row, evidence, "invalid-artifact", pol,
                              probe_cache=probe_cache, session_probe=session_probe, now=now,
                              extracted=extracted)
        else:
            finish_terminal_attempt(db, attempt_id, "invalid-artifact", probe_cache=probe_cache)
        fresh = TS.get_task(db, task_id)
        TS.transition(db, task_id, fresh["version"], "coordinator", "invalid-artifact",
                      {"detail": detail}, state="blocked", owner=None,
                      next_action="human review required: invalid completion evidence")
    return "invalid-artifact", detail


def block_pin_failure(db, task_id, attempt_id, status, detail, probe_cache=None,
                      row=None, evidence=None, pol=None, session_probe=None, now=None):
    """Close an attempt whose model evidence is contradicted or unprovable."""
    extracted = None
    if row is not None and isinstance(evidence, dict):
        extracted = extract_close_usage(row, evidence, session_probe=session_probe)
    with TS.write_transaction(db):
        if row is not None and isinstance(evidence, dict):
            finish_with_usage(db, row, evidence, status, pol,
                              probe_cache=probe_cache, session_probe=session_probe, now=now,
                              extracted=extracted)
        else:
            finish_terminal_attempt(db, attempt_id, status, probe_cache=probe_cache)
        fresh = TS.get_task(db, task_id)
        TS.transition(db, task_id, fresh["version"], "coordinator", status,
                      {"detail": detail}, state="blocked", owner=None,
                      next_action="human review required: model evidence failed")
    return status, detail


TERMINAL_CLOSE_STATUSES = {
    "succeeded": "missing-completion-evidence",
    "failed": "terminal-failure",
    "capacity-exhausted": "capacity-exhausted",
}


def failover_lineage_rows(db, task_id, phase):
    return db.execute("""SELECT * FROM failover_lineage
        WHERE task_id=? AND phase=? ORDER BY failover_index""",
        (task_id, phase)).fetchall()


def failover_replacements_used(db, task_id, phase):
    """Count bounded replacements already consumed for this task+phase.

    Every recorded lineage row represents one automatic replacement decision,
    whether or not its replacement dispatch completed: abandonment or deferral
    of the chain must never silently refund the bound."""
    return len(failover_lineage_rows(db, task_id, phase))


def capacity_exhausted_closures(db, task_id, phase):
    """Count capacity-exhausted attempt closures for one task+phase.

    This is the single failover-budget metric shared by the close-time gates
    and the dispatch-time backstop: every closure is a quota-consuming dead
    worker, whatever its close decision was, so the two layers cannot
    diverge."""
    row = db.execute("""SELECT COUNT(*) AS n FROM attempts
        WHERE task_id=? AND phase=? AND status='capacity-exhausted'""",
        (task_id, phase)).fetchone()
    return row["n"] if row is not None else 0


def record_failover_lineage(db, task_id, phase, role, exhausted_attempt_id,
                            failover_index, evidence, now=None):
    now = time.time() if now is None else now
    lineage_id = "fov-" + uuid.uuid4().hex[:16]
    db.execute("""INSERT INTO failover_lineage
        (id, task_id, phase, role, exhausted_attempt_id, replacement_attempt_id,
         failover_index, status, evidence, created_ts, updated_ts)
        VALUES (?,?,?,?,?,NULL,?,?,?,?,?)""",
        (lineage_id, task_id, phase, role, exhausted_attempt_id,
         failover_index, "pending", json.dumps(evidence), now, now))
    return lineage_id


def unbind_dispatched_lineage(db, task_id, phase, attempt_id, now=None):
    """Return failover lineage rows to pending when their bound replacement
    verifiably never launched (pin-unverified, unsupported, launch-failed —
    zero-usage-proven pre-effect failures only). The failover episode is still
    open: the retry that actually launches rebinds the chain instead of
    spawning an uncounted replacement outside the lineage."""
    now = time.time() if now is None else now
    # never a bare execute: outside an outer transaction sqlite3 opens an
    # implicit transaction on the connection, silently degrading every
    # following write_transaction to a never-committing savepoint
    with TS.write_transaction(db):
        db.execute("""UPDATE failover_lineage
            SET status='pending', replacement_attempt_id=NULL, updated_ts=?
            WHERE task_id=? AND phase=? AND replacement_attempt_id=? AND status='dispatched'""",
            (now, task_id, phase, attempt_id))


def finalize_pending_lineage(db, task_id, phase, replacement_attempt_id, now=None):
    """Bind the pending failover lineage row to its replacement attempt.

    Returns the lineage id when a pending row existed. Exactly-once: a second
    call for the same replacement is a no-op, and a pending row can only be
    bound once because replacement_attempt_id is unique."""
    now = time.time() if now is None else now
    row = db.execute("""SELECT * FROM failover_lineage
        WHERE task_id=? AND phase=? AND status IN ('pending','deferred')
        ORDER BY failover_index DESC LIMIT 1""", (task_id, phase)).fetchone()
    if row is None:
        return None
    evidence = json.loads(row["evidence"] or "{}")
    evidence["replacement_attempt_id"] = replacement_attempt_id
    evidence["dispatched_ts"] = now
    cursor = db.execute("""UPDATE failover_lineage
        SET replacement_attempt_id=?, status='dispatched', evidence=?, updated_ts=?
        WHERE id=? AND status IN ('pending','deferred')""",
        (replacement_attempt_id, json.dumps(evidence), now, row["id"]))
    if cursor.rowcount != 1:
        raise TS.TransitionError(f"failover lineage {row['id']} was not finalized exactly once")
    return row["id"]


def update_lineage_status(db, lineage_id, status, evidence_updates, now=None):
    now = time.time() if now is None else now
    row = db.execute("SELECT * FROM failover_lineage WHERE id=?", (lineage_id,)).fetchone()
    if row is None:
        return False
    evidence = json.loads(row["evidence"] or "{}")
    evidence.update(evidence_updates)
    db.execute("UPDATE failover_lineage SET status=?, evidence=?, updated_ts=? WHERE id=?",
               (status, json.dumps(evidence), now, lineage_id))
    return True


def abandon_open_failover_lineage(db, task_id, now=None):
    """Mark every non-terminal lineage row of an abandoned task abandoned.

    Operator visibility only: abandonment never releases reservations and never
    refunds the bounded failover count."""
    now = time.time() if now is None else now
    rows = db.execute("""SELECT * FROM failover_lineage
        WHERE task_id=? AND status IN ('pending','dispatched','deferred')""",
        (task_id,)).fetchall()
    for row in rows:
        update_lineage_status(db, row["id"], "abandoned",
                              {"abandoned_ts": now}, now=now)
    return len(rows)


def evaluate_failover_gates(db, task, row, outcome, checkout, pol, now=None):
    """Effect-aware failover decision for a proven-terminal capacity exhaustion.

    Returns (decision, evidence) where decision is one of:
    - ``failover``: zero effect proven, count available — replace automatically;
    - ``defer``: zero effect proven but the bounded count is exhausted;
    - ``block``: effect safety unproven — checkpointed handoff for human review.

    The gates never weaken with repetition: mutation evidence, a changed or
    unfingerprintable checkout, or missing dispatch fingerprint evidence all
    fail closed to human review."""
    now = time.time() if now is None else now
    role = row["role"]
    read_only = role in integrations.READ_ONLY_ROLES
    evidence_base = json.loads(row["evidence"] or "{}")
    gate_evidence = {"role": role, "read_only": read_only, "evaluated_ts": now}

    mutating = outcome.get("mutating_actions") or []
    if mutating:
        gate_evidence["mutating_actions"] = mutating[:20]
        return "block", dict(gate_evidence, reason=(
            "externally visible mutation evidence exists; checkpointed handoff "
            "requires human review"))

    # Zero-effect proof is only as strong as the scan that produced it: a
    # corrupted, truncated or partially parsed stream may have lost exactly the
    # mutating step lines the gate relies on, and evidence methods without
    # mutation scanning cannot prove anything about externally visible effect.
    if outcome.get("method") != "agy-stream-json":
        return "block", dict(gate_evidence, reason=(
            f"mutation evidence is unavailable for evidence method "
            f"{outcome.get('method')!r}; zero externally visible effect cannot "
            "be proven"))
    if outcome.get("scan_error"):
        gate_evidence["scan_error"] = outcome["scan_error"]
        return "block", dict(gate_evidence, reason=(
            f"stream scan incomplete ({outcome['scan_error']}); mutating "
            "evidence may be missing and zero effect cannot be proven"))
    malformed = outcome.get("malformed_events") or 0
    if malformed:
        gate_evidence["malformed_events"] = malformed
        return "block", dict(gate_evidence, reason=(
            f"stream contains {malformed} unparseable events; a corrupted "
            "mutating step is indistinguishable from zero effect"))

    expected = {"head": evidence_base.get("head"), "fingerprint": evidence_base.get("fingerprint")}
    if not expected["head"] or not expected["fingerprint"]:
        return "block", dict(gate_evidence, reason=(
            "no coordinator checkout fingerprint evidence recorded at dispatch; "
            "zero effect cannot be proven"))
    ok, detail = contexts.verify_checkpoint(checkout, expected)
    gate_evidence["checkout_verification"] = detail
    if not ok:
        return "block", dict(gate_evidence, reason=(
            f"coordinator checkout fingerprint changed since dispatch ({detail}); "
            "zero effect cannot be proven"))

    used = capacity_exhausted_closures(db, task["id"], row["phase"])
    capcfg = pol["capacity"]
    bound = capcfg.get("failover_count", 1)
    gate_evidence["failover_closures_used"] = used
    gate_evidence["failover_count_bound"] = bound
    if used > bound:
        return "defer", dict(gate_evidence, reason=(
            f"bounded failover count exhausted ({used}/{bound} exhausted closures); "
            "deferring until shared quota capacity returns"))
    return "failover", dict(gate_evidence, reason=(
        f"unambiguous capacity exhaustion with zero externally visible effect; "
        f"automatic replacement within bound ({used}/{bound} exhausted closures)"))


def capacity_deferral_evidence(db, task_id):
    """Operator-facing capacity deferral evidence for one task.

    Assembles what the spec requires operators to see for capacity-deferred
    work: model/family/group/window, reset evidence when known, cost class,
    rejected alternatives, failover chain state, and any human-resolution
    identity with its evidence. Pure read; returns None when the task has no
    capacity deferral evidence."""
    rows = db.execute("""SELECT kind, data, ts FROM events
        WHERE task_id=? AND kind IN ('capacity-deferred','capacity-failover',
                                     'capacity-approval-required','capacity-exhausted')
        ORDER BY id DESC LIMIT 8""", (task_id,)).fetchall()
    if not rows:
        return None
    # the newest event determines the surfaced state/kind, but evidence keys
    # merge across the recent chain: a retry's thin deferral must not erase
    # the exhaustion close's group, reset and gate evidence
    newest = rows[0]
    newest_data = json.loads(newest["data"] or "{}")
    newest_gate = newest_data.get("gate_evidence") if isinstance(newest_data.get("gate_evidence"), dict) else {}
    episode_role = newest_data.get("role") or newest_gate.get("role")
    merged = {}
    for row in reversed(rows):
        row_data = json.loads(row["data"] or "{}")
        row_gate = row_data.get("gate_evidence") if isinstance(row_data.get("gate_evidence"), dict) else {}
        row_role = row_data.get("role") or row_gate.get("role")
        # merge within the current deferral episode only: a thin deferral in
        # one phase must not inherit exhaustion evidence from an unrelated
        # phase's earlier episode
        if episode_role is not None and row_role is not None and row_role != episode_role:
            continue
        merged.update(row_data)
    data = merged
    surface = {
        "kind": newest["kind"], "ts": newest["ts"],
        "role": data.get("role"),
        "alternatives": data.get("alternatives"),
        "reset_evidence": data.get("reset_evidence"),
        "detail": data.get("detail"),
    }
    gate = data.get("gate_evidence") if isinstance(data.get("gate_evidence"), dict) else {}
    quota_group = gate.get("quota_group") or data.get("quota_group")
    surface["failover_decision"] = data.get("failover_decision")
    # closure evidence lives in gate_evidence for close-time deferrals but at
    # the top level for dispatch-time backstop deferrals. An episode can carry
    # both at different ages — a newer thin backstop deferral atop an older
    # close's gate evidence — and closures are monotonic per task/phase, so
    # the maximum is always the true count regardless of which is newer.
    closure_candidates = [v for v in (gate.get("failover_closures_used"),
                                      data.get("failover_closures_used"))
                          if isinstance(v, int) and not isinstance(v, bool)]
    # the live durable metric is always at least as current as any recorded
    # evidence: closures only accumulate, and a thin retry episode may slide
    # the close event carrying the count past the merge window entirely.
    # The metric keys on attempts.phase, and phase==role by construction
    # (every record_attempt call passes role for both) — the capacity events
    # carry "role", never "phase".
    phase = data.get("role")
    if isinstance(phase, str) and phase:
        closure_candidates.append(capacity_exhausted_closures(db, task_id, phase))
    if closure_candidates:
        surface["failover_closures_used"] = max(closure_candidates)
    count_bound = gate.get("failover_count_bound")
    if not isinstance(count_bound, int) or isinstance(count_bound, bool):
        count_bound = data.get("failover_count_bound")
    if isinstance(count_bound, int) and not isinstance(count_bound, bool):
        surface["failover_count_bound"] = count_bound
    if data.get("cost_class"):
        surface["cost_class"] = data.get("cost_class")
    if data.get("agent") or data.get("model"):
        surface["agent"] = data.get("agent")
        surface["model"] = data.get("model")

    # quarantine state for the task's group: machine reset evidence, lifting
    # requirements, and any human-resolution identity/notes
    if quota_group:
        observations = db.execute("""SELECT * FROM quota_observations
            WHERE quota_group=? ORDER BY observed_ts""", (quota_group,)).fetchall()
        ordered = sorted(observations, key=lambda o: (o["observed_ts"], o["id"]))
        parsed = [(obs, json.loads(obs["evidence"] or "{}")) for obs in ordered]
        # first pass: latest clearing evidence per window — explicit lift or
        # recovery rows always clear; exhaustion-addressing human resolutions
        # clear only windows whose exhaustion carried no reset evidence
        cleared = {}
        for obs, evidence in parsed:
            if obs["kind"] in ("lift", "recovery"):
                cleared[obs["window"]] = max(cleared.get(obs["window"]) or 0, obs["observed_ts"])
            elif obs["kind"] == "human-resolution" and evidence.get("lifts_exhaustion"):
                key = "human:" + obs["window"]
                cleared[key] = max(cleared.get(key) or 0, obs["observed_ts"])
        unlifted = []
        human = []
        for obs, evidence in parsed:
            if obs["kind"] == "human-resolution":
                human.append({"actor": evidence.get("actor"), "note": evidence.get("note"),
                              "resolution": evidence.get("resolution"),
                              "attempt_id": evidence.get("attempt_id"),
                              "reservation_id": evidence.get("reservation_id"),
                              "lifts_exhaustion": bool(evidence.get("lifts_exhaustion")),
                              "observed_ts": obs["observed_ts"]})
            elif obs["kind"] == "exhaustion" and not evidence.get("probe_corroboration"):
                obs_ts = obs["observed_ts"]
                lifted = (cleared.get(obs["window"]) or 0) > obs_ts
                human_cleared = ((cleared.get("human:" + obs["window"]) or 0) > obs_ts
                                 and not obs["reset_ts"])
                if lifted or human_cleared:
                    continue
                unlifted.append({"window": obs["window"], "reset_ts": obs["reset_ts"],
                                 "observed_ts": obs_ts,
                                 "reset_evidence_text": evidence.get("reset_evidence_text")})
        surface["quota_group"] = quota_group
        if unlifted:
            surface["exhaustion_observations"] = unlifted
        if human:
            surface["human_resolutions"] = human

    lineage = db.execute("""SELECT id, failover_index, status, exhausted_attempt_id,
        replacement_attempt_id FROM failover_lineage
        WHERE task_id=? ORDER BY failover_index""", (task_id,)).fetchall()
    if lineage:
        surface["failover_lineage"] = [dict(r) for r in lineage]
    return surface


def capacity_operator_summary(db):
    """Active/stale reservation and quarantine evidence for operator surfaces."""
    reservations = CAP.stale_reservations(db)
    groups = {}
    rows = db.execute("""SELECT DISTINCT integration, quota_group FROM quota_observations""").fetchall()
    for row in rows:
        state = CAP.evaluate_quarantine(db, row["integration"], row["quota_group"], {}, 0)
        if state is not None:
            groups[row["quota_group"]] = state["detail"]
    return {
        "counted_reservations": len(reservations),
        "reservations": reservations,
        "quarantined_groups": groups,
    }


def export_usage_burn(attempt_id, agent, model, usage, now=None, consumed_ts=None):
    """Append measured terminal token consumption to the manual-window burn ledger.

    The legacy manual windows (weekly/monthly token budgets in subscriptions.json)
    deplete through burns.jsonl, and frontier_fraction — read by plan selection and
    dispatch ordering — is computed from them. Terminal cumulative counters are
    complete session evidence, so the export happens whether or not provider-fraction
    conversion is configured. Dedupe is by attempt key: replay never double-counts.
    Partial-only evidence never exports — per-step counters cannot reconstruct
    session consumption. The burn is stamped at the consumption time (attempt end),
    never the projection time: rolling windows must charge the window the worker
    actually burned, however delayed the sweep."""
    if not isinstance(usage, dict) or not usage:
        return False
    try:
        from subr import store
        # burns only feed token-denominated manual windows: devin's ACU budget
        # is a different unit (and free SWE variants are outside it), so a
        # token export there would corrupt the accounting instantly
        cfg = store.load_config()
        sub_cfg = (cfg.get("subscriptions") or {}).get(agent) or {}
        if not sub_cfg.get("windows"):
            return False
        if str(sub_cfg.get("unit", "tokens")).lower() not in ("token", "tokens"):
            return False
        total = usage.get("total_tokens")
        if not isinstance(total, (int, float)) or isinstance(total, bool) or total <= 0:
            # provider total semantics exclude cache reads (verified against
            # production stream evidence: total == input + output exactly) —
            # the fallback mirrors that, never the cache-inflated sum
            total = sum(v for k, v in usage.items()
                        if k in ("input_tokens", "output_tokens", "thinking_tokens")
                        and isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0)
        if not total:
            return False
        key = "subr-attempt:" + attempt_id
        for burn in store.load_burns():
            if burn.get("key") == key:
                return False

        def _valid_ts(value):
            return (isinstance(value, (int, float)) and not isinstance(value, bool)
                    and math.isfinite(value) and value > 0)

        # an unrepresentable caller-supplied stamp (NaN serializes to
        # non-standard JSON, a bool or non-positive value never falls inside
        # any window) is ignored rather than written; the wall clock is the
        # last-resort stamp for direct operational calls
        if _valid_ts(consumed_ts):
            ts = consumed_ts
        elif _valid_ts(now):
            ts = now
        else:
            ts = time.time()
        store.append_burn({
            "ts": ts,
            "sub": agent, "model": model or "unknown",
            "tokens": int(round(total)),
            "key": key,
            "note": "measured terminal usage for closed orchestrated attempt",
        })
        return True
    except Exception:
        # the burn ledger is additive visibility evidence; an export failure
        # must never wedge the close — the reservation accounting already ran
        return False


def export_missing_usage_burns(db, now=None):
    """Project durable terminal usage rows into the manual-window burn ledger.

    Burns are a replayable projection of committed sqlite evidence, never a
    transactional side effect: an in-transaction file append would orphan on
    rollback, and a post-commit append would be lost on crash. Dedupe by
    attempt key makes every sweep idempotent — exactly-once emerges from the
    durable rows, not from append ordering."""
    try:
        rows = db.execute("""SELECT u.attempt_id, u.counters, a.agent, a.model, a.ended_ts
            FROM usage_observations u JOIN attempts a ON a.id=u.attempt_id
            WHERE u.kind='terminal-cumulative' AND u.conversion != 'pending'
              AND a.ended_ts IS NOT NULL""").fetchall()
    except Exception as exc:
        # the sweep is the only producer of measured burns — a silently failing
        # projection under-accounts the manual windows indefinitely, so the
        # failure must be operator-visible even though it never wedges resume.
        # stderr itself can be a closed pipe in daemon contexts — the diagnostic
        # must never become the failure it reports.
        try:
            sys.stderr.write(f"usage burn projection sweep failed: {exc}\n")
        except Exception:
            pass
        return 0
    try:
        # pre-filter keys already projected: one ledger read per sweep instead
        # of per-row config+ledger reloads (O(rows x burns) file I/O per resume)
        from subr import store
        exported_keys = {b.get("key") for b in store.load_burns() if b.get("key")}
    except Exception:
        exported_keys = None  # per-row dedupe inside export_usage_burn still applies
    exported = 0
    for row in rows:
        try:
            if exported_keys is not None and ("subr-attempt:" + str(row["attempt_id"])) in exported_keys:
                continue
            counters = json.loads(row["counters"])
        except Exception:
            # one corrupt row must never abort the projection of the rest —
            # and in the resume finally ANY escape would mask the pass result
            continue
        if isinstance(counters, dict) and export_usage_burn(
                row["attempt_id"], row["agent"], row["model"], counters, now=now,
                consumed_ts=row["ended_ts"]):
            exported += 1
    return exported


def extract_close_usage(row, evidence, session_probe=None):
    """Best-effort provider usage extraction for a closing attempt.

    Returns (usage, partial_usage, conversation_id, error). Extraction failure
    degrades to no counters with the error captured for close evidence — the
    reservation estimate then stands (conservative), never zero cost, and the
    failure stays diagnosable rather than silent."""
    usage = None
    partial = None
    conversation = None
    error = None
    try:
        if row["agent"] == "antigravity":
            stream_path = ((evidence.get("receipt") or {}).get("runtime_pin") or {}).get("stream_log")
            if not isinstance(stream_path, str) or not os.path.isfile(stream_path):
                # recovered launches can miss runtime_pin — fall back to the
                # evidence-dir scan the pin and terminal-outcome paths use,
                # or usage extraction is silently empty on exactly the closes
                # (block_invalid_artifact/block_pin_failure) that need it most
                stream_path = None
                evidence_dir = evidence.get("evidence_dir")
                if evidence_dir and row["id"]:
                    candidate = os.path.join(evidence_dir, f"{row['id']}.agy-stream.jsonl")
                    if os.path.isfile(candidate):
                        stream_path = candidate
            if not stream_path:
                # degraded closes must be distinguishable from measured
                # accounting: reconciliation on the estimate is evidence
                error = "no stream log found; measured usage unavailable"
            else:
                scan = terminalmod.scan_agy_stream(stream_path)
                if scan.get("contradictory_terminal"):
                    # contradictory terminal events corrupt the whole evidence
                    # chain — treating either declaration's counters as
                    # authoritative could replace the estimate downward with
                    # fabricated evidence. partials stay raw-only regardless.
                    error = "contradictory terminal stream events: usage evidence untrusted"
                elif isinstance(scan.get("usage"), dict):
                    usage = scan["usage"]
                partial = scan.get("partial_usage")
                conversation = scan.get("conversation_id")
                if scan.get("scan_error") and usage is None and not error:
                    error = "stream scan incomplete: " + str(scan["scan_error"])[:160]
                elif usage is None and not error and not scan.get("terminal"):
                    error = "stream has no terminal event; measured usage unavailable"
                elif usage is None and not error:
                    # a terminal event without valid counters is degradation too —
                    # distinguish it from both measured accounting and a missing flush
                    error = "terminal event carries no valid usage counters"
        elif row["agent"] == "devin":
            probe = session_probe or terminalmod.devin_session_probe
            session = probe(evidence.get("receipt") or {}, evidence)
            if isinstance(session, dict) and isinstance(session.get("usage"), dict):
                usage = session["usage"]
                conversation = session.get("session_id")
    except Exception as exc:
        usage = partial = conversation = None
        error = f"{type(exc).__name__}: {exc}"[:200]
    return usage, partial, conversation, error


def usage_accounting_for_close(db, attempt_id, usage, partial_usage, conversation_id,
                               pol, now, agent=None):
    """Record raw usage observations for a closing attempt exactly once.

    Returns (usage_fractions, evidence_patch): the normalized fractions for
    reservation reconciliation and the accounting summary for close evidence.
    Fractions are None when conversion is unknown or the attempt is unmetered —
    absence of evidence is never zero cost, the reservation estimate stands.
    Raw counters persist even without a capacity admission (devin and any
    future metered surface): the spec requires usage evidence for successful
    and failed attempts, keyed by attempt plus provider session identity.
    Accounting failure degrades to no fractions with the error in evidence —
    it must never wedge the close."""
    if not (usage or partial_usage):
        return None, None
    try:
        admission_row = db.execute("""SELECT * FROM capacity_admissions
            WHERE attempt_id=? AND status='final'
            ORDER BY version DESC LIMIT 1""", (attempt_id,)).fetchone()
        if admission_row is not None:
            integration = admission_row["integration"]
            quota_group = admission_row["quota_group"]
        else:
            integration = agent or "unknown"
            quota_group = None
        # absent conversation evidence passes through as None: the persistence
        # layer keys it stably per-attempt rather than collapsing distinct
        # attempts onto a shared placeholder
        result = CAP.record_usage_observations(
            db, attempt_id, integration, quota_group,
            conversation_id if isinstance(conversation_id, str) and conversation_id else None,
            terminal_usage=usage,
            partial_usage=partial_usage if isinstance(partial_usage, dict) else None,
            capacity_policy=(pol or {}).get("capacity") if isinstance(pol, dict) else None,
            now=now)
        patch = {"usage_accounting": {
            "conversion": result.get("conversion"),
            "superseded": result.get("superseded"),
            "conflict": result.get("conflict"),
            "terminal_id": result.get("terminal_id"),
            "partial_id": result.get("partial_id"),
        }}
        return result.get("usage_fractions"), patch
    except Exception as exc:
        return None, {"usage_accounting": {
            "error": f"{type(exc).__name__}: {exc}"[:200],
            "degraded": "reservation estimate stands; accounting failure is not zero cost",
        }}


def close_terminal_outcome(db, task_id, row, outcome, pin, grace, probe_cache=None,
                           checkout=None, pol=None, now=None):
    """Close a proven-terminal artifactless attempt and decide what follows.

    Non-capacity outcomes block for human review: closing never replaces the
    worker outside the bounded-failover machinery. Capacity exhaustion instead
    records durable quarantine evidence and evaluates effect-aware failover
    gates — zero-effect proof permits a bounded automatic replacement, an
    exhausted count defers, and unproven effects checkpoint for human review.
    Capacity exhaustion never increments correction or failure-signature
    counters.
    """
    now = time.time() if now is None else now
    status = TERMINAL_CLOSE_STATUSES[outcome["outcome"]]
    usage = outcome.get("usage") if isinstance(outcome.get("usage"), dict) else None
    pin_evidence = pin if isinstance(pin, dict) else None
    evidence = {"terminal_outcome": outcome}
    if pin_evidence:
        evidence["terminal_pin_audit"] = pin_evidence
    detail = outcome.get("detail") or "worker terminated without a result artifact"
    if outcome["outcome"] == "succeeded":
        detail = ("worker exited successfully but no valid result artifact appeared within "
                  f"the {grace}s artifact-settling grace period")
    elif outcome["outcome"] == "capacity-exhausted" and outcome.get("reset_evidence"):
        detail += f" ({outcome['reset_evidence']})"
    exhausted_close = outcome["outcome"] == "capacity-exhausted"

    # Close, quarantine recording, failover decisioning and the task transition
    # commit atomically: a crash between them would otherwise leave an active
    # task with no pending attempt, and the next resume would silently dispatch
    # a replacement worker outside the bounded failover machinery.
    with TS.write_transaction(db):
        # --- usage accounting (ws5): persist raw counters keyed by attempt
        # plus provider session identity before reconciliation, so normalized
        # actuals can replace the admission estimate exactly once. Terminal
        # cumulative counters supersede partials; unknown conversion remains
        # visible unconverted evidence rather than zero cost.
        usage_fractions, usage_patch = usage_accounting_for_close(
            db, row["id"], usage, outcome.get("partial_usage"),
            outcome.get("conversation_id"), pol, now, agent=row["agent"])
        if usage_patch:
            evidence.update(usage_patch)
        finish_terminal_attempt(db, row["id"], status, usage=usage, evidence=evidence,
                                terminal_ts=outcome.get("terminal_ts"), probe_cache=probe_cache,
                                usage_fractions=usage_fractions)
        fresh = TS.get_task(db, task_id)
        if not exhausted_close:
            TS.transition(db, task_id, fresh["version"], "coordinator", status,
                          {"detail": detail, "outcome": outcome["outcome"]},
                          state="blocked", owner=None, return_phase=None,
                          next_action="human review required: " + detail[:120])
            return status, detail

        # --- capacity exhaustion: durable quarantine, then effect-aware failover ---
        admission = db.execute("""SELECT * FROM capacity_admissions
            WHERE attempt_id=? AND status='final'
            ORDER BY version DESC LIMIT 1""", (row["id"],)).fetchone()
        quota_group = None
        quarantine_windows = []
        if admission is not None:
            integration = admission["integration"]
            quota_group = admission["quota_group"]
            admission_windows = json.loads(admission["windows"] or "{}")
            reservation_windows = [r["window"] for r in db.execute(
                "SELECT DISTINCT window FROM capacity_reservations WHERE attempt_id=?",
                (row["id"],)).fetchall()]
            # attribution is always conservative: every reserved/admitted window.
            # Narrowing by provider error prose was removed after four adversarial
            # review rounds each found new under-quarantine paths — the failure
            # direction of a wrong narrow is workers launched into genuinely
            # exhausted capacity. The wedge cost of over-attribution is bounded
            # by window reset times and mitigated by cross-family failover.
            quarantine_windows = sorted(
                set(reservation_windows) | set(admission_windows.keys()))
            # Machine reset evidence comes only from structured provider probe
            # data captured in the admission windows — never parsed from prose.
            reset_map = {}
            for window in quarantine_windows:
                window_evidence = admission_windows.get(window) or {}
                reset_value = window_evidence.get("reset_ts")
                if (isinstance(reset_value, (int, float))
                        and not isinstance(reset_value, bool)
                        and math.isfinite(reset_value) and reset_value > now):
                    reset_map[window] = reset_value
            if quarantine_windows:
                CAP.record_exhaustion_observation(
                    db, integration, quota_group, quarantine_windows,
                    {"attempt_id": row["id"], "task_id": task_id,
                     "outcome": outcome["outcome"], "detail": outcome.get("detail"),
                     "error_class": outcome.get("error_class"),
                     "reset_evidence_text": outcome.get("reset_evidence")},
                    reset_ts=reset_map, now=now)

        # if this attempt was itself a failover replacement, its chain link is spent
        db.execute("""UPDATE failover_lineage SET status='exhausted', updated_ts=?
            WHERE replacement_attempt_id=? AND status IN ('dispatched','deferred')""",
                   (now, row["id"]))

        if checkout is None or pol is None:
            decision, gate_evidence = "block", {
                "reason": "failover gates could not be evaluated without checkout "
                          "and policy context; failing closed to human review"}
        else:
            decision, gate_evidence = evaluate_failover_gates(
                db, fresh, row, outcome, checkout, pol, now=now)
        gate_evidence["quota_group"] = quota_group
        gate_evidence["quarantine_windows"] = quarantine_windows
        transition_data = {"detail": detail, "outcome": outcome["outcome"],
                           "failover_decision": decision, "gate_evidence": gate_evidence}
        if outcome.get("reset_evidence"):
            transition_data["reset_evidence"] = outcome["reset_evidence"]

        if decision == "failover":
            used = gate_evidence["failover_closures_used"]
            lineage_index = failover_replacements_used(db, task_id, row["phase"]) + 1
            lineage_id = record_failover_lineage(
                db, task_id, row["phase"], row["role"], row["id"], lineage_index,
                {"gate_evidence": {k: v for k, v in gate_evidence.items()
                                   if k != "mutating_actions"},
                 "exhausted_outcome": outcome["outcome"]})
            transition_data["failover_lineage_id"] = lineage_id
            TS.transition(db, task_id, fresh["version"], "coordinator", "capacity-failover",
                          transition_data, state=active_state_for_role(row["role"]),
                          phase=row["role"], owner=None, return_phase=None,
                          next_action=f"dispatch failover replacement for {row['role']}")
            return status, (detail + f"; bounded failover replacement "
                            f"within {used}/{gate_evidence['failover_count_bound']} "
                            "exhausted-closure bound admitted")
        if decision == "defer":
            reset_note = ""
            if outcome.get("reset_evidence"):
                reset_note = f"; reset evidence: {outcome['reset_evidence']}"
            TS.transition(db, task_id, fresh["version"], "coordinator", "capacity-deferred",
                          transition_data, state="deferred", owner=None,
                          return_phase=row["role"],
                          next_action=("resume when shared quota capacity returns: "
                                       "bounded failover count exhausted" + reset_note))
            return status, detail + "; bounded failover count exhausted, deferred"
        TS.transition(db, task_id, fresh["version"], "coordinator", status,
                      transition_data, state="blocked", owner=None, return_phase=None,
                      next_action="human review required: " + gate_evidence["reason"][:110])
        return status, detail + "; " + gate_evidence["reason"]


def resume(db, task, checkout, inventory, pol, launcher, root=None, now=None,
           allow_supervised_read_only=False, recovery_launcher=None, pin_auditor=None,
           capacity_probe=None, quota_probe_cache=None, terminal_probe=None,
           session_probe=None, reconcile_only=False):
    """Reconcile finished phases and dispatch the next one. Returns (action, detail)."""
    now = time.time() if now is None else now
    try:
        return _resume_impl(db, task, checkout, inventory, pol, launcher, root=root,
                            now=now,
                            allow_supervised_read_only=allow_supervised_read_only,
                            recovery_launcher=recovery_launcher, pin_auditor=pin_auditor,
                            capacity_probe=capacity_probe, quota_probe_cache=quota_probe_cache,
                            terminal_probe=terminal_probe, session_probe=session_probe,
                            reconcile_only=reconcile_only)
    finally:
        # every pass end projects newly-durable usage rows into the burn ledger.
        # Closes end their pass with returns, and the terminal-state early
        # return precedes any in-pass sweep placement — without the finally, the
        # last close of a completing task could never export once no
        # non-terminal task remains to resume. Internally exception-safe, and
        # the outer guard keeps even an unforeseen defect there from masking
        # the pass result or an in-flight exception.
        try:
            export_missing_usage_burns(db, now=now)
        except Exception:
            pass


def _resume_impl(db, task, checkout, inventory, pol, launcher, root=None, now=None,
                 allow_supervised_read_only=False, recovery_launcher=None, pin_auditor=None,
                 capacity_probe=None, quota_probe_cache=None, terminal_probe=None,
                 session_probe=None, reconcile_only=False):
    root = root or TS.orch_root()
    now = time.time() if now is None else now
    checkout = contexts.canonical_checkout(checkout)
    pin_auditor = pin_auditor or launchmod.audit_runtime_pin
    task_id = task["id"]
    if task["state"] in TS.TERMINAL_STATES:
        return "terminal", f"task is {task['state']}"

    # A coordinator can crash after closing an attempt but before reconciling
    # its reservation. Reconcile that durable terminal evidence on restart;
    # active or ambiguous attempts are deliberately skipped by the sweep.
    CAP.reconcile_crash_stale_reservations(db, probe_cache=quota_probe_cache)

    row = pending_attempt(db, task_id)
    if (task["state"] == "waiting_user" and task.get("return_phase")
            and not edits_gated(task, pol, db)):
        if correction_cap_checkpoint(db, task_id) is not None:
            return "held", ("correction cap requires an explicit operator continuation; "
                            "raise the machine-local cap if appropriate and run "
                            "`subr continue-correction` with a recorded rationale")
        capacity_gate = TS.capacity_approval_state(db, task_id)
        if capacity_gate is not None and capacity_gate["approved"] is None:
            return "held", ("exact capacity approval is still required; run `subr approve` "
                            "only if the recorded phase, cost and prompt are acceptable")
        needs_supervision = "--supervised-read-only" in (task.get("next_action") or "")
        if needs_supervision and not allow_supervised_read_only:
            return "held", ("read-only supervision is still required; rerun with "
                            "--supervised-read-only while watching the worker")
        task = reactivate_return_phase(db, task, "resumed-from-wait")
    elif task["state"] == "deferred" and task.get("return_phase"):
        # Capacity/pinning is deliberately rechecked by dispatch, not trusted
        # from the old deferral event.
        task = reactivate_return_phase(db, task, "retry-after-deferral")
    elif task["state"] in ("waiting_user", "blocked", "deferred"):
        if not (task["state"] == "blocked" and row is not None and row["status"] == "launch-ambiguous"):
            return "held", f"task is {task['state']}: {task['next_action']}"

    # Is there a pending attempt with a result artifact?
    row = pending_attempt(db, task_id)
    if row:
        evidence = json.loads(row["evidence"] or "{}")
        expected_target = artifact_path(root, task["repo_id"], task_id, row["id"])
        target = evidence.get("artifact") or expected_target
        target_exists = bool(target) and os.path.lexists(target)
        artifact = read_artifact(target) if target else None

        if artifact is None:
            if target_exists:
                try:
                    age = time.time() - os.lstat(target).st_mtime
                except OSError:
                    age = MALFORMED_ARTIFACT_GRACE_SECONDS
                if age < MALFORMED_ARTIFACT_GRACE_SECONDS:
                    return "waiting", ("malformed result artifact may still be a partial write; "
                                       f"waiting for it to settle for {row['id']}")
                return block_invalid_artifact(
                    db, task_id, row["id"],
                    "result artifact exists but is not valid JSON", probe_cache=quota_probe_cache,
                    row=row, evidence=evidence, pol=pol, session_probe=session_probe, now=now)
            if row["status"] == "launch-ambiguous" or not evidence.get("receipt"):
                recovered, action, detail = recover_ambiguous_launch(
                    db, task, checkout, row, evidence, recovery_launcher)
                if recovered:
                    return "waiting", detail + "; no result artifact yet"
                return action, detail
            if evidence.get("receipt"):
                # The pin audit runs first: integrity evidence dominates any
                # terminal classification, and a verified audit enriches the
                # receipt binding (e.g. the Devin session identity) that the
                # terminal reconciler needs for contradiction detection.
                try:
                    pin = completion_pin_status(row, evidence, checkout, pin_auditor)
                except launchmod.PinMismatchError as exc:
                    return block_pin_failure(db, task_id, row["id"], "pin-mismatch", str(exc),
                                  probe_cache=quota_probe_cache,
                                  row=row, evidence=evidence, pol=pol,
                                  session_probe=session_probe, now=now)
                audit = pin.get("audit")
                if pin["status"] == "verified" and isinstance(audit, dict):
                    current = evidence.get("receipt") or {}
                    runtime = current.get("runtime_pin") or {}
                    # The audit wins on conflicts but launch-time diagnostic keys
                    # (stdout/stderr logs, sandbox profile) survive only in the
                    # original pin — merge, never replace. Skipping the writeback
                    # when the audit adds nothing avoids a write per resume tick.
                    merged_pin = dict(runtime)
                    merged_pin.update(audit)
                    if merged_pin != runtime:
                        receipt = dict(current)
                        receipt["runtime_pin"] = merged_pin
                        if pin.get("catalog") and not receipt.get("model_verification"):
                            receipt["model_verification"] = pin["catalog"]
                        TS.update_attempt_evidence(db, row["id"], {"receipt": receipt})
                        evidence["receipt"] = receipt
                # Terminal evidence is consulted before the artifact-wait path:
                # a dead worker's close reason is its terminal outcome, never a
                # missing pin audit, and ambiguous evidence never duplicates.
                outcome = terminalmod.normalize_terminal_outcome(
                    row["agent"], row, evidence, checkout,
                    process_probe=terminal_probe, session_probe=session_probe, now=now,
                    prior_observation=evidence.get("terminal_observation"))
                observation = dict(evidence.get("terminal_observation") or {})
                obs_patch = {}
                if outcome["outcome"] in TERMINAL_CLOSE_STATUSES and not observation.get("terminal_first_observed_ts"):
                    obs_patch["terminal_first_observed_ts"] = now
                if outcome.get("exit_observed_ts") and not observation.get("exit_observed_ts"):
                    obs_patch["exit_observed_ts"] = outcome["exit_observed_ts"]
                if obs_patch:
                    observation.update(obs_patch)
                    TS.update_attempt_evidence(db, row["id"], {"terminal_observation": observation})
                if outcome["outcome"] in TERMINAL_CLOSE_STATUSES:
                    grace = pol["capacity"]["artifact_settling_grace_seconds"]
                    if outcome["outcome"] == "succeeded":
                        terminal_ts = outcome.get("terminal_ts")
                        if not isinstance(terminal_ts, (int, float)) or isinstance(terminal_ts, bool):
                            terminal_ts = observation.get("terminal_first_observed_ts") or now
                        if terminal_ts + grace > now:
                            return "waiting", (f"worker exited successfully; waiting up to {grace}s "
                                               f"for the result artifact to settle for {row['id']}")
                    return close_terminal_outcome(db, task_id, row, outcome, pin, grace,
                                                  probe_cache=quota_probe_cache,
                                                  checkout=checkout, pol=pol, now=now)
                if pin["status"] == "unsupported":
                    return block_pin_failure(db, task_id, row["id"], "pin-unverified", pin["detail"],
                                  probe_cache=quota_probe_cache,
                                  row=row, evidence=evidence, pol=pol,
                                  session_probe=session_probe, now=now)
                if outcome["outcome"] == "ambiguous":
                    return "waiting", (f"terminal evidence is ambiguous for {row['id']}; "
                                       "not dispatching a duplicate: " + outcome.get("detail", ""))
            return "waiting", f"no result artifact yet for {row['id']}"

        # A result artifact is completion evidence only when bound to a recorded
        # launch. If the receipt is absent, reconcile first rather than accepting
        # an unprovable evidence chain or starting a duplicate worker.
        if not evidence.get("receipt"):
            recovered, action, detail = recover_ambiguous_launch(
                db, task, checkout, row, evidence, recovery_launcher)
            if not recovered:
                return action, ("result artifact exists but the launch evidence chain is incomplete: "
                                + detail)
            row = pending_attempt(db, task_id)
            evidence = json.loads(row["evidence"] or "{}")

        problems = contexts.validate_result_artifact(
            artifact, task_id, row["id"], expected_phase=row["phase"], expected_role=row["role"])
        problems.extend(artifact_file_problems(target, expected_target, row, evidence))
        if problems:
            return block_invalid_artifact(db, task_id, row["id"], "; ".join(problems),
                                       probe_cache=quota_probe_cache,
                                       row=row, evidence=evidence, pol=pol,
                                       session_probe=session_probe, now=now)

        try:
            pin = completion_pin_status(row, evidence, checkout, pin_auditor)
        except launchmod.PinMismatchError as exc:
            return block_pin_failure(db, task_id, row["id"], "pin-mismatch", str(exc),
                                  probe_cache=quota_probe_cache,
                                  row=row, evidence=evidence, pol=pol,
                                  session_probe=session_probe, now=now)
        if pin["status"] == "pending":
            return "waiting", "runtime model pin evidence is pending: " + pin["detail"]
        if pin["status"] != "verified":
            return block_pin_failure(db, task_id, row["id"], "pin-unverified", pin["detail"],
                                  probe_cache=quota_probe_cache,
                                  row=row, evidence=evidence, pol=pol,
                                  session_probe=session_probe, now=now)
        audit = pin.get("audit")
        if isinstance(audit, dict):
            receipt = dict(evidence.get("receipt") or {})
            runtime = receipt.get("runtime_pin") or {}
            merged_pin = dict(runtime)
            merged_pin.update(audit)
            if merged_pin != runtime or (pin.get("catalog") and not receipt.get("model_verification")):
                # skipping the writeback when the audit adds nothing avoids a
                # write transaction per settling poll tick
                receipt["runtime_pin"] = merged_pin
                if pin.get("catalog") and not receipt.get("model_verification"):
                    receipt["model_verification"] = pin["catalog"]
                TS.update_attempt_evidence(db, row["id"], {"receipt": receipt})
                evidence["receipt"] = receipt

        # usage-evidence settling (ws5): the agy terminal result event — the
        # only authoritative consumption evidence — flushes with the worker's
        # final turn, moments after result.json appears. Closing on the
        # artifact alone reconciles on the estimate and never exports the
        # burn: systematic under-accounting until provider probes catch up,
        # and permanent in the manual windows. While the process is provably
        # alive the evidence is still arriving, so defer within the artifact
        # settling grace; past it, degraded accounting is the correct close.
        # Unprovable liveness never defers — waiting helps only when evidence
        # is actually arriving. The pin audit runs FIRST (integrity evidence
        # dominates settling), and the grace anchor is coordinator-owned:
        # usage_settling_first_observed_ts is persisted in attempt evidence on
        # first sight. Anchoring to the artifact st_mtime would let a lingering
        # worker re-touch the file inside every grace window and wedge the task
        # in 'waiting' forever — the worker owns that file.
        settle_note = None
        if row["agent"] == "antigravity":
            try:
                settle_outcome = terminalmod.normalize_terminal_outcome(
                    row["agent"], row, evidence, checkout,
                    process_probe=terminal_probe, session_probe=session_probe, now=now,
                    prior_observation=evidence.get("terminal_observation"))
            except Exception as exc:
                settle_outcome = None
                settle_note = ("terminal-outcome normalization raised during settling: "
                               + str(exc)[:160])
            if isinstance(settle_outcome, dict) and settle_outcome.get("outcome") == "running":
                grace = pol["capacity"]["artifact_settling_grace_seconds"]
                first_observed = evidence.get("usage_settling_first_observed_ts")
                if (not isinstance(first_observed, (int, float))
                        or isinstance(first_observed, bool) or first_observed <= 0):
                    first_observed = now
                    TS.update_attempt_evidence(db, row["id"],
                                               {"usage_settling_first_observed_ts": now})
                if now - first_observed < grace:
                    return "waiting", ("worker process is still finishing its final turn; "
                                       f"waiting up to {grace}s for terminal usage evidence "
                                       f"to flush for {row['id']}")
                if settle_note is None:
                    settle_note = ("settling grace expired with the worker process still "
                                   "running; terminal usage evidence never flushed")
        usage_degradation_evidence = {"usage_settling_note": settle_note} if settle_note else None

        cp_ok, cp_detail = verify_readonly_integrity(checkout, artifact, evidence)
        if not cp_ok:
            extracted = extract_close_usage(row, evidence, session_probe=session_probe)
            with TS.write_transaction(db):
                finish_with_usage(db, row, evidence, "integrity-violation", pol,
                                  probe_cache=quota_probe_cache,
                                  session_probe=session_probe, now=now, extracted=extracted,
                                  extra_evidence=usage_degradation_evidence)
                fresh = TS.get_task(db, task_id)
                TS.transition(db, task_id, fresh["version"], "coordinator", "integrity-violation",
                              {"detail": cp_detail}, state="blocked", owner=None,
                              next_action="human review required: read-only phase modified the checkout")
            return "integrity-violation", cp_detail
        # --- usage accounting (ws5) for the artifact close, atomic with the
        # attempt close, reservation reconciliation and task transition: a
        # crash inside the unit leaves no half-applied ledger state, and the
        # restart sweep reconciles from the durable usage rows exactly once.
        success_usage, success_partial, success_conversation, extraction_error = \
            extract_close_usage(row, evidence, session_probe=session_probe)
        with TS.write_transaction(db):
            success_fractions, success_patch = usage_accounting_for_close(
                db, row["id"], success_usage, success_partial, success_conversation, pol, now,
                agent=row["agent"])
            close_evidence = dict(success_patch) if success_patch else {}
            if extraction_error:
                close_evidence["usage_extraction_error"] = extraction_error
            if usage_degradation_evidence:
                close_evidence.update(usage_degradation_evidence)
            if not close_evidence:
                close_evidence = None
            # review conservation (ws6): successful review evidence is accepted
            # only with a valid coverage manifest. Zero findings with an empty
            # file selection, or in-scope production files excluded, are not
            # clean coverage — the close records the rejection, the task stays
            # in review, and persistent failure escalates to a human.
            coverage_failure = None
            coverage_record = None
            if artifact.get("role") == "review":
                # coverage records matter for every review that engaged the diff —
                # findings-bearing rounds are exactly the chain links focused-delta
                # reduction relies on. Only a clean success close can be REJECTED
                # for insufficient coverage, though: a findings round already routes
                # to correcting, and invalid coverage there simply never seeds the
                # chain, so the next round escalates to full on its own.
                has_findings = any(reviewcons.is_blocking_finding(f)
                                   for f in artifact.get("findings") or [])
                engaged = artifact.get("status") == "success" or has_findings
                if engaged:
                    try:
                        attempt_meta = json.loads(row["evidence"] or "{}")
                    except (TypeError, json.JSONDecodeError):
                        attempt_meta = {}
                    scope_ev = attempt_meta.get("review_scope")
                    scope_ev = scope_ev if isinstance(scope_ev, dict) else {}
                    scope_files = scope_ev.get("review_files")
                    derivation_failed = False
                    if scope_files is None:
                        # missing scope evidence (conservation failure or a
                        # pre-ws6 dispatch) must not vacuously satisfy the
                        # floor. The read-only integrity check has already
                        # proven the tree unchanged since dispatch, so the
                        # close-time diff IS the dispatch-time diff — derive
                        # the scope from it rather than trusting nothing.
                        try:
                            close_diff = contexts.checkout_diff(
                                checkout, base_rev=task_initial_head(db, task_id))
                            close_revision = reviewcons.compute_revision(close_diff, checkout)
                            scope_files = sorted(close_revision["files"])
                        except Exception:
                            derivation_failed = True
                            scope_files = []
                    if derivation_failed:
                        # no trustworthy scope exists at all: fail closed —
                        # rubber-stamp evidence is never acceptable when what
                        # should have been reviewed is unknown
                        cov_ok, cov_problems = False, [
                            "review scope evidence missing and close-time derivation failed"]
                    else:
                        cov_ok, cov_problems = reviewcons.validate_review_coverage(
                            artifact, scope_files or [])
                    if cov_ok:
                        admission_row = db.execute(
                            "SELECT family FROM capacity_admissions WHERE attempt_id=? "
                            "AND status='final' ORDER BY version DESC LIMIT 1",
                            (row["id"],)).fetchone()
                        family = admission_row["family"] if admission_row else None
                        if family is None:
                            # non-metered agents never carry admissions; the
                            # pinned model evidence is the family binding
                            pin = attempt_meta.get("model_pin") or {}
                            family = pin.get("family") if isinstance(pin, dict) else None
                        coverage_record = reviewcons.coverage_record_for_close(
                            artifact, attempt_meta, scope_ev, now,
                            task_id=task_id, attempt_id=row["id"], agent=row["agent"],
                            model=row["model"], family=family)
                    elif artifact.get("status") == "success":
                        coverage_failure = cov_problems
                    else:
                        close_evidence = dict(close_evidence or {})
                        close_evidence["coverage_validation_failure"] = cov_problems
            close_status = artifact["status"]
            if coverage_failure:
                close_status = "insufficient-coverage"
                close_evidence = dict(close_evidence or {})
                close_evidence["coverage_validation_failure"] = coverage_failure
            finish_terminal_attempt(db, row["id"], close_status,
                                    usage=success_usage if isinstance(success_usage, dict) else None,
                                    evidence=close_evidence,
                                    probe_cache=quota_probe_cache,
                                    usage_fractions=success_fractions)
            if coverage_record is not None:
                TS.record_review_coverage(db, coverage_record)
            fresh = TS.get_task(db, task_id)
            if coverage_failure:
                # consecutive-glyph counting: valid engaged reviews reset the
                # count, so transient worker glitches separated by real progress
                # never compound into a wedge; only a reviewer persistently
                # failing the coverage contract escalates
                # only rounds where a worker actually produced review evidence
                # count or reset the streak. An allowlist, not a denylist:
                # pre-launch terminal statuses never carried a reviewer, and
                # letting any of them (capacity-superseded, capacity-exhausted
                # failover links, pin failures, launch failures, or any future
                # pre-evidence status) reset the count would wedge the cap at 1
                # forever while burning quota on every redispatch
                streak_rows = db.execute(
                    "SELECT status FROM attempts WHERE task_id=? AND role='review' "
                    "AND status IN ('insufficient-coverage', 'success', 'failed', 'blocked') "
                    "ORDER BY started_ts DESC, rowid DESC", (task_id,)).fetchall()
                insufficient_count = 0
                for status_row in streak_rows:
                    if status_row["status"] == "insufficient-coverage":
                        insufficient_count += 1
                    else:
                        break
                if insufficient_count >= 2:
                    TS.transition(db, task_id, fresh["version"], "coordinator",
                                  "coverage-insufficient-cap",
                                  {"problems": coverage_failure, "count": insufficient_count},
                                  state="waiting_user", owner=None, return_phase="review",
                                  next_action="human review required: reviewer persistently "
                                              "failed to report exact coverage")
                    action, detail = "coverage-insufficient-cap", json.dumps(
                        {"problems": coverage_failure})
                else:
                    TS.transition(db, task_id, fresh["version"], "coordinator",
                                  "coverage-insufficient",
                                  {"problems": coverage_failure},
                                  state="reviewing", phase="review", owner=None,
                                  next_action="redispatch review: coverage insufficient")
                    action, detail = "coverage-insufficient", json.dumps(
                        {"problems": coverage_failure})
            else:
                action, detail = reconcile(db, fresh, artifact, pol)
        task = TS.get_task(db, task_id)
        if reconcile_only:
            return action, (f"{detail}; reconcile-only: validation and next dispatch "
                            "suppressed in this checkout")
        if task["state"] in TS.ACTIVE_STATES and task["phase"] == "checks":
            vaction, vdetail = run_validation(
                db, task, checkout, inventory, pol, launcher, root=root,
                allow_supervised_read_only=allow_supervised_read_only,
                              capacity_probe=capacity_probe,
                              quota_probe_cache=quota_probe_cache)
            return action, f"{detail}; validation: {vdetail}"
        if task["state"] in TS.ACTIVE_STATES:
            ok, launch_detail = dispatch(db, task, checkout, inventory, pol, launcher, root=root,
                                         allow_supervised_read_only=allow_supervised_read_only,
                              capacity_probe=capacity_probe,
                              quota_probe_cache=quota_probe_cache)
            return action, f"{detail}; next dispatch: {launch_detail}"
        return action, detail

    # no pending attempt: dispatch current phase unless this pass was explicitly
    # limited to reconciling evidence in the dispatch-bound checkout
    if reconcile_only:
        return "noop", "reconcile-only: no pending result artifact; dispatch suppressed"
    if task["state"] in TS.ACTIVE_STATES and task["phase"] == "checks":
        # validation is coordinator execution, not a model dispatch. A crash —
        # or an intentional reconcile-only pass — can leave the task exactly
        # here; recover by running the configured gate in the implementation
        # checkout rather than trying to launch a nonexistent checks worker.
        action, detail = run_validation(
            db, task, checkout, inventory, pol, launcher, root=root,
            allow_supervised_read_only=allow_supervised_read_only,
            capacity_probe=capacity_probe,
            quota_probe_cache=quota_probe_cache)
        return action, "validation recovered: " + detail
    if task["state"] in TS.ACTIVE_STATES or task["state"] == "planned":
        ok, detail = dispatch(db, task, checkout, inventory, pol, launcher, root=root,
                              allow_supervised_read_only=allow_supervised_read_only,
                              capacity_probe=capacity_probe,
                              quota_probe_cache=quota_probe_cache)
        return "dispatched" if ok else "deferred", detail
    return "noop", task["state"]

def verify_readonly_integrity(checkout, artifact, dispatch_evidence):
    """Read-only phases must leave the tree untouched. The reference fingerprint
    is the one the coordinator recorded at dispatch — never worker-supplied data."""
    if artifact.get("role") not in ("research", "review"):
        return True, "mutable phase"
    expected = (dispatch_evidence or {}).get("fingerprint")
    if not expected:
        return False, "no coordinator dispatch fingerprint recorded"
    try:
        cp = contexts.checkpoint(checkout)
    except RuntimeError as exc:
        return False, str(exc)
    if cp["fingerprint"] != expected:
        return False, "read-only phase modified the checkout"
    return True, "unchanged"


def persist_validation_attempt(db, task, artifact, root, now=None, checkout=None):
    """Record coordinator-run validation as a terminal attempt row.

    Review conservation's reduction floor requires execution evidence validating
    the amendment; validation is coordinator work, but it is work — the attempts
    table is the evidence substrate every other consumer reads, so the checks
    artifact and its row live there exactly like worker-produced ones.
    """
    now = time.time() if now is None else now
    attempt_id = "checks-" + uuid.uuid4().hex[:16]
    artifact = dict(artifact)
    artifact["attempt_id"] = attempt_id
    evidence = {}
    if checkout:
        # the execution-evidence binding: review conservation's reduction gate
        # must know these results describe THIS tree state, not a stale cycle's.
        # Any amendment after validation changes the fingerprint and the gate
        # fails closed back to full review.
        try:
            cp = contexts.checkpoint(checkout)
            evidence["checkout_fingerprint"] = cp["fingerprint"]
        except Exception:
            pass
    if root:
        task_evidence_dir = os.path.join(root, "repositories", task["repo_id"],
                                         "tasks", task["id"])
        try:
            os.makedirs(task_evidence_dir, exist_ok=True)
            target = os.path.join(task_evidence_dir, f"{attempt_id}.{RESULT_NAME}")
            with open(target, "x") as f:
                json.dump(artifact, f, indent=2)
            evidence["artifact"] = target
        except OSError:
            pass
    # the insert MUST run inside write_transaction: a bare execute leaves an
    # uncommitted implicit transaction that degrades every subsequent
    # write_transaction in this process to a non-committing savepoint, losing
    # the task state machine on process exit
    with TS.write_transaction(db):
        db.execute("""INSERT INTO attempts
            (id, task_id, phase, role, agent, model, started_ts, ended_ts, status, usage, evidence)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (attempt_id, task["id"], "checks", "checks", "coordinator", None,
             now, now, artifact.get("status") or "failed", None, json.dumps(evidence)))
    return attempt_id


def run_validation(db, task, checkout, inventory, pol, launcher, root=None, now=None,
                   allow_supervised_read_only=False, capacity_probe=None, quota_probe_cache=None):
    """Validation is deterministic: the coordinator runs configured commands
    itself, records results and reconciles — no model is involved."""
    import subprocess
    commands = pol.get("validation_commands") or []
    if not commands:
        # no configured commands: rely on worker-reported checks, marked as such,
        # and advance. This is the weak path and the brief says so.
        artifact = {"schema_version": 1, "task_id": task["id"], "attempt_id": "coordinator",
                    "phase": "validating", "role": "checks", "status": "success",
                    "summary": "no validation commands configured; worker-reported results only",
                    "checks": [], "failures": [], "findings": [], "decisions": []}
        persist_validation_attempt(db, task, artifact, root, checkout=checkout)
        fresh = TS.get_task(db, task["id"])
        action, detail = reconcile(db, fresh, artifact, pol)
        after = TS.get_task(db, task["id"])
        if after["state"] in TS.ACTIVE_STATES and after["phase"] not in (None, "checks"):
            ok, launch_detail = dispatch(db, after, checkout, inventory, pol, launcher, root=root,
                                         allow_supervised_read_only=allow_supervised_read_only,
                              capacity_probe=capacity_probe,
                              quota_probe_cache=quota_probe_cache)
            return action, f"{detail} (worker-reported); next: {launch_detail}"
        return action, detail + " (worker-reported)"
    checks = []
    for cmd in commands:
        try:
            out = subprocess.run(cmd, shell=True, cwd=checkout, capture_output=True, timeout=600)
            checks.append({"name": cmd, "result": "pass" if out.returncode == 0 else "fail",
                           "error_class": f"exit-{out.returncode}" if out.returncode else None})
        except (OSError, subprocess.SubprocessError) as exc:
            checks.append({"name": cmd, "result": "error", "error_class": type(exc).__name__})
    checks = [{k: v for k, v in c.items() if v is not None} for c in checks]
    status = "success" if all(c["result"] == "pass" for c in checks) else "failed"
    artifact = {"schema_version": 1, "task_id": task["id"], "attempt_id": "coordinator",
                "phase": "validating", "role": "checks", "status": status,
                "summary": f"{sum(1 for c in checks if c['result'] == 'pass')}/{len(checks)} checks pass",
                "checks": checks, "failures": [], "findings": [], "decisions": []}
    persist_validation_attempt(db, task, artifact, root, checkout=checkout)
    fresh = TS.get_task(db, task["id"])
    action, detail = reconcile(db, fresh, artifact, pol)
    after = TS.get_task(db, task["id"])
    if after["state"] in TS.ACTIVE_STATES and after["phase"] not in (None, "checks"):
        ok, launch_detail = dispatch(db, after, checkout, inventory, pol, launcher, root=root,
                                     allow_supervised_read_only=allow_supervised_read_only,
                              capacity_probe=capacity_probe,
                              quota_probe_cache=quota_probe_cache)
        return action, f"{detail}; next: {launch_detail}"
    return action, detail
