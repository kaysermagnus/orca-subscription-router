"""Supervised execution: dispatch, reconciliation and correction loops.

The coordinator (this module) is the only writer of orchestrator state.
Workers are processes launched through Orca; they communicate results ONLY
through validated result artifacts. Dispatch is asynchronous: `run` launches
and returns; `resume` reconciles. Tests inject fake launchers — nothing here
launches a real agent unless wired through the CLI.
"""

import json
import os
import time
import uuid

from . import contexts, plan as planmod, taskstore as TS

RESULT_NAME = "result.json"


def new_attempt_id():
    return "att-" + uuid.uuid4().hex[:8]


def evidence_dir(root, repo_id, task_id):
    path = os.path.join(root, "repositories", repo_id, "tasks", task_id)
    os.makedirs(path, exist_ok=True)
    return path


def artifact_path(root, repo_id, task_id, attempt_id):
    return os.path.join(evidence_dir(root, repo_id, task_id), f"{attempt_id}.{RESULT_NAME}")


def normalize_signature(check):
    """Failure signature: check name + failing test/error class, never raw output."""
    test = check.get("test") or check.get("test_id") or ""
    err = check.get("error_class") or ""
    if test:
        return f"{check.get('name', '?')}:{test}"
    if err:
        return f"{check.get('name', '?')}:{err}"
    return str(check.get("name", "?"))


def run_task(db, task_text, checkout, inventory, pol, launcher, root=None, now=None):
    """Create a task and start execution. Critical levels gate on plan approval
    before any edit phase; planning may proceed. Returns (task_id, action, detail)."""
    now = time.time() if now is None else now
    root = root or TS.orch_root()
    preview = planmod.build_preview(task_text, inventory, pol)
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
    ok, detail = dispatch(db, task, checkout, inventory, pol, launcher, root=root)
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


def write_instructions(path, brief, artifact_target, role, read_only):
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


def dispatch(db, task, checkout, inventory, pol, launcher, root=None, now=None):
    """Dispatch the current phase of a task. Returns (ok, detail).
    Revalidates eligibility at dispatch time; never launches without a pinned model."""
    now = time.time() if now is None else now
    root = root or TS.orch_root()
    task_id = task["id"]
    role = task["phase"]
    if edits_gated(task, pol):
        TS.transition(db, task_id, task["version"], "coordinator", "approval-required",
                      {"plan_revision": task["plan_revision"]},
                      state="waiting_user", return_phase=role,
                      next_action="approve the plan with `subr approve`")
        return False, "critical plan approval required before edits"
    preview = planmod.build_preview(task["request"], inventory, pol)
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

    cp = contexts.checkpoint(checkout)
    attempt_id = new_attempt_id()
    target = artifact_path(root, task["repo_id"], task_id, attempt_id)
    evidence = collect_evidence(db, root, task, role)
    brief = contexts.assemble_brief(
        {"request": task["request"], "level": task.get("level"),
         "plan_revision": task.get("plan_revision", 0)},
        role, evidence, budget_tokens=pol["brief_budget_tokens"],
        model_context=None)
    if brief["overflow"]:
        return False, "mandatory brief context exceeds model capacity; reselection required"
    read_only = role in ("research", "review")
    inst_path = os.path.join(evidence_dir(root, task["repo_id"], task_id),
                             f"{attempt_id}.instructions.md")
    prompt = write_instructions(inst_path, brief["text"], target, role, read_only)

    # record the attempt BEFORE launching: a lost receipt never means lost state
    TS.record_attempt(db, task_id, attempt_id, role, role,
                      assignment["agent"], assignment["model"])
    state = {"research": "researching", "plan": "planning", "implement": "implementing",
             "correct": "correcting", "diagnose": "diagnosing", "review": "reviewing"}.get(role, role)
    TS.transition(db, task_id, task["version"], "coordinator", "dispatched",
                  {"attempt": attempt_id, "model": assignment["model"],
                   "agent": assignment["agent"], "fingerprint": cp["fingerprint"]},
                  state=state, owner=assignment["agent"],
                  next_action=f"await result artifact for {attempt_id}")
    try:
        receipt = launcher(assignment["agent"], assignment["model"], prompt, checkout)
    except Exception as exc:
        TS.finish_attempt(db, attempt_id, "launch-failed")
        TS.transition(db, task_id, task["version"] + 1, "coordinator", "launch-failed",
                      {"error": str(exc)}, state="blocked", owner=None,
                      return_phase=role, next_action="resolve launcher error and resume")
        return False, f"launch failed: {exc}"
    db.execute("UPDATE attempts SET evidence=? WHERE id=?",
               (json.dumps({"receipt": str(receipt)[:500], "artifact": target,
                            "fingerprint": cp["fingerprint"], "head": cp["head"]}), attempt_id))
    db.commit()
    return True, f"dispatched {assignment['agent']}/{assignment['model']} as {attempt_id}"


