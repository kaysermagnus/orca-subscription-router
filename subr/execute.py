"""Supervised execution: dispatch, reconciliation and correction loops.

The coordinator (this module) is the only writer of orchestrator state.
Workers are processes launched through Orca; they communicate results ONLY
through validated result artifacts. Dispatch is asynchronous: `run` launches
and returns; `resume` reconciles. Tests inject fake launchers — nothing here
launches a real agent unless wired through the CLI.
"""

import hashlib
import inspect
import json
import os
import stat
import time
import uuid

from . import contexts, integrations, launch as launchmod, plan as planmod, taskstore as TS

RESULT_NAME = "result.json"
MALFORMED_ARTIFACT_GRACE_SECONDS = 2.0
ARTIFACT_MTIME_GRACE_SECONDS = 2.0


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
        if entry.get("source") != "swe" or entry.get("verified_free") is not True:
            return None, "Devin pin is not a verified-free standalone SWE variant"
    return {
        "agent": agent,
        "model": model,
        "method": "exact-inventory-id",
        "source": entry.get("source"),
        "family": entry.get("family"),
        "verified_free": entry.get("verified_free"),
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
             allow_supervised_read_only=False):
    """Create a task and start execution. Critical levels gate on plan approval
    before any edit phase; planning may proceed. Returns (task_id, action, detail)."""
    now = time.time() if now is None else now
    root = root or TS.orch_root()
    checkout = contexts.canonical_checkout(checkout)
    execution_inventory = integrations.execution_inventory(inventory)
    preview = planmod.build_preview(task_text, execution_inventory, pol)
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
                          allow_supervised_read_only=allow_supervised_read_only)
    return tid, "dispatched" if ok else "deferred", detail


def edits_gated(task, pol):
    """Critical tasks cannot enter implementation before plan approval."""
    if task.get("level") != "critical":
        return False
    if task.get("phase") not in ("implement", "correct"):
        return False
    return task["approved_plan_revision"] < max(1, task["plan_revision"])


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
        "\"failures\": [...], \"findings\": [...]}",
        "",
        "=== BRIEF ===",
        brief,
    ]
    prompt = "\n".join(lines)
    with open(path, "w") as f:
        f.write(prompt)
    return prompt