def collect_evidence(db, root, task, role):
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
    if role == "review":
        evidence["diff"] = "(reviewer reads the actual diff from the checkout directly)"
    return evidence


# --- reconciliation --------------------------------------------------------------

def read_artifact(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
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


def resume(db, task, checkout, inventory, pol, launcher, root=None, now=None):
    """Reconcile finished phases and dispatch the next one. Returns (action, detail)."""
    root = root or TS.orch_root()
    task_id = task["id"]
    if task["state"] in TS.TERMINAL_STATES:
        return "terminal", f"task is {task['state']}"
    if task["state"] == "waiting_user" and task.get("return_phase") and not edits_gated(task, pol):
        # the user resolved the wait (e.g. approved the plan): reactivate
        back = task["return_phase"]
        state = {"implement": "implementing", "correct": "correcting",
                 "research": "researching", "plan": "planning",
                 "diagnose": "diagnosing"}.get(back, "planned")
        TS.transition(db, task["id"], task["version"], "coordinator", "resumed-from-wait",
                      {"return_phase": back}, state=state, phase=back, return_phase=None,
                      next_action=f"dispatch {back}")
        task = TS.get_task(db, task["id"])
    elif task["state"] in ("waiting_user", "blocked", "deferred"):
        return "held", f"task is {task['state']}: {task['next_action']}"

    # is there a pending attempt with an artifact?
    row = db.execute(
        "SELECT id, evidence FROM attempts WHERE task_id=? AND status='dispatched' "
        "ORDER BY started_ts DESC LIMIT 1", (task_id,)).fetchone()
    if row:
        evidence = json.loads(row["evidence"] or "{}")
        target = evidence.get("artifact")
        artifact = read_artifact(target) if target else None
        if artifact is None:
            return "waiting", f"no result artifact yet for {row['id']}"
        problems = contexts.validate_result_artifact(artifact, task_id, row["id"])
        if problems:
            TS.finish_attempt(db, row["id"], "invalid-artifact")
            return "invalid-artifact", "; ".join(problems)
        cp_ok, cp_detail = verify_readonly_integrity(checkout, artifact, evidence)
        if not cp_ok:
            TS.finish_attempt(db, row["id"], "integrity-violation")
            TS.transition(db, task_id, task["version"], "coordinator", "integrity-violation",
                          {"detail": cp_detail}, state="blocked", owner=None,
                          next_action="human review required: read-only phase modified the checkout")
            return "integrity-violation", cp_detail
        TS.finish_attempt(db, row["id"], artifact["status"])
        fresh = TS.get_task(db, task_id)
        action, detail = reconcile(db, fresh, artifact, pol)
        task = TS.get_task(db, task_id)
        if task["state"] in TS.ACTIVE_STATES and task["phase"] == "checks":
            vaction, vdetail = run_validation(db, task, checkout, inventory, pol, launcher, root=root)
            return action, f"{detail}; validation: {vdetail}"
        if task["state"] in TS.ACTIVE_STATES:
            ok, launch_detail = dispatch(db, task, checkout, inventory, pol, launcher, root=root)
            return action, f"{detail}; next dispatch: {launch_detail}"
        return action, detail
    # no pending attempt: dispatch current phase
    if task["state"] in TS.ACTIVE_STATES or task["state"] == "planned":
        ok, detail = dispatch(db, task, checkout, inventory, pol, launcher, root=root)
        return "dispatched" if ok else "deferred", detail
    return "noop", task["state"]


def verify_readonly_integrity(checkout, artifact, dispatch_evidence):
    """Read-only phases must leave the tree untouched. The reference fingerprint
    is the one the coordinator recorded at dispatch — never worker-supplied data."""
    if artifact.get("role") not in ("research", "review"):
        return True, "mutable phase"
    expected = (dispatch_evidence or {}).get("fingerprint")
    if not expected:
        return True, "no dispatch fingerprint recorded"
    try:
        cp = contexts.checkpoint(checkout)
    except RuntimeError as exc:
        return False, str(exc)
    if cp["fingerprint"] != expected:
        return False, "read-only phase modified the checkout"
    return True, "unchanged"


def run_validation(db, task, checkout, inventory, pol, launcher, root=None, now=None):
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
            ok, launch_detail = dispatch(db, after, checkout, inventory, pol, launcher, root=root)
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
        ok, launch_detail = dispatch(db, after, checkout, inventory, pol, launcher, root=root)
        return action, f"{detail}; next: {launch_detail}"
    return action, detail