def dispatch(db, task, checkout, inventory, pol, launcher, root=None, now=None,
             allow_supervised_read_only=False):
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
    if edits_gated(task, pol):
        TS.transition(db, task_id, task["version"], "coordinator", "approval-required",
                      {"plan_revision": task["plan_revision"]},
                      state="waiting_user", return_phase=role,
                      next_action="approve the plan with `subr approve`")
        return False, "critical plan approval required before edits"

    # Preview-time inventory may contain subscriptions for which subr has no
    # verified launch/receipt integration.  Execution reselects only from
    # launchable integrations; unsupported capacity is never silently used.
    execution_inventory = integrations.execution_inventory(inventory)
    preview = planmod.build_preview(task["request"], execution_inventory, pol)
    assignment = None
    if role == "correct":
        # corrections use the implementation assignment (same or higher effort)
        assignment = next((p for p in preview["phases"] if p["role"] == "implement"), None)
    elif role == "diagnose":
        assignment = next((p for p in preview["phases"] if p["role"] == "review"), None)
        if assignment and not assignment.get("blocker") and assignment.get("model"):
            assignment = dict(assignment, allocation="frontier")
    else:
        assignment = next((p for p in preview["phases"] if p["role"] == role), None)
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
    evidence = collect_evidence(db, root, task, role, checkout=checkout)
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
            "shell commands or a worker-reconstructed diff as a substitute:\n"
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
                      state="blocked", owner=None, return_phase=role,
                      next_action="human review required: mandatory brief context does not fit")
        return False, detail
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

    # Record the attempt BEFORE launching: a lost receipt never means lost state.
    TS.record_attempt(db, task_id, attempt_id, role, role, agent, model, evidence=base_evidence)
    state = active_state_for_role(role)
    try:
        TS.transition(db, task_id, task["version"], "coordinator", "dispatched",
                      {"attempt": attempt_id, "model": model, "agent": agent,
                       "fingerprint": cp["fingerprint"], "read_only": read_only,
                       "enforcement_mode": enforcement_mode},
                      state=state, owner=agent,
                      next_action=f"await result artifact for {attempt_id}")
    except TS.TransitionError:
        TS.finish_attempt(db, attempt_id, "dispatch-superseded")
        raise
    try:
        receipt = invoke_launcher(launcher, agent, model, prompt, checkout,
                                  attempt_id=attempt_id, read_only=read_only,
                                  supervised=supervised, artifact_path=target,
                                  evidence_dir=task_evidence_dir,
                                  instructions_path=inst_path,
                                  pin_evidence_path=pin_path,
                                  protected_paths=protected_inputs)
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
        TS.finish_attempt(db, attempt_id, "pin-unverified")
        fresh = latest_task(db, task_id)
        TS.transition(db, task_id, fresh["version"], "coordinator", "pin-unverified",
                      {"error": str(exc)}, state="deferred", owner=None,
                      return_phase=role,
                      next_action="resume when the live catalog verifies the exact pin")
        return False, f"model pin not verified: {exc}"
    except launchmod.PinMismatchError as exc:
        TS.finish_attempt(db, attempt_id, "pin-mismatch")
        fresh = latest_task(db, task_id)
        TS.transition(db, task_id, fresh["version"], "coordinator", "pin-mismatch",
                      {"error": str(exc)}, state="blocked", owner=None,
                      return_phase=role, next_action="human review required: wrong model evidence")
        return False, f"pinned model mismatch: {exc}"
    except launchmod.UnsupportedIntegration as exc:
        TS.finish_attempt(db, attempt_id, "launch-unsupported")
        fresh = latest_task(db, task_id)
        TS.transition(db, task_id, fresh["version"], "coordinator", "unsupported-integration",
                      {"error": str(exc)}, state="blocked", owner=None,
                      return_phase=role, next_action="use a supported integration or abandon")
        return False, f"unsupported integration: {exc}"
    except launchmod.LaunchError as exc:
        # LaunchError is the launcher contract for a verified pre-effect failure.
        # Since no worker can exist, the phase may be retried after the host or
        # checkout registration problem is fixed. Unexpected exceptions remain blocked.
        TS.finish_attempt(db, attempt_id, "launch-failed")
        fresh = latest_task(db, task_id)
        TS.transition(db, task_id, fresh["version"], "coordinator", "launch-failed",
                      {"error": str(exc)}, state="deferred", owner=None,
                      return_phase=role, next_action="resolve launcher error and resume")
        return False, f"launch failed: {exc}"
    except Exception as exc:
        TS.finish_attempt(db, attempt_id, "launch-failed")
        fresh = latest_task(db, task_id)
        TS.transition(db, task_id, fresh["version"], "coordinator", "launch-failed",
                      {"error": str(exc)}, state="blocked", owner=None,
                      return_phase=role,
                      next_action="human review required: unexpected launcher error")
        return False, f"launch failed: {exc}"

    patch = {"receipt": normalize_receipt(receipt)}
    if isinstance(receipt, dict) and receipt.get("recovery"):
        patch["recovery"] = receipt["recovery"]
    TS.update_attempt_evidence(db, attempt_id, patch)
    detail = f"dispatched {agent}/{model} as {attempt_id}"
    if read_only and supervised:
        detail += " (SUPERVISED read-only launch: no enforceable sandbox; watch the focused worker)"
    return True, detail

def collect_evidence(db, root, task, role, checkout=None):
    """Assemble phase evidence from prior validated artifacts in this task.
    The planner's output reaches the implementer; failures reach corrections."""
    evidence = {}
    rows = db.execute(
        "SELECT id, role, evidence FROM attempts WHERE task_id=? AND status IN ('success','failed') "
        "ORDER BY started_ts", (task["id"],)).fetchall()
    decisions, failures, check_results = [], [], []
    for row in rows:
        meta = json.loads(row["evidence"] or "{}")
        target = meta.get("artifact")
        data = read_artifact(target) if target else None
        if not data:
            continue
        if row["role"] == "plan" and data.get("summary"):
            evidence["plan"] = data["summary"]
        for d in data.get("decisions", []):
            decisions.append(str(d))
        for c in data.get("checks", []):
            check_results.append(f"{c.get('name')}: {c.get('result')}")
        if data.get("status") == "failed":
            sigs = "; ".join(f.get("summary", "") for f in data.get("failures", []) if isinstance(f, dict))
            failures.append(f"{row['role']} attempt failed: {data.get('summary', '')} {sigs}".strip())
    if decisions:
        evidence["decisions"] = "\n".join(dict.fromkeys(decisions))
    if failures:
        evidence["failures"] = "\n".join(failures)
    if check_results and role == "review":
        evidence["check_results"] = "\n".join(check_results[-10:])
    # the diff under review: coordinator-computed, never worker-supplied
    if role == "review" and checkout:
        evidence["diff"] = contexts.checkout_diff(checkout)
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
                         if isinstance(f, dict) and f.get("blocking")]

    if artifact["status"] == "failed" or failures or blocking_findings:
        if total >= corr["total_attempts_cap"]:
            return _transition_detail(db, task, "waiting_user", "correction-cap",
                                      {"total": total}, next_action="human decision required",
                                      return_phase=role)
        new_sigs = []
        for check in failures:
            sig = normalize_signature(check)
            counts[sig] = counts.get(sig, 0) + 1
            new_sigs.append(sig)
        worst = max((counts[s] for s in new_sigs), default=0)
        if role == "review" or blocking_findings:
            target_state, target_role = "correcting", "correct"
        elif worst >= corr["same_signature_limit"] and not task["post_diagnosis_used"]:
            return _transition_detail(db, task, "diagnosing", "diagnosis-needed",
                                      {"signatures": new_sigs}, phase="diagnose",
                                      next_action="frontier diagnosis", owner=None,
                                      failure_counts=json.dumps(counts),
                                      corrections_total=total + 1)
        elif task["post_diagnosis_used"] >= corr["post_diagnosis_limit"] and worst >= corr["same_signature_limit"]:
            return _transition_detail(db, task, "waiting_user", "post-diagnosis-exhausted",
                                      {"signatures": new_sigs}, failure_counts=json.dumps(counts),
                                      next_action="human decision required", return_phase=role)
        else:
            target_state, target_role = "correcting", "correct"
        return _transition_detail(db, task, target_state, "correction-needed",
                                  {"signatures": new_sigs}, phase=target_role,
                                  owner=None, next_action="dispatch correction",
                                  failure_counts=json.dumps(counts),
                                  corrections_total=total + 1)

    # success path: advance to the next phase in sequence
    if role == "diagnose":
        return _transition_detail(db, task, "correcting", "diagnosis-complete",
                                  {"summary": artifact.get("summary", "")},
                                  phase="correct", owner=None,
                                  next_action="apply diagnosed fix",
                                  post_diagnosis_used=task["post_diagnosis_used"] + 1)
    try:
        idx = seq.index(role)
    except ValueError:
        idx = -1
    nxt = seq[idx + 1] if 0 <= idx + 1 < len(seq) else None
    if role == "correct":
        # corrections go back to validation: whatever follows implement
        nxt = seq[seq.index("implement") + 1] if "implement" in seq else None
    if nxt is None or role == "review":
        return _transition_detail(db, task, "complete", "task-complete",
                                  {"summary": artifact.get("summary", "")},
                                  phase=None, owner=None, next_action="none")
    state = {"research": "researching", "plan": "planning", "implement": "implementing",
             "checks": "validating", "review": "reviewing"}.get(nxt, "planned")
    extra = {}
    if role == "plan":
        extra["plan_revision"] = (task.get("plan_revision") or 0) + 1
    return _transition_detail(db, task, state, "phase-complete",
                              {"finished": role, "next": nxt},
                              phase=nxt, owner=None, next_action=f"dispatch {nxt}", **extra)


def _transition_detail(db, task, state, kind, data, **fields):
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


def block_invalid_artifact(db, task_id, attempt_id, detail):
    """Close a malformed/inconsistent completion channel without silent retry."""
    TS.finish_attempt(db, attempt_id, "invalid-artifact")
    fresh = TS.get_task(db, task_id)
    TS.transition(db, task_id, fresh["version"], "coordinator", "invalid-artifact",
                  {"detail": detail}, state="blocked", owner=None,
                  next_action="human review required: invalid completion evidence")
    return "invalid-artifact", detail


def block_pin_failure(db, task_id, attempt_id, status, detail):
    """Close an attempt whose model evidence is contradicted or unprovable."""
    TS.finish_attempt(db, attempt_id, status)
    fresh = TS.get_task(db, task_id)
    TS.transition(db, task_id, fresh["version"], "coordinator", status,
                  {"detail": detail}, state="blocked", owner=None,
                  next_action="human review required: model evidence failed")
    return status, detail


def resume(db, task, checkout, inventory, pol, launcher, root=None, now=None,
           allow_supervised_read_only=False, recovery_launcher=None, pin_auditor=None):
    """Reconcile finished phases and dispatch the next one. Returns (action, detail)."""
    root = root or TS.orch_root()
    checkout = contexts.canonical_checkout(checkout)
    pin_auditor = pin_auditor or launchmod.audit_runtime_pin
    task_id = task["id"]
    if task["state"] in TS.TERMINAL_STATES:
        return "terminal", f"task is {task['state']}"

    row = pending_attempt(db, task_id)
    if task["state"] == "waiting_user" and task.get("return_phase") and not edits_gated(task, pol):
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
                    "result artifact exists but is not valid JSON")
            if row["status"] == "launch-ambiguous" or not evidence.get("receipt"):
                recovered, action, detail = recover_ambiguous_launch(
                    db, task, checkout, row, evidence, recovery_launcher)
                if recovered:
                    return "waiting", detail + "; no result artifact yet"
                return action, detail
            if evidence.get("receipt"):
                try:
                    pin = completion_pin_status(row, evidence, checkout, pin_auditor)
                except launchmod.PinMismatchError as exc:
                    return block_pin_failure(db, task_id, row["id"], "pin-mismatch", str(exc))
                if pin["status"] == "unsupported":
                    return block_pin_failure(db, task_id, row["id"], "pin-unverified", pin["detail"])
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
            return block_invalid_artifact(db, task_id, row["id"], "; ".join(problems))

        try:
            pin = completion_pin_status(row, evidence, checkout, pin_auditor)
        except launchmod.PinMismatchError as exc:
            return block_pin_failure(db, task_id, row["id"], "pin-mismatch", str(exc))
        if pin["status"] == "pending":
            return "waiting", "runtime model pin evidence is pending: " + pin["detail"]
        if pin["status"] != "verified":
            return block_pin_failure(db, task_id, row["id"], "pin-unverified", pin["detail"])
        audit = pin.get("audit")
        if isinstance(audit, dict):
            receipt = dict(evidence.get("receipt") or {})
            receipt["runtime_pin"] = audit
            if pin.get("catalog") and not receipt.get("model_verification"):
                receipt["model_verification"] = pin["catalog"]
            TS.update_attempt_evidence(db, row["id"], {"receipt": receipt})
            evidence["receipt"] = receipt

        cp_ok, cp_detail = verify_readonly_integrity(checkout, artifact, evidence)
        if not cp_ok:
            TS.finish_attempt(db, row["id"], "integrity-violation")
            fresh = TS.get_task(db, task_id)
            TS.transition(db, task_id, fresh["version"], "coordinator", "integrity-violation",
                          {"detail": cp_detail}, state="blocked", owner=None,
                          next_action="human review required: read-only phase modified the checkout")
            return "integrity-violation", cp_detail
        TS.finish_attempt(db, row["id"], artifact["status"])
        fresh = TS.get_task(db, task_id)
        action, detail = reconcile(db, fresh, artifact, pol)
        task = TS.get_task(db, task_id)
        if task["state"] in TS.ACTIVE_STATES and task["phase"] == "checks":
            vaction, vdetail = run_validation(
                db, task, checkout, inventory, pol, launcher, root=root,
                allow_supervised_read_only=allow_supervised_read_only)
            return action, f"{detail}; validation: {vdetail}"
        if task["state"] in TS.ACTIVE_STATES:
            ok, launch_detail = dispatch(db, task, checkout, inventory, pol, launcher, root=root,
                                         allow_supervised_read_only=allow_supervised_read_only)
            return action, f"{detail}; next dispatch: {launch_detail}"
        return action, detail

    # no pending attempt: dispatch current phase
    if task["state"] in TS.ACTIVE_STATES or task["state"] == "planned":
        ok, detail = dispatch(db, task, checkout, inventory, pol, launcher, root=root,
                              allow_supervised_read_only=allow_supervised_read_only)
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


def run_validation(db, task, checkout, inventory, pol, launcher, root=None, now=None,
                   allow_supervised_read_only=False):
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
        fresh = TS.get_task(db, task["id"])
        action, detail = reconcile(db, fresh, artifact, pol)
        after = TS.get_task(db, task["id"])
        if after["state"] in TS.ACTIVE_STATES and after["phase"] not in (None, "checks"):
            ok, launch_detail = dispatch(db, after, checkout, inventory, pol, launcher, root=root,
                                         allow_supervised_read_only=allow_supervised_read_only)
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
    fresh = TS.get_task(db, task["id"])
    action, detail = reconcile(db, fresh, artifact, pol)
    after = TS.get_task(db, task["id"])
    if after["state"] in TS.ACTIVE_STATES and after["phase"] not in (None, "checks"):
        ok, launch_detail = dispatch(db, after, checkout, inventory, pol, launcher, root=root,
                                     allow_supervised_read_only=allow_supervised_read_only)
        return action, f"{detail}; next: {launch_detail}"
    return action, detail
