"""State machine tests for supervised execution. Fake launchers only —
these tests never launch a real agent."""
import hashlib
import json
import math
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from subr import capacity as CAP
from subr import cli as climod
from subr import execute as EX
from subr import inventory as invmod
from subr import launch as launchmod
from subr import policy as P
from subr import taskstore as TS
from subr import terminal as TM
from tests.test_plan import frontier, full_inventory, swe




def fake_capacity_probe(groups=None, timeout=10):
    """Deterministic fresh shared-group evidence for execution tests."""
    group_fractions = groups or {"Gemini Models": 0.9, "Claude and GPT models": 0.9}

    def probe(timeout=timeout):
        return {
            "integration": "antigravity", "probe_ts": time.time(),
            "groups": {
                name: {
                    "5h": {"remaining_fraction": fraction, "reset_ts": None},
                    "weekly": {"remaining_fraction": fraction, "reset_ts": None},
                } for name, fraction in group_fractions.items()
            },
            "models": {"gemini-4-neon": "Gemini Models",
                       "claude-opus-5-5": "Claude and GPT models"},
            "catalog_models": {"gemini-4-neon": "Gemini Neon",
                               "claude-opus-5-5": "Claude Opus 5.5"},
            "unmapped_models": {}, "group_labels": {}, "problems": [],
        }
    return probe


def capacity_kwargs():
    return {"capacity_probe": fake_capacity_probe(),
            "quota_probe_cache": CAP.QuotaProbeCache()}



def supervised_run(db, task_text, checkout, inventory, pol, launcher, **extra):
    kwargs = {**capacity_kwargs(), **extra}
    return EX.run_task(db, task_text, checkout, inventory, pol, launcher,
                       allow_supervised_read_only=True, **kwargs)


def supervised_resume(db, task, checkout, inventory, pol, launcher, **extra):
    kwargs = {**capacity_kwargs(), **extra}
    return EX.resume(db, task, checkout, inventory, pol, launcher,
                     allow_supervised_read_only=True, **kwargs)


def git_repo():
    path = tempfile.mkdtemp()
    subprocess.run(["git", "init", "-q", path], check=True)
    subprocess.run(["git", "-C", path, "config", "user.email", "t@t"], check=True)
    subprocess.run(["git", "-C", path, "config", "user.name", "t"], check=True)
    with open(os.path.join(path, "a.py"), "w") as f:
        f.write("x = 1\n")
    subprocess.run(["git", "-C", path, "add", "."], check=True)
    subprocess.run(["git", "-C", path, "commit", "-qm", "init"], check=True)
    return path


def fake_verified_receipt(agent, model, handle, checkout=None, evidence_dir=None, attempt=None):
    """Launcher-seam attestation shaped like the real coordinator receipt."""
    verification = {"method": "fake-catalog", "model": model}
    pin = model
    if agent == "antigravity":
        pin = model if model.startswith("gemini-pro-orchestrator") else model + "-high"
        verification["cli_model"] = pin
        stream = os.path.join(evidence_dir or "/fake-evidence",
                              f"{attempt or 'fake'}.agy-stream.jsonl")
        runtime = {"method": "agy-stream-json-init", "status": "verified",
                   "pin": pin, "observed_model": pin, "stream_log": stream,
                   "cwd": checkout or "/fake-checkout", "conversation_id": "fake-conversation"}
    else:
        runtime = {"method": "devin-session-db", "status": "verified",
                   "pin": pin, "observed_model": pin, "session_id": "fake-session",
                   "working_directory": checkout or "/fake-checkout", "timestamp": 1}
    return {
        "format": "fake",
        "handle": handle,
        "model_verification": verification,
        "runtime_pin": runtime,
    }


class ExecCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._old = os.environ.get("SUBR_HOME")
        os.environ["SUBR_HOME"] = self.tmp
        self.db = TS.connect()
        self.checkout = git_repo()
        self.inv = full_inventory()
        self.pol = P.load_policy({"orchestration": {}})
        self.launched = []
        self._sandbox_patch = patch(
            "subr.integrations.write_sandbox_available", return_value=True)
        self._sandbox_patch.start()

    def tearDown(self):
        self._sandbox_patch.stop()
        self.db.close()
        if self._old is None:
            os.environ.pop("SUBR_HOME", None)
        else:
            os.environ["SUBR_HOME"] = self._old

    def launcher(self, agent, model, prompt, cwd, **kwargs):
        self.launched.append({"agent": agent, "model": model, "prompt": prompt,
                              "cwd": cwd, "metadata": kwargs})
        pin_path = kwargs.get("pin_evidence_path")
        if pin_path:
            verification = {"method": "fake-catalog", "model": model}
            if agent == "antigravity":
                verification["cli_model"] = (model if model.startswith("gemini-pro-orchestrator")
                                             else model + "-high")
            os.makedirs(os.path.dirname(pin_path), exist_ok=True)
            with open(pin_path, "x") as f:
                json.dump({"schema": 1, "agent": agent, "model": model,
                           "attempt_id": kwargs.get("attempt_id"),
                           "checkout": os.path.realpath(cwd),
                           "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
                           "verification": verification}, f)
        receipt = fake_verified_receipt(agent, model, f"receipt-{len(self.launched)}",
                                        checkout=cwd, evidence_dir=kwargs.get("evidence_dir"),
                                        attempt=kwargs.get("attempt_id"))
        admission = kwargs.get("capacity_admission")
        if admission:
            receipt["capacity_admission"] = {
                "id": admission["id"], "lineage_id": admission["lineage_id"],
                "version": admission["version"], "probe_ts": admission["probe_ts"],
                "integration": admission["integration"], "quota_group": admission["quota_group"],
                "instruction_fingerprint": admission["instruction_fingerprint"],
            }
        return receipt

    def artifact(self, task, role, status="success", checks=None, findings=None, summary="done"):
        """Write a result artifact for the task's pending attempt."""
        row = self.db.execute(
            "SELECT id, evidence FROM attempts WHERE task_id=? AND status='dispatched' "
            "ORDER BY started_ts DESC LIMIT 1", (task["id"],)).fetchone()
        evidence = json.loads(row["evidence"])
        data = {"schema_version": 1, "task_id": task["id"], "attempt_id": row["id"],
                "phase": task["phase"], "role": role, "status": status, "summary": summary,
                "decisions": [], "checks": checks or [], "failures": [], "findings": findings or []}
        if role == "review":
            # the ws6 coverage contract: an honest manifest scoped to whatever
            # the dispatch bound — fake workers review exactly the scope files
            scope_ev = evidence.get("review_scope") or {}
            scope_files = scope_ev.get("review_files") or []
            data["coverage"] = {"files": sorted(scope_files), "excluded": [],
                                "limitations": "test fixture coverage"}
        with open(evidence["artifact"], "w") as f:
            json.dump(data, f)

    def start(self, task_text="implement a small feature", level_task=None):
        tid, action, detail = supervised_run(self.db, task_text, self.checkout,
                                          self.inv, self.pol, self.launcher)
        return tid, action, detail


class TestCapacityAdmissionDispatch(ExecCase):
    def reach_plan(self, task_text="refactor reporting across services"):
        tid, action, detail = self.start(task_text)
        self.assertEqual(action, "dispatched", detail)
        task = TS.get_task(self.db, tid)
        self.artifact(task, "research")
        supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        return tid

    def admissions(self):
        rows = self.db.execute(
            "SELECT * FROM capacity_admissions ORDER BY created_ts, version").fetchall()
        return [dict(row) for row in rows]

    def plan_admission_context_tokens(self, seed_lesson=True, squeeze_budget=None):
        """Drive to the plan dispatch and return (final context_tokens, recall meta,
        captured history text). The fixture's mandatory plan content is ~17 tokens
        while the seeded history section is ~90, so a budget between them drops
        history without blocking dispatch."""
        from unittest.mock import patch as _patch
        from subr import contexts as CTX
        from subr import memory as MEM
        if seed_lesson:
            repo = TS.resolve_repo(self.db, self.checkout)
            MEM.record_lesson(self.db, "repository", repo, "fix",
                "refactor reporting services verified lesson about reporting refactor work",
                evidence_ref="attempt:seed-cost", actor="test")
        if squeeze_budget is not None:
            self.pol["brief_budget_tokens"] = squeeze_budget
        caps = []
        real = CTX.assemble_brief
        def spy(task, role, evidence=None, **kw):
            out = real(task, role, evidence, **kw)
            caps.append({"role": role, "evidence": dict(evidence or {}), "brief": out})
            return out
        with _patch.object(CTX, "assemble_brief", spy):
            tid = self.reach_plan()
        final = self.db.execute(
            "SELECT * FROM capacity_admissions WHERE status='final'").fetchone()
        self.assertIsNotNone(final, "premise: the plan dispatch produced a final admission")
        ce = json.loads(final["cost_estimate"])
        ev_rows = self.db.execute(
            "SELECT evidence FROM attempts WHERE task_id=? ORDER BY started_ts", (tid,)).fetchall()
        recall = None
        for r in ev_rows:
            recall = json.loads(r["evidence"]).get("recall") or recall
        history_text = next((c["evidence"]["history"] for c in caps
                             if c["role"] == "plan" and "history" in c["evidence"]), None)
        return ce.get("context_tokens"), recall, history_text, tid

    def test_budget_dropped_history_is_not_charged_to_capacity(self):
        """Issue #32 gap 3: when the brief budget drops the history section the
        worker never receives it, so capacity must not charge its tokens. The
        invariant is exact: the context-token delta between the ample and the
        squeezed run equals the history text cost — never zero, never fuzzy."""
        ample_ctx, recall_ample, history_text, _ = self.plan_admission_context_tokens()
        self.assertIsNotNone(history_text, "premise: the seeded lesson reaches plan evidence when budget is ample")
        self.assertTrue((recall_ample or {}).get("brief_section_included"),
                        "premise: ample budget carries the history section")

        # the squeezed run needs a fresh harness — layering a second setUp onto
        # this instance would double-start the sandbox patch and leak the first
        # (the exact teardown-sabotage pattern the ws5 review chain flagged)
        other = TestCapacityAdmissionDispatch(methodName="run")
        other.setUp()
        try:
            squeezed_ctx, recall_sq, history_sq, _ = other.plan_admission_context_tokens(squeeze_budget=50)
        finally:
            other.tearDown()
        self.assertIsNotNone(recall_sq, "premise: recall evidence exists in the squeezed run")
        self.assertTrue(recall_sq.get("brief_omitted"),
                        "premise: the squeeze actually drops the history section — "
                        "otherwise this test compares nothing")
        self.assertFalse(recall_sq.get("brief_section_included"))
        from subr import contexts as CTX
        expected_delta = CTX.estimate_tokens(history_text)
        self.assertGreater(expected_delta, 0)
        self.assertEqual(ample_ctx - squeezed_ctx, expected_delta,
                         "dropped history must cost exactly nothing — the worker never "
                         "receives it; before the fix the squeezed run charged the full "
                         "section anyway (the gap-3 overcharge)")
        self.assertEqual(squeezed_ctx, 0,
                         "with history the only context evidence, honest accounting is zero")

    def test_frontier_dispatch_supersedes_provisional_and_binds_final_to_launch(self):
        tid = self.reach_plan()
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "planning")
        admissions = self.admissions()
        self.assertEqual(len(admissions), 2)
        statuses = {row["id"]: row["status"] for row in self.db.execute(
            "SELECT id,status FROM capacity_admissions").fetchall()}
        self.assertEqual(list(statuses.values()).count("final"), 1)
        self.assertIn("superseded", statuses.values())
        final = self.db.execute(
            "SELECT * FROM capacity_admissions WHERE status='final'").fetchone()
        self.assertEqual(final["version"], 2)
        launch = self.launched[-1]
        bound = launch["metadata"]["capacity_admission"]
        self.assertEqual(bound["id"], final["id"])
        self.assertEqual(bound["attempt_id"], launch["metadata"]["attempt_id"])
        self.assertEqual(bound["instruction_fingerprint"],
                         hashlib.sha256(launch["prompt"].encode()).hexdigest())
        reservations = self.db.execute(
            "SELECT * FROM capacity_reservations WHERE admission_id=?",
            (final["id"],)).fetchall()
        self.assertEqual(len(reservations), 2)

    def test_fresh_insufficient_shared_capacity_defers_before_launch(self):
        probe = fake_capacity_probe({"Gemini Models": 0.10, "Claude and GPT models": 0.10})
        tid, action, detail = self.start("refactor reporting across services")
        task = TS.get_task(self.db, tid)
        self.artifact(task, "research")
        supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher,
                          capacity_probe=probe)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "deferred")
        self.assertIn("capacity", task["next_action"])
        self.assertEqual(len(self.launched), 1)  # only the research SWE worker launched
        self.assertEqual(self.db.execute(
            "SELECT COUNT(*) c FROM capacity_reservations").fetchone()["c"], 0)

    def test_capacity_reselects_a_verifiable_model_in_a_different_shared_group(self):
        probe = fake_capacity_probe({"Gemini Models": 0.9, "Claude and GPT models": 0.01})
        tid, action, detail = self.start("refactor reporting across services")
        task = TS.get_task(self.db, tid)
        self.artifact(task, "research")
        supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher,
                          capacity_probe=probe)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "planning")
        self.assertEqual(self.launched[-1]["model"], "gemini-4-neon")
        final = self.db.execute(
            "SELECT * FROM capacity_admissions WHERE status='final'").fetchone()
        self.assertEqual(final["model"], "gemini-4-neon")
        self.assertEqual(final["quota_group"], "Gemini Models")
        attempts = self.db.execute(
            "SELECT status FROM attempts WHERE task_id=? ORDER BY started_ts", (tid,)).fetchall()
        self.assertIn("capacity-superseded", [row["status"] for row in attempts])

    def test_large_noncritical_opt_in_capacity_requires_exact_phase_approval(self):
        pol = P.load_policy({"orchestration": {"capacity": {
            "cost_class_thresholds": {"medium": 100, "large": 500},
            "unknown_conversion_fractions": {"5h": 0.01, "weekly": 0.01},
        }}})
        probe = fake_capacity_probe({"Gemini Models": 0.03, "Claude and GPT models": 0.03})
        tid, action, detail = supervised_run(
            self.db, "refactor reporting across services", self.checkout,
            self.inv, pol, self.launcher, capacity_probe=probe)
        task = TS.get_task(self.db, tid)
        self.artifact(task, "research")
        supervised_resume(self.db, task, self.checkout, self.inv, pol, self.launcher,
                          capacity_probe=probe)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "waiting_user")
        self.assertIn("capacity", task["next_action"])
        required = self.db.execute(
            "SELECT * FROM events WHERE task_id=? AND kind='capacity-approval-required'",
            (tid,)).fetchone()
        self.assertIsNotNone(required)

        # An unapproved resume must not silently reinterpret the opt-in band.
        action, detail = supervised_resume(self.db, task, self.checkout, self.inv, pol,
                                           self.launcher, capacity_probe=probe)
        self.assertEqual(action, "held")
        self.assertEqual(len(self.launched), 1)

        stdout = StringIO()
        with redirect_stdout(stdout):
            rc = climod._task_action(SimpleNamespace(id=tid), "approve")
        self.assertEqual(rc, 0)
        self.assertIn("exact capacity cost approved", stdout.getvalue())
        task = TS.get_task(self.db, tid)
        action, detail = supervised_resume(self.db, task, self.checkout, self.inv, pol,
                                           self.launcher, capacity_probe=probe)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "planning", detail)
        self.assertEqual(len(self.launched), 2)
        approval = self.db.execute(
            "SELECT data FROM events WHERE task_id=? AND kind='capacity-approved'",
            (tid,)).fetchone()
        self.assertIsNotNone(approval)
        final = self.db.execute(
            "SELECT * FROM capacity_admissions WHERE status='final'").fetchone()
        self.assertIsNotNone(final)

    def opt_in_inventory(self):
        inv = []
        for m in full_inventory():
            m = dict(m)
            if m.get("tier") == "frontier" and m.get("sub") == "antigravity":
                m["frontier_fraction"] = 0.03
            inv.append(m)
        return inv

    def opt_in_pol(self):
        return P.load_policy({"orchestration": {"capacity": {
            "cost_class_thresholds": {"medium": 100, "large": 500},
            "unknown_conversion_fractions": {"5h": 0.01, "weekly": 0.01},
        }}})

    def test_opt_in_approval_reachable_when_inventory_reports_opt_in_band(self):
        """Regression: inventory itself in the opt-in band must reach the
        capacity approval gate instead of deferring in the preview."""
        pol = self.opt_in_pol()
        inv = self.opt_in_inventory()
        probe = fake_capacity_probe({"Gemini Models": 0.03, "Claude and GPT models": 0.03})
        tid, action, detail = supervised_run(
            self.db, "refactor reporting across services", self.checkout,
            inv, pol, self.launcher, capacity_probe=probe)
        task = TS.get_task(self.db, tid)
        self.artifact(task, "research")
        supervised_resume(self.db, task, self.checkout, inv, pol, self.launcher,
                          capacity_probe=probe)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "waiting_user",
                         f"opt-in band must await approval, not defer: {task['state']} "
                         f"{task['next_action']}")
        self.assertIn("capacity", task["next_action"])
        stdout = StringIO()
        with redirect_stdout(stdout):
            rc = climod._task_action(SimpleNamespace(id=tid), "approve")
        self.assertEqual(rc, 0)
        task = TS.get_task(self.db, tid)
        action, detail = supervised_resume(self.db, task, self.checkout, inv, pol,
                                           self.launcher, capacity_probe=probe)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "planning",
                         f"approved opt-in phase must launch: {task['state']} {detail}")
        self.assertEqual(len(self.launched), 2)

    def test_opt_in_approval_is_single_use(self):
        """Regression: one approval authorizes exactly one finalized admission;
        a failed approved attempt needs fresh approval for retry."""
        pol = self.opt_in_pol()
        inv = self.opt_in_inventory()
        probe = fake_capacity_probe({"Gemini Models": 0.03, "Claude and GPT models": 0.03})
        tid, action, detail = supervised_run(
            self.db, "refactor reporting across services", self.checkout,
            inv, pol, self.launcher, capacity_probe=probe)
        task = TS.get_task(self.db, tid)
        self.artifact(task, "research")
        supervised_resume(self.db, task, self.checkout, inv, pol, self.launcher,
                          capacity_probe=probe)
        stdout = StringIO()
        with redirect_stdout(stdout):
            climod._task_action(SimpleNamespace(id=tid), "approve")
        task = TS.get_task(self.db, tid)
        supervised_resume(self.db, task, self.checkout, inv, pol, self.launcher,
                          capacity_probe=probe)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "planning")
        self.assertEqual(len(self.launched), 2)
        consumed = self.db.execute(
            "SELECT data FROM events WHERE task_id=? AND kind='capacity-approval-consumed'",
            (tid,)).fetchone()
        self.assertIsNotNone(consumed)
        cdata = json.loads(consumed["data"])
        approval_event = self.db.execute(
            "SELECT data FROM events WHERE task_id=? AND kind='capacity-approved'",
            (tid,)).fetchone()
        adata = json.loads(approval_event["data"])
        candidate = {"sub": adata["agent"], "model": adata["model"]}
        # The consumed approval no longer matches, even for identical parameters.
        self.assertIsNone(EX.capacity_approval_match(
            self.db, tid, adata["role"], adata["capacity_cost_fingerprint"],
            candidate, adata["quota_group"]))
        # End-to-end proof through a real same-phase redispatch: rewind the
        # approved attempt into a verified pre-effect failure (zero usage,
        # reservations released, phase deferred), then retry. The exact same
        # plan phase with the exact same fingerprint must re-enter the approval
        # gate instead of launching on the consumed approval.
        metered_before = len([l for l in self.launched if l["agent"] == "antigravity"])
        row = self.db.execute(
            "SELECT id FROM attempts WHERE task_id=? AND role='plan' AND status='dispatched'",
            (tid,)).fetchone()
        EX.finish_terminal_attempt(self.db, row["id"], "launch-failed", zero_usage=True,
                                   proof=EX.zero_usage_proof("launcher-pre-effect",
                                                             launchmod.LaunchError("simulated")))
        fresh = TS.get_task(self.db, tid)
        TS.transition(self.db, tid, fresh["version"], "coordinator", "launch-failed",
                      {"error": "simulated"}, state="deferred", owner=None,
                      return_phase="plan", next_action="resolve launcher error and resume")
        task = TS.get_task(self.db, tid)
        action, detail = supervised_resume(self.db, task, self.checkout, inv, pol,
                                           self.launcher, capacity_probe=probe)
        task = TS.get_task(self.db, tid)
        metered = [l for l in self.launched if l["agent"] == "antigravity"]
        self.assertEqual(len(metered), metered_before,
                         "no metered relaunch may reuse the consumed approval")
        self.assertEqual(task["state"], "waiting_user",
                         f"exact same phase must re-await approval: {task['state']} / "
                         f"{task['next_action']}")
        self.assertIn("capacity", task["next_action"])

    def test_capacity_approval_match_rejects_fingerprint_mismatch(self):
        pol = self.opt_in_pol()
        inv = self.opt_in_inventory()
        probe = fake_capacity_probe({"Gemini Models": 0.03, "Claude and GPT models": 0.03})
        tid, action, detail = supervised_run(
            self.db, "refactor reporting across services", self.checkout,
            inv, pol, self.launcher, capacity_probe=probe)
        task = TS.get_task(self.db, tid)
        self.artifact(task, "research")
        supervised_resume(self.db, task, self.checkout, inv, pol, self.launcher,
                          capacity_probe=probe)
        stdout = StringIO()
        with redirect_stdout(stdout):
            climod._task_action(SimpleNamespace(id=tid), "approve")
        approval = self.db.execute(
            "SELECT data FROM events WHERE task_id=? AND kind='capacity-approved'",
            (tid,)).fetchone()
        data = json.loads(approval["data"])
        fp = data["capacity_cost_fingerprint"]
        candidate = {"sub": data["agent"], "model": data["model"]}
        group = data["quota_group"]
        self.assertIsNotNone(EX.capacity_approval_match(
            self.db, tid, data["role"], fp, candidate, group))
        self.assertIsNone(EX.capacity_approval_match(
            self.db, tid, data["role"], fp + "ff", candidate, group))
        self.assertIsNone(EX.capacity_approval_match(
            self.db, tid, "review", fp, candidate, group))
        other = "Gemini Models" if group != "Gemini Models" else "Claude and GPT models"
        self.assertIsNone(EX.capacity_approval_match(
            self.db, tid, data["role"], fp, candidate, other))

    def test_large_noncritical_unknown_conversion_defers(self):
        """Regression: large noncritical work with unknown conversion and no
        bounded estimate defers even at high headroom; it never silently
        launches and never waits for an approval that cannot authorize it."""
        pol = P.load_policy({"orchestration": {"capacity": {
            "cost_class_thresholds": {"medium": 100, "large": 500},
        }}})
        probe = fake_capacity_probe({"Gemini Models": 0.9, "Claude and GPT models": 0.9})
        tid, action, detail = supervised_run(
            self.db, "refactor reporting across services", self.checkout,
            self.inv, pol, self.launcher, capacity_probe=probe)
        task = TS.get_task(self.db, tid)
        self.artifact(task, "research")
        supervised_resume(self.db, task, self.checkout, self.inv, pol, self.launcher,
                          capacity_probe=probe)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "deferred",
                         f"large unknown-conversion work must defer: {task['state']}")
        self.assertIn("capacity", task["next_action"])
        self.assertEqual(len(self.launched), 1)
        self.assertEqual(self.db.execute(
            "SELECT COUNT(*) c FROM capacity_reservations").fetchone()["c"], 0)

    def test_malformed_consumption_event_fails_closed(self):
        """Regression: an unreadable capacity-approval-consumed row must not
        silently reactivate a consumed approval."""
        pol = self.opt_in_pol()
        inv = self.opt_in_inventory()
        probe = fake_capacity_probe({"Gemini Models": 0.03, "Claude and GPT models": 0.03})
        tid, action, detail = supervised_run(
            self.db, "refactor reporting across services", self.checkout,
            inv, pol, self.launcher, capacity_probe=probe)
        task = TS.get_task(self.db, tid)
        self.artifact(task, "research")
        supervised_resume(self.db, task, self.checkout, inv, pol, self.launcher,
                          capacity_probe=probe)
        stdout = StringIO()
        with redirect_stdout(stdout):
            climod._task_action(SimpleNamespace(id=tid), "approve")
        approval = self.db.execute(
            "SELECT id, data FROM events WHERE task_id=? AND kind='capacity-approved'",
            (tid,)).fetchone()
        data = json.loads(approval["data"])
        candidate = {"sub": data["agent"], "model": data["model"]}
        fp = data["capacity_cost_fingerprint"]
        group = data["quota_group"]
        self.assertIsNotNone(EX.capacity_approval_match(self.db, tid, "plan", fp, candidate, group))
        # Corrupt consumption evidence: not valid JSON at all.
        self.db.execute(
            "INSERT INTO events (task_id, ts, kind, actor, data) VALUES (?,?,?,?,?)",
            (tid, time.time(), "capacity-approval-consumed", "coordinator", "{not json"))
        self.db.commit()
        self.assertIsNone(EX.capacity_approval_match(self.db, tid, "plan", fp, candidate, group))
        # Non-dict JSON consumption evidence fails equally closed — exercised
        # independently by removing the decode-error row first, so the loop
        # actually reaches the non-dict row.
        self.db.execute(
            "DELETE FROM events WHERE task_id=? AND kind='capacity-approval-consumed'", (tid,))
        self.db.commit()
        self.assertIsNotNone(EX.capacity_approval_match(self.db, tid, "plan", fp, candidate, group),
                             "control: with consumption rows gone the approval matches again")
        self.db.execute(
            "INSERT INTO events (task_id, ts, kind, actor, data) VALUES (?,?,?,?,?)",
            (tid, time.time(), "capacity-approval-consumed", "coordinator", "[1,2]"))
        self.db.commit()
        self.assertIsNone(EX.capacity_approval_match(self.db, tid, "plan", fp, candidate, group))

    def test_planner_family_survives_catalog_churn(self):
        """Regression: family independence is resolved from durable evidence, so
        a planner model leaving the live catalog cannot weaken the exclusion."""
        tid, action, detail = self.start("production payment authorization migration")
        task = TS.get_task(self.db, tid)
        self.artifact(task, "research")
        supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "planning")
        self.artifact(task, "plan")
        supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        plan_row = self.db.execute(
            "SELECT agent, model FROM attempts WHERE task_id=? AND role='plan'",
            (tid,)).fetchone()
        # Drop the planner's model from the live catalog entirely.
        inv = [m for m in full_inventory()
               if not (m.get("sub") == plan_row["agent"] and m.get("model") == plan_row["model"])]
        family, found = EX.planner_family_for_task(self.db, tid, inv)
        self.assertTrue(found)
        self.assertIsNotNone(family, "durable capacity/pin evidence must survive catalog churn")
        # And the candidates for an independent review still exclude that family.
        task = TS.get_task(self.db, tid)
        assignment = {"agent": "antigravity", "model": "gemini-4-neon", "allocation": "frontier"}
        candidates = EX.capacity_candidates(self.db, task, "review", assignment, inv, self.pol)
        self.assertTrue(candidates)
        planner = next(m for m in full_inventory()
                       if m.get("sub") == plan_row["agent"] and m.get("model") == plan_row["model"])
        self.assertNotIn(planner.get("family"),
                         {c.get("family") for c in candidates})

    def test_undeterminable_planner_family_fails_closed(self):
        """Regression: when independence is required but no durable family
        evidence exists, reselection fails closed instead of weakening."""
        repo = TS.resolve_repo(self.db, self.checkout)
        tid = TS.create_task(self.db, repo, "production payment authorization migration")
        # A worker-carrying plan attempt exists but carries no durable family evidence at all.
        TS.record_attempt(self.db, tid, "att-bare-plan", "plan", "plan",
                          "antigravity", "claude-opus-5-5")
        self.db.execute("UPDATE attempts SET status='failed' WHERE id='att-bare-plan'")
        inv = [m for m in full_inventory() if m.get("model") != "claude-opus-5-5"]
        task = dict(TS.get_task(self.db, tid), level="critical")
        assignment = {"agent": "antigravity", "model": "gemini-4-neon", "allocation": "frontier"}
        candidates = EX.capacity_candidates(self.db, task, "review", assignment, inv, self.pol)
        self.assertEqual(candidates, [])

    def test_intervening_admission_invalidates_approval_in_any_band(self):
        """Regression: an approval is single-expenditure even when the first
        launch after it ran in a recovered green band and never wrote an
        opt-in consumption event."""
        pol = self.opt_in_pol()
        inv = self.opt_in_inventory()
        probe = fake_capacity_probe({"Gemini Models": 0.03, "Claude and GPT models": 0.03})
        tid, action, detail = supervised_run(
            self.db, "refactor reporting across services", self.checkout,
            inv, pol, self.launcher, capacity_probe=probe)
        task = TS.get_task(self.db, tid)
        self.artifact(task, "research")
        supervised_resume(self.db, task, self.checkout, inv, pol, self.launcher,
                          capacity_probe=probe)
        stdout = StringIO()
        with redirect_stdout(stdout):
            climod._task_action(SimpleNamespace(id=tid), "approve")
        approval = self.db.execute(
            "SELECT data FROM events WHERE task_id=? AND kind='capacity-approved'",
            (tid,)).fetchone()
        data = json.loads(approval["data"])
        candidate = {"sub": data["agent"], "model": data["model"]}
        fp = data["capacity_cost_fingerprint"]
        group = data["quota_group"]
        self.assertIsNotNone(EX.capacity_approval_match(self.db, tid, "plan", fp, candidate, group))
        # Simulate the approved phase having finalized an admission after the
        # approval (e.g. the band recovered and no opt-in consumption was ever
        # written): reservations exist for this task/role post-approval.
        row = self.db.execute(
            "SELECT id FROM attempts WHERE task_id=? AND role='plan' LIMIT 1", (tid,)).fetchone()
        if row is None:
            TS.record_attempt(self.db, tid, "att-sim-plan", "plan", "plan",
                              data["agent"], data["model"])
        attempt_id = row["id"] if row else "att-sim-plan"
        admission = {
            "id": "adm-intervening", "lineage_id": "adl-intervening", "version": 1,
            "task_id": tid, "attempt_id": attempt_id, "role": "plan",
            "agent": data["agent"], "model": data["model"], "family": "google",
            "integration": "antigravity", "quota_group": group,
            "windows": {"5h": {"remaining_fraction": 0.9, "reset_ts": None},
                        "weekly": {"remaining_fraction": 0.9, "reset_ts": None}},
            "probe_ts": time.time(),
            "cost_estimate": CAP.estimate_cost("x", {}, "review", pol["capacity"],
                                               integration="antigravity", quota_group=group,
                                               windows=["5h", "weekly"]),
            "alternatives": [], "blockers": [],
            "instruction_fingerprint": hashlib.sha256(b"x").hexdigest(), "status": "final",
        }
        CAP.finalize_admission(self.db, admission)
        self.assertIsNone(EX.capacity_approval_match(self.db, tid, "plan", fp, candidate, group),
                          "a post-approval finalized admission must invalidate the approval")

    def test_planner_family_prefers_succeeded_attempt(self):
        """Regression: the independence family comes from the successful
        planner, not a later failed or struggling plan attempt."""
        repo = TS.resolve_repo(self.db, self.checkout)
        tid = TS.create_task(self.db, repo, "production payment authorization migration")
        TS.record_attempt(self.db, tid, "att-plan-ok", "plan", "plan",
                          "antigravity", "claude-opus-5-5",
                          evidence={"model_pin": {"family": "anthropic"}})
        self.db.execute("UPDATE attempts SET status='success', started_ts=100.0 WHERE id='att-plan-ok'")
        TS.record_attempt(self.db, tid, "att-plan-late", "plan", "plan",
                          "antigravity", "gemini-4-neon",
                          evidence={"model_pin": {"family": "google"}})
        self.db.execute("UPDATE attempts SET status='failed', started_ts=200.0 WHERE id='att-plan-late'")
        self.db.commit()
        family, found = EX.planner_family_for_task(self.db, tid, full_inventory())
        self.assertTrue(found)
        self.assertEqual(family, "anthropic",
                         "the succeeded planner's family must win over a later failed attempt")
        # Non-dict evidence and a non-dict model_pin on the successful planner
        # must not crash or weaken resolution.
        self.db.execute("UPDATE attempts SET evidence='[1,2]' WHERE id='att-plan-ok'")
        self.db.commit()
        inv = [m for m in full_inventory() if m.get("model") != "claude-opus-5-5"]
        family, found = EX.planner_family_for_task(self.db, tid, inv)
        self.assertIsNone(family)
        self.assertTrue(found)
        self.db.execute("UPDATE attempts SET evidence=? WHERE id='att-plan-ok'",
                        (json.dumps({"model_pin": [3]}),))
        self.db.commit()
        inv = [m for m in full_inventory() if m.get("model") != "claude-opus-5-5"]
        family, found = EX.planner_family_for_task(self.db, tid, inv)
        # evidence malformed, inventory missing the model: undeterminable, no crash
        self.assertIsNone(family)
        self.assertTrue(found)

    def test_planner_family_ignores_prelaunch_rows_and_uses_prior_worker(self):
        """A capacity-deferred retry never carried a planner; independence must
        remain bound to the earlier planner worker that actually ran."""
        repo = TS.resolve_repo(self.db, self.checkout)
        tid = TS.create_task(self.db, repo, "production payment authorization migration")
        TS.record_attempt(self.db, tid, "att-plan-worker", "plan", "plan",
                          "antigravity", "gemini-4-neon",
                          evidence={"model_pin": {"family": "google"}})
        self.db.execute("UPDATE attempts SET status='failed', started_ts=100.0 WHERE id='att-plan-worker'")
        TS.record_attempt(self.db, tid, "att-plan-prelaunch", "plan", "plan",
                          "antigravity", "claude-opus-5-5",
                          evidence={"model_pin": {"family": "anthropic"}})
        self.db.execute("UPDATE attempts SET status='capacity-deferred', started_ts=200.0 WHERE id='att-plan-prelaunch'")
        self.db.commit()
        family, found = EX.planner_family_for_task(self.db, tid, full_inventory())
        self.assertTrue(found)
        self.assertEqual(family, "google")

    def test_planner_family_treats_only_prelaunch_rows_as_no_planner(self):
        """A first plan attempt that never launched is operational evidence,
        not a historical planner family exclusion."""
        repo = TS.resolve_repo(self.db, self.checkout)
        tid = TS.create_task(self.db, repo, "production payment authorization migration")
        for attempt, status in (("att-plan-capacity", "capacity-deferred"),
                                ("att-plan-pin", "pin-unverified"),
                                ("att-plan-launch", "launch-failed")):
            evidence = {"model_pin": {"family": "google"}}
            if status == "pin-unverified":
                evidence["capacity_zero_usage_proof"] = {"kind": "pin-verification-pre-effect"}
            TS.record_attempt(self.db, tid, attempt, "plan", "plan",
                              "antigravity", "gemini-4-neon", evidence=evidence)
            self.db.execute("UPDATE attempts SET status=? WHERE id=?", (status, attempt))
        self.db.commit()
        family, found = EX.planner_family_for_task(self.db, tid, full_inventory())
        self.assertFalse(found)
        self.assertIsNone(family)

    def test_planner_family_postlaunch_pin_unverified_still_binds_worker_family(self):
        """Completion-time pin verification failure happens after a worker ran;
        that planner family remains independence evidence."""
        repo = TS.resolve_repo(self.db, self.checkout)
        tid = TS.create_task(self.db, repo, "production payment authorization migration")
        TS.record_attempt(self.db, tid, "att-plan-pin-after-launch", "plan", "plan",
                          "antigravity", "gemini-4-neon",
                          evidence={"model_pin": {"family": "google"},
                                    "receipt": {"handle": "term-worker"}})
        self.db.execute("UPDATE attempts SET status='pin-unverified' WHERE id='att-plan-pin-after-launch'")
        self.db.commit()
        family, found = EX.planner_family_for_task(self.db, tid, full_inventory())
        self.assertTrue(found)
        self.assertEqual(family, "google")

    def test_planner_family_ambiguous_pin_unverified_fails_closed(self):
        """Without positive pre-effect proof, pin-unverified is ambiguous across
        the launch boundary and must not weaken independence."""
        repo = TS.resolve_repo(self.db, self.checkout)
        tid = TS.create_task(self.db, repo, "production payment authorization migration")
        TS.record_attempt(self.db, tid, "att-plan-pin-ambiguous", "plan", "plan",
                          "antigravity", "gemini-4-neon",
                          evidence={"model_pin": {"family": "google"}})
        self.db.execute("UPDATE attempts SET status='pin-unverified' WHERE id='att-plan-pin-ambiguous'")
        self.db.commit()
        family, found = EX.planner_family_for_task(self.db, tid, full_inventory())
        self.assertTrue(found)
        self.assertEqual(family, "google")

    def test_review_dispatch_uses_historical_planner_family(self):
        """Regression: review independence must use the admitted planner's
        durable family, not the family a fresh preview would choose under
        current quota inventory."""
        inv = []
        for model in full_inventory():
            entry = dict(model)
            if entry.get("sub") == "antigravity" and entry.get("model") == "claude-opus-5-5":
                entry["frontier_fraction"] = 0.0
                entry["exhausted"] = True
                entry["quota_windows"] = {
                    "5h": {"remaining_fraction": 0.0, "reset_ts": None},
                    "weekly": {"remaining_fraction": 0.0, "reset_ts": None},
                }
            inv.append(entry)
        repo = TS.resolve_repo(self.db, self.checkout)
        tid = TS.create_task(self.db, repo, "production payment authorization migration")
        self.db.execute("""UPDATE tasks SET level='critical', state='reviewing', phase='review',
            next_action='dispatch review', plan_revision=1, approved_plan_revision=1
            WHERE id=?""", (tid,))
        TS.record_attempt(self.db, tid, "att-plan-anthropic", "plan", "plan",
                          "antigravity", "claude-opus-5-5",
                          evidence={"model_pin": {"family": "anthropic"}})
        self.db.execute("UPDATE attempts SET status='success', ended_ts=? WHERE id=?",
                        (time.time(), "att-plan-anthropic"))
        self.db.commit()

        probe = fake_capacity_probe({"Gemini Models": 0.9, "Claude and GPT models": 0.0})
        task = TS.get_task(self.db, tid)
        ok, detail = EX.dispatch(self.db, task, self.checkout, inv, self.pol, self.launcher,
                                 allow_supervised_read_only=True, capacity_probe=probe,
                                 quota_probe_cache=CAP.QuotaProbeCache())
        self.assertTrue(ok, detail)
        self.assertEqual(self.launched[-1]["model"], "gemini-4-neon",
                         "Gemini is independent of the actual anthropic planner even though "
                         "a fresh preview would now choose Gemini for planning")

    def test_review_dispatch_unknown_historical_planner_family_fails_closed(self):
        """Regression: when the historical planner exists but its family is
        undeterminable, dispatch fails closed with that evidence problem rather
        than falling back to a hypothetical preview planner."""
        inv = [m for m in full_inventory()
               if not (m.get("sub") == "antigravity" and m.get("model") == "claude-opus-5-5")]
        repo = TS.resolve_repo(self.db, self.checkout)
        tid = TS.create_task(self.db, repo, "production payment authorization migration")
        self.db.execute("""UPDATE tasks SET level='critical', state='reviewing', phase='review',
            next_action='dispatch review', plan_revision=1, approved_plan_revision=1
            WHERE id=?""", (tid,))
        TS.record_attempt(self.db, tid, "att-plan-unknown-family", "plan", "plan",
                          "antigravity", "claude-opus-5-5", evidence={})
        self.db.execute("UPDATE attempts SET status='success', ended_ts=? WHERE id=?",
                        (time.time(), "att-plan-unknown-family"))
        self.db.commit()

        task = TS.get_task(self.db, tid)
        ok, detail = EX.dispatch(self.db, task, self.checkout, inv, self.pol, self.launcher,
                                 allow_supervised_read_only=True, **capacity_kwargs())
        self.assertFalse(ok)
        self.assertIn("planner family evidence unavailable", detail)
        self.assertEqual(len(self.launched), 0)

    def test_review_dispatch_without_plan_attempt_does_not_exclude_hypothetical_family(self):
        """With no historical planner there is no independence exclusion at all;
        dispatch must not rebind review to the family a fresh preview would choose."""
        inv = [frontier("antigravity", "gemini-4-neon", "google", 0.9, ctx=1000000)]
        repo = TS.resolve_repo(self.db, self.checkout)
        tid = TS.create_task(self.db, repo, "production payment authorization migration")
        self.db.execute("""UPDATE tasks SET level='critical', state='reviewing', phase='review',
            next_action='dispatch review', plan_revision=0, approved_plan_revision=0
            WHERE id=?""", (tid,))
        self.db.commit()

        task = TS.get_task(self.db, tid)
        ok, detail = EX.dispatch(self.db, task, self.checkout, inv, self.pol, self.launcher,
                                 allow_supervised_read_only=True, **capacity_kwargs())
        self.assertTrue(ok, detail)
        self.assertEqual(self.launched[-1]["model"], "gemini-4-neon")

    def test_unexpected_launch_exception_keeps_reservation_counted(self):
        """Regression: an unexpected launcher exception after admission leaves
        the attempt launch-ambiguous with no ended_ts; the crash-stale sweep
        must not free the reservation."""
        pol = self.opt_in_pol()
        inv = self.opt_in_inventory()
        probe = fake_capacity_probe({"Gemini Models": 0.9, "Claude and GPT models": 0.9})
        real_launcher = self.launcher
        calls = []
        def flaky(agent, model, prompt, cwd, **kwargs):
            calls.append(agent)
            if agent == "antigravity":
                raise RuntimeError("receipt pipe exploded")
            return real_launcher(agent, model, prompt, cwd, **kwargs)
        tid, action, detail = supervised_run(
            self.db, "refactor reporting across services", self.checkout,
            inv, pol, flaky, capacity_probe=probe)
        task = TS.get_task(self.db, tid)
        self.artifact(task, "research")
        supervised_resume(self.db, task, self.checkout, inv, pol, flaky,
                          capacity_probe=probe)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "blocked", detail)
        row = self.db.execute(
            "SELECT status, ended_ts FROM attempts WHERE task_id=? AND agent='antigravity'",
            (tid,)).fetchone()
        self.assertEqual(row["status"], "launch-ambiguous")
        self.assertIsNone(row["ended_ts"])
        active = self.db.execute(
            "SELECT COUNT(*) c FROM capacity_reservations WHERE status='active'").fetchone()["c"]
        self.assertGreater(active, 0)
        # Sweep across many resumes: nothing is released while unproven.
        for _ in range(2):
            supervised_resume(self.db, task, self.checkout, inv, pol, flaky,
                              capacity_probe=probe)
        active_after = self.db.execute(
            "SELECT COUNT(*) c FROM capacity_reservations WHERE status='active'").fetchone()["c"]
        self.assertEqual(active, active_after)

    def test_terminal_artifact_reconciles_reservation_once_before_later_admission(self):
        tid = self.reach_plan()
        final = self.db.execute(
            "SELECT * FROM capacity_admissions WHERE status='final'").fetchone()
        reservations = self.db.execute(
            "SELECT * FROM capacity_reservations WHERE admission_id=?",
            (final["id"],)).fetchall()
        self.assertEqual({row["status"] for row in reservations}, {"active"})

        task = TS.get_task(self.db, tid)
        self.artifact(task, "plan")
        supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        rows = self.db.execute(
            "SELECT * FROM capacity_reservations WHERE admission_id=? ORDER BY window",
            (final["id"],)).fetchall()
        self.assertNotIn("active", [row["status"] for row in rows])
        self.assertIn([row["status"] for row in rows][0], ("reconciled", "superseded"))
        for row in rows:
            evidence = json.loads(row["evidence"])
            self.assertIn("terminal_ts", evidence)
        before = [dict(row) for row in rows]
        CAP.reconcile_attempt_reservations(
            self.db, final["attempt_id"], terminal=True, terminal_ts=time.time())
        after = [dict(row) for row in self.db.execute(
            "SELECT * FROM capacity_reservations WHERE admission_id=? ORDER BY window",
            (final["id"],)).fetchall()]
        self.assertEqual(after, before)

    def test_consumed_terminal_invalidates_pretermination_probe_cache_for_next_admission(self):
        calls = []
        base_probe = fake_capacity_probe()

        def counting_probe(timeout):
            calls.append(time.time())
            return base_probe(timeout=timeout)

        cache = CAP.QuotaProbeCache()
        kwargs = {"capacity_probe": counting_probe, "quota_probe_cache": cache}
        tid, action, detail = supervised_run(
            self.db, "refactor reporting across services", self.checkout,
            self.inv, self.pol, self.launcher, **kwargs)
        task = TS.get_task(self.db, tid)
        self.artifact(task, "research")
        supervised_resume(self.db, task, self.checkout, self.inv, self.pol,
                          self.launcher, **kwargs)
        self.assertEqual(len(calls), 1)  # plan launch populated the freshness cache
        task = TS.get_task(self.db, tid)
        self.artifact(task, "plan")
        supervised_resume(self.db, task, self.checkout, self.inv, self.pol,
                          self.launcher, **kwargs)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "implementing")
        self.artifact(task, "implement")
        supervised_resume(self.db, task, self.checkout, self.inv, self.pol,
                          self.launcher, **kwargs)
        self.assertGreaterEqual(len(calls), 2,
                                "post-termination admission must not reuse the pre-terminal probe")
        task = TS.get_task(self.db, tid)
        self.assertIn(task["state"], ("reviewing", "deferred", "waiting_user"))

    def test_pre_effect_launch_failure_releases_reservation_only_with_zero_proof(self):
        def failing_launcher(agent, model, prompt, cwd, **kwargs):
            if agent == "antigravity":
                raise launchmod.LaunchError("verified pre-effect terminal creation failure")
            return self.launcher(agent, model, prompt, cwd, **kwargs)

        tid, action, detail = supervised_run(
            self.db, "refactor reporting across services", self.checkout,
            self.inv, self.pol, failing_launcher)
        task = TS.get_task(self.db, tid)
        self.artifact(task, "research")
        supervised_resume(self.db, task, self.checkout, self.inv, self.pol, failing_launcher)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "deferred")
        rows = self.db.execute("SELECT * FROM capacity_reservations").fetchall()
        self.assertGreaterEqual(len(rows), 1)
        self.assertEqual({row["status"] for row in rows}, {"released"})
        for row in rows:
            evidence = json.loads(row["evidence"])
            self.assertEqual(evidence["resolution"], "zero-usage-release")
            self.assertEqual(evidence["zero_usage_proof"]["kind"], "launcher-pre-effect")
        # The zero-consumption proof is written atomically with the attempt close,
        # so a crash before reconciliation still authorizes the sweep to release.
        attempt = self.db.execute(
            "SELECT evidence FROM attempts WHERE task_id=? AND status='launch-failed'",
            (tid,)).fetchone()
        self.assertIsNotNone(attempt)
        attempt_evidence = json.loads(attempt["evidence"])
        self.assertEqual(attempt_evidence["capacity_zero_usage_proof"]["kind"],
                         "launcher-pre-effect")
        self.assertIn("fingerprint", attempt_evidence)  # dispatch evidence preserved

    def test_devin_runtime_preflight_error_releases_reservation_and_records_evidence(self):
        preflight_evidence = {
            "method": "devin-cli-daemon-version-preflight",
            "cli_version": "3000.18.13",
            "daemon_version": "3000.18.2+older",
            "compatible": False,
        }

        def failing_launcher(agent, model, prompt, cwd, **kwargs):
            if agent == "antigravity":
                raise launchmod.RuntimePreflightError(
                    "Devin daemon/CLI version mismatch: daemon 3000.18.2+older, "
                    "CLI 3000.18.13; run `devin daemon stop`",
                    evidence=preflight_evidence)
            return self.launcher(agent, model, prompt, cwd, **kwargs)

        tid, action, detail = supervised_run(
            self.db, "refactor reporting across services", self.checkout,
            self.inv, self.pol, failing_launcher)
        task = TS.get_task(self.db, tid)
        self.artifact(task, "research")
        supervised_resume(self.db, task, self.checkout, self.inv, self.pol, failing_launcher)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "deferred")
        rows = self.db.execute("SELECT * FROM capacity_reservations").fetchall()
        self.assertTrue(rows, "metered launch must have created reservations before the preflight close")
        self.assertEqual({row["status"] for row in rows}, {"released"})
        for row in rows:
            evidence = json.loads(row["evidence"])
            self.assertEqual(evidence["resolution"], "zero-usage-release")
            proof = evidence["zero_usage_proof"]
            self.assertEqual(proof["kind"], "pin-verification-pre-effect")
            self.assertEqual(proof["evidence"]["cli_version"], "3000.18.13")
            self.assertEqual(proof["evidence"]["daemon_version"], "3000.18.2+older")
        attempt = self.db.execute(
            "SELECT status, evidence FROM attempts WHERE task_id=? AND status='pin-unverified'",
            (tid,)).fetchone()
        self.assertIsNotNone(attempt)
        attempt_evidence = json.loads(attempt["evidence"])
        self.assertEqual(attempt_evidence["capacity_zero_usage_proof"]["evidence"],
                         preflight_evidence)

    def test_receipt_without_final_admission_binding_is_launch_ambiguous(self):
        def unbound_launcher(agent, model, prompt, cwd, **kwargs):
            receipt = self.launcher(agent, model, prompt, cwd, **kwargs)
            if agent == "antigravity":
                receipt.pop("capacity_admission", None)
            return receipt

        tid, action, detail = supervised_run(
            self.db, "refactor reporting across services", self.checkout,
            self.inv, self.pol, unbound_launcher)
        task = TS.get_task(self.db, tid)
        self.artifact(task, "research")
        supervised_resume(self.db, task, self.checkout, self.inv, self.pol, unbound_launcher)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "blocked")
        self.assertIn("reconcile", task["next_action"])
        rows = self.db.execute("SELECT * FROM capacity_reservations").fetchall()
        self.assertEqual({row["status"] for row in rows}, {"active"})

    def test_ambiguous_launch_retains_active_reservation_without_expiry(self):
        def ambiguous_launcher(agent, model, prompt, cwd, **kwargs):
            if agent == "antigravity":
                raise launchmod.AmbiguousLaunch("receipt lost after possible terminal creation")
            return self.launcher(agent, model, prompt, cwd, **kwargs)

        tid, action, detail = supervised_run(
            self.db, "refactor reporting across services", self.checkout,
            self.inv, self.pol, ambiguous_launcher)
        task = TS.get_task(self.db, tid)
        self.artifact(task, "research")
        supervised_resume(self.db, task, self.checkout, self.inv, self.pol, ambiguous_launcher)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "blocked")
        rows = self.db.execute("SELECT * FROM capacity_reservations").fetchall()
        self.assertGreaterEqual(len(rows), 1)
        self.assertEqual({row["status"] for row in rows}, {"active"})
        stale = CAP.stale_reservations(self.db, now=time.time() + 86400)
        self.assertEqual({row["status"] for row in stale}, {"active"})

    def test_oversized_review_reference_still_counts_full_diff_in_capacity_cost(self):
        old_pol = self.pol
        self.pol = dict(self.pol)
        self.pol["brief_budget_tokens"] = 250
        try:
            tid, action, detail = self.start("refactor reporting across services")
            self.assertEqual(action, "dispatched", detail)
            for role in ("research", "plan"):
                task = TS.get_task(self.db, tid)
                self.artifact(task, role)
                supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
            marker = "HUGE_DIFF_MARKER_" + ("x" * 5000)
            with open(os.path.join(self.checkout, "a.py"), "a") as f:
                f.write(marker + "\n")
            task = TS.get_task(self.db, tid)
            self.artifact(task, "implement", checks=[{"name": "tests", "result": "pass"}])
            supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        finally:
            self.pol = old_pol
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "reviewing")
        review = self.launched[-1]
        self.assertNotIn(marker, review["prompt"])
        admission = review["metadata"]["capacity_admission"]
        cost = admission["cost_estimate"]
        reference_tokens = cost["instruction_tokens"]
        self.assertGreater(cost["diff_tokens"], 1000,
                           "the protected external diff must remain part of launch cost")
        self.assertGreater(cost["diff_tokens"], reference_tokens)

    def test_malformed_reservation_reconciliation_fails_closed_without_crashing_resume(self):
        tid = self.reach_plan()
        row = self.db.execute("SELECT * FROM capacity_reservations LIMIT 1").fetchone()
        self.db.execute("UPDATE capacity_reservations SET evidence=? WHERE id=?",
                        ("not-json", row["id"]))
        self.db.commit()
        task = TS.get_task(self.db, tid)
        self.artifact(task, "plan")
        action, detail = supervised_resume(self.db, task, self.checkout, self.inv,
                                           self.pol, self.launcher)
        self.assertNotEqual(action, "crash")
        stored = self.db.execute("SELECT status FROM capacity_reservations WHERE id=?",
                                 (row["id"],)).fetchone()
        self.assertEqual(stored["status"], "active")
        attempt = self.db.execute("SELECT evidence FROM attempts WHERE id=?",
                                  (row["attempt_id"],)).fetchone()
        self.assertIn("capacity_reconciliation_error", json.loads(attempt["evidence"]))

    def test_resume_crash_sweep_reconciles_terminal_attempt_reservations(self):
        tid = self.reach_plan()
        final = self.db.execute(
            "SELECT * FROM capacity_admissions WHERE status='final'").fetchone()
        TS.finish_attempt(self.db, final["attempt_id"], "success")
        task = TS.get_task(self.db, tid)
        supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        rows = self.db.execute(
            "SELECT status FROM capacity_reservations WHERE attempt_id=?",
            (final["attempt_id"],)).fetchall()
        self.assertTrue({row["status"] for row in rows} <= {"reconciled", "superseded"})

    def test_unmapped_fresh_group_binding_defers_instead_of_model_scoped_fallback(self):
        def probe(timeout=10):
            return {
                "integration": "antigravity", "probe_ts": time.time(),
                "groups": {"Gemini Models": {
                    "5h": {"remaining_fraction": 0.9, "reset_ts": None},
                    "weekly": {"remaining_fraction": 0.9, "reset_ts": None}}},
                "models": {},
                "catalog_models": {"gemini-4-neon": "Gemini Neon",
                                   "claude-opus-5-5": "Claude Opus 5.5"},
                "unmapped_models": {"gemini-4-neon": "no resolvable shared quota group",
                                    "claude-opus-5-5": "no resolvable shared quota group"},
                "group_labels": {}, "problems": [],
            }
        tid, action, detail = self.start("refactor reporting across services")
        task = TS.get_task(self.db, tid)
        self.artifact(task, "research")
        supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher,
                          capacity_probe=probe)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "deferred")
        self.assertIn("capacity", task["next_action"])
        self.assertEqual(len(self.launched), 1)  # only the research SWE worker launched
        self.assertEqual(self.db.execute(
            "SELECT COUNT(*) c FROM capacity_reservations").fetchone()["c"], 0)
        self.assertEqual(self.db.execute(
            "SELECT COUNT(*) c FROM capacity_admissions WHERE status='final'").fetchone()["c"], 0)

    def test_unavailable_probe_defers_without_final_reservation_or_launch(self):
        def failing(timeout):
            raise CAP.QuotaProbeError("provider timed out")

        tid, action, detail = self.start("refactor reporting across services")
        task = TS.get_task(self.db, tid)
        self.artifact(task, "research")
        supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher,
                          capacity_probe=failing)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "deferred")
        self.assertIn("quota probe", task["next_action"])
        self.assertEqual(len(self.launched), 1)
        self.assertEqual(self.db.execute(
            "SELECT COUNT(*) c FROM capacity_reservations").fetchone()["c"], 0)
        self.assertEqual(self.db.execute(
            "SELECT COUNT(*) c FROM capacity_admissions WHERE status='final'").fetchone()["c"], 0)


class TestHappyPath(ExecCase):
    def test_medium_full_lifecycle(self):
        tid, action, detail = self.start()
        self.assertIsNotNone(tid)
        self.assertEqual(action, "dispatched")
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "researching")

        # research -> plan -> implement -> checks -> review -> complete
        for expected_role in ("research", "plan", "implement"):
            task = TS.get_task(self.db, tid)
            self.artifact(task, expected_role)
            supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        task = TS.get_task(self.db, tid)
        # after implement artifact: validation has no commands -> advances past checks
        # medium level ends with review
        self.assertIn(task["state"], ("reviewing", "complete"))
        if task["state"] == "reviewing":
            self.artifact(task, "review")
            supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "complete")
        # every worker was a verified free SWE model for medium
        models = [l["model"] for l in self.launched]
        self.assertTrue(all(m.startswith("swe") for m in models))

    def test_completion_consolidates_memory(self):
        """ws2 integration: the completion transition fires consolidation —
        artifacts archived with expiry stamps, consolidation marker recorded,
        all best-effort so execution never blocks on memory."""
        tid, action, detail = self.start()
        for expected_role in ("research", "plan", "implement"):
            task = TS.get_task(self.db, tid)
            self.artifact(task, expected_role)
            supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        task = TS.get_task(self.db, tid)
        if task["state"] == "reviewing":
            self.artifact(task, "review")
            supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "complete")
        marker = self.db.execute(
            "SELECT * FROM consolidations WHERE task_id=?", (tid,)).fetchone()
        self.assertIsNotNone(marker,
                             "completion-time consolidation fired with the lifecycle")
        arts = self.db.execute(
            "SELECT artifact_type FROM artifacts WHERE task_id=?", (tid,)).fetchall()
        types = [r[0] for r in arts]
        self.assertIn("evidence", types)
        self.assertIn("outcome", types)

    def test_artifact_contract_in_instructions(self):
        tid, _, _ = self.start()
        prompt = self.launched[0]["prompt"]
        attempt = self.launched[0]["metadata"]["attempt_id"]
        self.assertIn("result artifact", prompt)
        self.assertIn("schema_version", prompt)
        self.assertIn(f'"task_id": "{tid}"', prompt)
        self.assertIn(f'"attempt_id": "{attempt}"', prompt)
        self.assertIn('"phase": "research"', prompt)
        self.assertIn('"role": "research"', prompt)


class TestEvidenceFlow(ExecCase):
    def test_plan_and_decisions_reach_implementer(self):
        tid, _, _ = self.start()
        for role, summary in (("research", "repo uses recursive descent"),
                              ("plan", "PLAN_MARK: write tokenizer first")):
            task = TS.get_task(self.db, tid)
            self.artifact(task, role, summary=summary)
            supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        impl_prompt = self.launched[-1]["prompt"]
        self.assertIn("PLAN_MARK", impl_prompt)

    def test_failed_attempts_reach_correction(self):
        tid, _, _ = self.start()
        task = TS.get_task(self.db, tid)
        for role in ("research", "plan"):
            self.artifact(task, role)
            supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
            task = TS.get_task(self.db, tid)
        self.artifact(task, "implement", status="failed",
                      checks=[{"name": "tests", "result": "fail", "test": "test_x"}],
                      summary="regex approach broke on nested input")
        supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "correcting")
        correct_prompt = self.launched[-1]["prompt"]
        self.assertIn("regex approach", correct_prompt)

    def test_plain_string_findings_reach_correction(self):
        tid, _, _ = self.start()
        task = TS.get_task(self.db, tid)
        for role in ("research", "plan"):
            self.artifact(task, role)
            supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
            task = TS.get_task(self.db, tid)
        self.artifact(task, "implement", status="failed",
                      checks=[{"name": "tests", "result": "fail", "test": "test_x"}],
                      findings=["spec uses the wrong local sign-in field names"],
                      summary="implementation validation failed")
        supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        correct_prompt = self.launched[-1]["prompt"]
        self.assertIn("spec uses the wrong local sign-in field names", correct_prompt)

    def test_dispatch_evidence_survives_attempt_close(self):
        """Regression: finish_attempt must not erase the artifact path."""
        tid, _, _ = self.start()
        row = self.db.execute("SELECT id, evidence FROM attempts WHERE task_id=?", (tid,)).fetchone()
        before = json.loads(row["evidence"])
        TS.finish_attempt(self.db, row["id"], "success")
        row = self.db.execute("SELECT evidence FROM attempts WHERE id=?", (row["id"],)).fetchone()
        after = json.loads(row["evidence"])
        self.assertEqual(before["artifact"], after["artifact"])


class TestCorrectionLoops(ExecCase):
    def drive_to_implement(self, tid):
        task = TS.get_task(self.db, tid)
        for role in ("research", "plan"):
            if task["phase"] == role:
                self.artifact(task, role)
                supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
                task = TS.get_task(self.db, tid)
        return task

    def test_failed_check_enters_correcting_then_recovers(self):
        tid, _, _ = self.start()
        task = self.drive_to_implement(tid)
        self.assertEqual(task["phase"], "implement")
        self.artifact(task, "implement", status="failed",
                      checks=[{"name": "tests", "result": "fail", "test": "test_parser"}])
        supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "correcting")
        self.assertEqual(task["corrections_total"], 1)
        # correction succeeds -> validation -> review/complete
        self.artifact(task, "correct", checks=[{"name": "tests", "result": "pass"}])
        supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        task = TS.get_task(self.db, tid)
        self.assertIn(task["state"], ("reviewing", "complete", "validating"))

    def test_same_signature_twice_triggers_diagnosis(self):
        tid, _, _ = self.start()
        task = self.drive_to_implement(tid)
        for round_ in range(2):
            self.artifact(task, task["phase"] if task["phase"] in ("implement", "correct") else "implement",
                          status="failed",
                          checks=[{"name": "tests", "result": "fail", "test": "test_parser"}])
            supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
            task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "diagnosing")
        self.assertEqual(task["failure_counts"].get("tests:test_parser"), 2)

    def test_diagnosis_then_one_correction_then_stop(self):
        tid, _, _ = self.start()
        task = self.drive_to_implement(tid)
        # two same-signature failures -> diagnosing
        for _ in range(2):
            self.artifact(task, "implement" if task["phase"] == "implement" else "correct",
                          status="failed",
                          checks=[{"name": "tests", "result": "fail", "test": "test_parser"}])
            supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
            task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "diagnosing")
        # diagnosis completes -> correcting
        self.artifact(task, "diagnose", summary="root cause: off-by-one")
        supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "correcting")
        # post-diagnosis correction fails with same signature -> stop for human input
        self.artifact(task, "correct", status="failed",
                      checks=[{"name": "tests", "result": "fail", "test": "test_parser"}])
        supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "waiting_user")

    def test_total_cap_across_signatures(self):
        tid, _, _ = self.start()
        task = self.drive_to_implement(tid)
        for i in range(5):
            sig = f"test_{i}"  # different signature each time
            self.artifact(task, "implement" if task["phase"] == "implement" else "correct",
                          status="failed",
                          checks=[{"name": "tests", "result": "fail", "test": sig}])
            supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
            task = TS.get_task(self.db, tid)
        self.assertEqual(task["corrections_total"], 5)
        # sixth failure: cap reached -> waiting for human
        self.artifact(task, "correct", status="failed",
                      checks=[{"name": "tests", "result": "fail", "test": "test_5"}])
        supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "waiting_user")

    def drive_to_correction_cap(self, tid):
        task = self.drive_to_implement(tid)
        for i in range(5):
            sig = f"test_{i}"  # different signature each time
            self.artifact(task, "implement" if task["phase"] == "implement" else "correct",
                          status="failed",
                          checks=[{"name": "tests", "result": "fail", "test": sig}])
            supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
            task = TS.get_task(self.db, tid)
        self.artifact(task, "correct", status="failed",
                      checks=[{"name": "tests", "result": "fail", "test": "test_5"}])
        supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "waiting_user")
        self.assertEqual(task["corrections_total"], 5)
        return task

    def raised_cap_policy(self, cap=6):
        pol = dict(self.pol)
        pol["corrections"] = dict(self.pol["corrections"], total_attempts_cap=cap)
        return pol

    def test_correction_cap_continuation_reconciles_capped_failure_once(self):
        tid, _, _ = self.start()
        task = self.drive_to_correction_cap(tid)
        task, action, detail = EX.continue_correction_cap(
            self.db, task, self.raised_cap_policy(), note="operator verified the failure and raised the cap")
        self.assertEqual(action, "correction-needed", detail)
        self.assertEqual(task["state"], "correcting")
        self.assertEqual(task["phase"], "correct")
        self.assertEqual(task["corrections_total"], 6)
        row = self.db.execute(
            "SELECT data FROM events WHERE task_id=? AND kind='operator-correction-cap-continuation'",
            (tid,)).fetchone()
        self.assertIsNotNone(row)
        data = json.loads(row["data"])
        self.assertEqual(data["corrections_total_before"], 5)
        self.assertEqual(data["total_attempts_cap"], 6)
        with self.assertRaises(EX.OperatorContinuationError):
            EX.continue_correction_cap(
                self.db, task, self.raised_cap_policy(), note="must not double count")
        self.assertEqual(TS.get_task(self.db, tid)["corrections_total"], 6)

    def test_plain_resume_does_not_replay_capped_phase(self):
        tid, _, _ = self.start()
        task = self.drive_to_correction_cap(tid)
        before = len(self.launched)
        action, detail = supervised_resume(self.db, task, self.checkout,
                                           self.inv, self.pol, self.launcher)
        self.assertEqual(action, "held")
        self.assertIn("continue-correction", detail)
        self.assertEqual(len(self.launched), before)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "waiting_user")
        self.assertEqual(task["return_phase"], "correct")

    def test_correction_cap_continuation_requires_raised_cap(self):
        tid, _, _ = self.start()
        task = self.drive_to_correction_cap(tid)
        with self.assertRaises(EX.OperatorContinuationError) as cm:
            EX.continue_correction_cap(self.db, task, self.pol, note="cap not raised")
        self.assertIn("raise the machine-local correction cap", str(cm.exception))
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "waiting_user")
        self.assertEqual(task["corrections_total"], 5)

    def test_counters_survive_resume(self):
        tid, _, _ = self.start()
        task = self.drive_to_implement(tid)
        self.artifact(task, "implement", status="failed",
                      checks=[{"name": "tests", "result": "fail", "test": "test_x"}])
        supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        first = TS.get_task(self.db, tid)["corrections_total"]
        # resume again without new artifacts must not change counters
        action, detail = supervised_resume(self.db, TS.get_task(self.db, tid), self.checkout,
                                   self.inv, self.pol, self.launcher)
        self.assertEqual(TS.get_task(self.db, tid)["corrections_total"], first)


class TestArtifactIntegrity(ExecCase):
    def test_invalid_artifact_rejected(self):
        tid, _, _ = self.start()
        task = TS.get_task(self.db, tid)
        row = self.db.execute("SELECT evidence FROM attempts WHERE task_id=?", (tid,)).fetchone()
        target = json.loads(row["evidence"])["artifact"]
        with open(target, "w") as f:
            json.dump({"schema_version": 1, "task_id": "WRONG", "attempt_id": "x",
                       "phase": "researching", "role": "research", "status": "success"}, f)
        action, detail = supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        self.assertEqual(action, "invalid-artifact")
        self.assertIn("task mismatch", detail)

    def test_missing_artifact_waits(self):
        tid, _, _ = self.start()
        task = TS.get_task(self.db, tid)
        action, detail = supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        self.assertEqual(action, "waiting")

    def test_readonly_violation_blocks(self):
        tid, _, _ = self.start()  # medium starts with research (read-only)
        task = TS.get_task(self.db, tid)
        # the research worker illegally modifies the checkout
        with open(os.path.join(self.checkout, "a.py"), "a") as f:
            f.write("illegal = True\n")
        self.artifact(task, "research")
        action, detail = supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        self.assertEqual(action, "integrity-violation")
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "blocked")

    def test_mutable_phase_may_write(self):
        tid, _, _ = self.start()
        task = TS.get_task(self.db, tid)
        for role in ("research", "plan"):
            self.artifact(task, role)
            supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
            task = TS.get_task(self.db, tid)
        # implementer writes — that is its job
        with open(os.path.join(self.checkout, "a.py"), "a") as f:
            f.write("feature = True\n")
        self.artifact(task, "implement", checks=[{"name": "tests", "result": "pass"}])
        action, detail = supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        self.assertNotEqual(action, "integrity-violation")


class TestDispatchConcurrencyGuards(ExecCase):
    def test_lost_optimistic_dispatch_race_closes_unlaunched_attempt(self):
        real_transition = TS.transition

        def losing_transition(db, task_id, version, actor, kind, data, **fields):
            if kind == "dispatched":
                raise TS.TransitionError("stale task version")
            return real_transition(db, task_id, version, actor, kind, data, **fields)

        with patch("subr.execute.TS.transition", side_effect=losing_transition):
            with self.assertRaises(TS.TransitionError):
                supervised_run(self.db, "implement feature", self.checkout,
                               self.inv, self.pol, self.launcher)
        row = self.db.execute("SELECT status FROM attempts").fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["status"], "dispatch-superseded")
        self.assertEqual(self.launched, [])

    def test_dispatch_refuses_to_start_a_second_worker_while_attempt_pending(self):
        tid, _, _ = self.start()
        task = TS.get_task(self.db, tid)
        calls = len(self.launched)
        ok, detail = EX.dispatch(db=self.db, task=task, checkout=self.checkout,
                                 inventory=self.inv, pol=self.pol, launcher=self.launcher,
                                 allow_supervised_read_only=True)
        self.assertFalse(ok)
        self.assertIn("still pending", detail)
        self.assertEqual(len(self.launched), calls)
        count = self.db.execute("SELECT COUNT(*) c FROM attempts WHERE task_id=?", (tid,)).fetchone()["c"]
        self.assertEqual(count, 1)

    def test_review_and_escalate_do_not_transition_while_attempt_pending(self):
        for command in ("review", "escalate"):
            with self.subTest(command=command):
                tid, _, _ = self.start()
                before = TS.get_task(self.db, tid)
                calls = len(self.launched)
                args = SimpleNamespace(id=tid, frontier=False, supervised_read_only=True)
                stderr = StringIO()
                with patch.object(climod, "_execution_context", return_value=(TS.connect(), {}, self.inv, self.pol)):
                    with redirect_stderr(stderr):
                        rc = getattr(climod, "cmd_" + command)(args)
                self.assertEqual(rc, 2)
                self.assertIn("still pending", stderr.getvalue())
                after = TS.get_task(self.db, tid)
                self.assertEqual(after["state"], before["state"])
                self.assertEqual(after["phase"], before["phase"])
                self.assertEqual(len(self.launched), calls)
                # Let the first attempt finish before the next subtest starts fresh.
                row = self.db.execute("SELECT id FROM attempts WHERE task_id=?", (tid,)).fetchone()
                TS.finish_attempt(self.db, row["id"], "failed")

    def test_subdirectory_execution_is_canonicalized_to_repo_root(self):
        subdir = os.path.join(self.checkout, "pkg")
        os.makedirs(subdir)
        tid, action, detail = supervised_run(self.db, "implement feature", subdir,
                                             self.inv, self.pol, self.launcher)
        self.assertIsNotNone(tid)
        self.assertEqual(action, "dispatched", detail)
        self.assertEqual(os.path.realpath(self.launched[0]["cwd"]), os.path.realpath(self.checkout))


class TestCriticalGate(ExecCase):
    def test_critical_waits_for_approval_before_edits(self):
        tid, _, _ = self.start("production payment authorization migration")
        self.assertIsNotNone(tid)
        # drive research and planning
        task = TS.get_task(self.db, tid)
        for role in ("research", "plan"):
            self.assertEqual(task["phase"], role)
            self.artifact(task, role)
            supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
            task = TS.get_task(self.db, tid)
        # reaching implement should gate
        self.assertEqual(task["state"], "waiting_user")
        self.assertIn("approve", task["next_action"])
        # resume while unapproved stays held
        action, _ = supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        self.assertEqual(action, "held")
        # approve, then resume dispatches implementation
        TS.approve_plan(self.db, tid)
        action, detail = supervised_resume(self.db, TS.get_task(self.db, tid), self.checkout,
                                   self.inv, self.pol, self.launcher)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "implementing")

    def test_changed_plan_reinvalidates_approval(self):
        tid, _, _ = self.start("production payment authorization migration")
        task = TS.get_task(self.db, tid)
        for role in ("research", "plan"):
            self.artifact(task, role)
            supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
            task = TS.get_task(self.db, tid)
        TS.approve_plan(self.db, tid)
        # plan changes afterwards
        task = TS.get_task(self.db, tid)
        TS.transition(self.db, tid, task["version"], "coordinator", "plan-revised",
                      plan_revision=task["plan_revision"] + 1)
        task = TS.get_task(self.db, tid)
        self.assertTrue(EX.edits_gated(task, self.pol, self.db))

    def test_failed_initial_plan_reenters_planning_without_approval_bypass(self):
        tid, _, _ = self.start("production payment authorization migration")
        task = TS.get_task(self.db, tid)
        self.artifact(task, "research")
        supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["phase"], "plan")
        self.artifact(task, "plan", status="failed",
                      checks=[{"name": "openspec", "result": "fail",
                               "test": "strict validation"}],
                      summary="draft spec needs correction")
        supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        task = TS.get_task(self.db, tid)
        self.assertEqual((task["state"], task["phase"]), ("planning", "plan"))
        self.assertIn("draft spec needs correction", self.launched[-1]["prompt"])
        self.assertEqual(task["plan_revision"], 0)
        self.assertEqual(task["approved_plan_revision"], 0)

        launches_before = len(self.launched)
        self.artifact(task, "plan", summary="corrected plan")
        supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["plan_revision"], 1)
        self.assertEqual((task["state"], task["phase"]), ("waiting_user", "implement"))
        self.assertEqual(task["return_phase"], "implement")
        self.assertEqual(len(self.launched), launches_before,
                         "implementation must wait for approval of the corrected plan revision")

        TS.approve_plan(self.db, tid)
        supervised_resume(self.db, TS.get_task(self.db, tid), self.checkout,
                          self.inv, self.pol, self.launcher)
        task = TS.get_task(self.db, tid)
        self.assertEqual((task["state"], task["phase"]), ("implementing", "implement"))
        self.assertEqual(len(self.launched), launches_before + 1)

    def test_initial_plan_blocking_findings_reenter_planning_not_correction(self):
        tid, _, _ = self.start("production payment authorization migration")
        task = TS.get_task(self.db, tid)
        self.artifact(task, "research")
        supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        task = TS.get_task(self.db, tid)
        self.artifact(task, "plan", status="failed", findings=[{
            "severity": "critical", "file": "openspec/changes/x/proposal.md", "line": 1,
            "claim": "draft would bypass approval", "evidence": "draft text"}],
            summary="draft contains blocking design finding")
        supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        task = TS.get_task(self.db, tid)
        self.assertEqual((task["state"], task["phase"]), ("planning", "plan"))
        self.assertIn("draft contains blocking design finding", self.launched[-1]["prompt"])
        self.assertEqual(task["plan_revision"], 0)

    def test_failed_initial_research_reenters_research_not_correction(self):
        tid, _, _ = self.start("production payment authorization migration")
        task = TS.get_task(self.db, tid)
        self.assertEqual((task["state"], task["phase"]), ("researching", "research"))
        self.artifact(task, "research", status="failed", summary="research evidence incomplete")
        supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        task = TS.get_task(self.db, tid)
        self.assertEqual((task["state"], task["phase"]), ("researching", "research"))
        self.assertIn("research evidence incomplete", self.launched[-1]["prompt"])

    def test_preplan_diagnosis_completion_reenters_planning_not_correction(self):
        repo_id = TS.resolve_repo(self.db, self.checkout)
        tid = TS.create_task(self.db, repo_id, "production payment authorization migration",
                             level="critical")
        TS.record_attempt(self.db, tid, "att-research-ok", "research", "research",
                          "devin", "swe-2-1-max")
        self.db.execute("UPDATE attempts SET status='success' WHERE id='att-research-ok'")
        self.db.execute("""UPDATE tasks SET state='diagnosing', phase='diagnose',
            plan_revision=0, approved_plan_revision=0 WHERE id=?""", (tid,))
        self.db.commit()
        task = TS.get_task(self.db, tid)
        artifact = {"schema_version": 1, "task_id": tid, "attempt_id": "att-diagnose",
                    "phase": "diagnose", "role": "diagnose", "status": "success",
                    "summary": "root cause identified", "decisions": [],
                    "checks": [], "failures": [], "findings": []}
        EX.reconcile(self.db, task, artifact, self.pol)
        task = TS.get_task(self.db, tid)
        self.assertEqual((task["state"], task["phase"]), ("planning", "plan"))

    def test_legacy_preplan_correction_success_reenters_planning_not_checks(self):
        repo_id = TS.resolve_repo(self.db, self.checkout)
        tid = TS.create_task(self.db, repo_id, "production payment authorization migration",
                             level="critical")
        TS.record_attempt(self.db, tid, "att-research-ok", "research", "research",
                          "devin", "swe-2-1-max")
        self.db.execute("UPDATE attempts SET status='success' WHERE id='att-research-ok'")
        TS.record_attempt(self.db, tid, "att-plan-failed", "plan", "plan",
                          "antigravity", "claude-opus-5-5")
        self.db.execute("UPDATE attempts SET status='failed' WHERE id='att-plan-failed'")
        self.db.execute("""UPDATE tasks SET state='correcting', phase='correct',
            plan_revision=0, approved_plan_revision=0 WHERE id=?""", (tid,))
        self.db.commit()
        task = TS.get_task(self.db, tid)
        artifact = {"schema_version": 1, "task_id": tid, "attempt_id": "att-legacy-correct",
                    "phase": "correct", "role": "correct", "status": "success",
                    "summary": "legacy plan repair complete", "decisions": [],
                    "checks": [], "failures": [], "findings": []}
        EX.reconcile(self.db, task, artifact, self.pol)
        task = TS.get_task(self.db, tid)
        self.assertEqual((task["state"], task["phase"]), ("planning", "plan"))
        self.assertEqual(task["plan_revision"], 0)

    def test_failed_preplan_diagnosis_reenters_planning_not_mutable_correction(self):
        repo_id = TS.resolve_repo(self.db, self.checkout)
        tid = TS.create_task(self.db, repo_id, "production payment authorization migration",
                             level="critical")
        TS.record_attempt(self.db, tid, "att-research-ok", "research", "research",
                          "devin", "swe-2-1-max")
        self.db.execute("UPDATE attempts SET status='success' WHERE id='att-research-ok'")
        TS.record_attempt(self.db, tid, "att-plan-failed", "plan", "plan",
                          "antigravity", "claude-opus-5-5")
        self.db.execute("UPDATE attempts SET status='failed' WHERE id='att-plan-failed'")
        self.db.execute("""UPDATE tasks SET state='diagnosing', phase='diagnose',
            plan_revision=0, approved_plan_revision=0, failure_counts=? WHERE id=?""",
            (json.dumps({"diagnose-check": 1}), tid))
        self.db.commit()
        task = TS.get_task(self.db, tid)
        artifact = {"schema_version": 1, "task_id": tid, "attempt_id": "att-diagnose-failed",
                    "phase": "diagnose", "role": "diagnose", "status": "failed",
                    "summary": "diagnosis could not isolate the planning defect",
                    "decisions": [],
                    "checks": [{"name": "diagnose-check", "result": "fail"}],
                    "failures": [], "findings": []}
        EX.reconcile(self.db, task, artifact, self.pol)
        task = TS.get_task(self.db, tid)
        self.assertEqual((task["state"], task["phase"]), ("planning", "plan"))
        self.assertEqual(task["plan_revision"], 0)

    def test_failed_preplan_diagnosis_reenters_research_when_research_unproven(self):
        repo_id = TS.resolve_repo(self.db, self.checkout)
        tid = TS.create_task(self.db, repo_id, "production payment authorization migration",
                             level="critical")
        self.db.execute("""UPDATE tasks SET state='diagnosing', phase='diagnose',
            plan_revision=0, approved_plan_revision=0 WHERE id=?""", (tid,))
        self.db.commit()
        task = TS.get_task(self.db, tid)
        artifact = {"schema_version": 1, "task_id": tid, "attempt_id": "att-diagnose-failed",
                    "phase": "diagnose", "role": "diagnose", "status": "failed",
                    "summary": "research diagnosis inconclusive", "decisions": [],
                    "checks": [], "failures": [], "findings": []}
        EX.reconcile(self.db, task, artifact, self.pol)
        task = TS.get_task(self.db, tid)
        self.assertEqual((task["state"], task["phase"]), ("researching", "research"))
        self.assertEqual(task["plan_revision"], 0)

    def test_failed_legacy_preplan_correction_reenters_planning_not_approval_wedge(self):
        repo_id = TS.resolve_repo(self.db, self.checkout)
        tid = TS.create_task(self.db, repo_id, "production payment authorization migration",
                             level="critical")
        TS.record_attempt(self.db, tid, "att-research-ok", "research", "research",
                          "devin", "swe-2-1-max")
        self.db.execute("UPDATE attempts SET status='success' WHERE id='att-research-ok'")
        TS.record_attempt(self.db, tid, "att-plan-failed", "plan", "plan",
                          "antigravity", "claude-opus-5-5")
        self.db.execute("UPDATE attempts SET status='failed' WHERE id='att-plan-failed'")
        self.db.execute("""UPDATE tasks SET state='correcting', phase='correct',
            plan_revision=0, approved_plan_revision=0 WHERE id=?""", (tid,))
        self.db.commit()
        task = TS.get_task(self.db, tid)
        artifact = {"schema_version": 1, "task_id": tid, "attempt_id": "att-legacy-correct-failed",
                    "phase": "correct", "role": "correct", "status": "failed",
                    "summary": "legacy plan repair failed", "decisions": [],
                    "checks": [], "failures": [], "findings": []}
        EX.reconcile(self.db, task, artifact, self.pol)
        task = TS.get_task(self.db, tid)
        self.assertEqual((task["state"], task["phase"]), ("planning", "plan"))
        self.assertEqual(task["plan_revision"], 0)

    def test_preplan_correction_exception_is_evidence_bound(self):
        repo_id = TS.resolve_repo(self.db, self.checkout)
        tid = TS.create_task(self.db, repo_id, "production payment authorization migration",
                             level="critical")
        task = TS.get_task(self.db, tid)
        task.update(state="correcting", phase="correct", plan_revision=0,
                    approved_plan_revision=0)
        self.assertTrue(EX.edits_gated(task, self.pol, self.db),
                        "no failed-plan evidence means the correction gate fails closed")
        TS.record_attempt(self.db, tid, "att-plan-evidence", "plan", "plan",
                          "antigravity", "claude-opus-5-5")
        self.db.execute("UPDATE attempts SET status='failed' WHERE id='att-plan-evidence'")
        self.assertFalse(EX.edits_gated(task, self.pol, self.db))
        TS.record_attempt(self.db, tid, "att-prior-correct-evidence", "correct", "correct",
                          "devin", "swe-2-1-max")
        self.db.execute("UPDATE attempts SET status='failed' WHERE id='att-prior-correct-evidence'")
        self.assertTrue(EX.edits_gated(task, self.pol, self.db),
                        "a prior correction cycle is no longer initial planning evidence")
        self.db.execute("DELETE FROM attempts WHERE id='att-prior-correct-evidence'")
        TS.record_attempt(self.db, tid, "att-implement-evidence", "implement", "implement",
                          "devin", "swe-2-1-max")
        self.assertTrue(EX.edits_gated(task, self.pol, self.db))
        task["phase"] = "implement"
        self.assertTrue(EX.edits_gated(task, self.pol, self.db))


class TestDeferredAndBlocked(ExecCase):
    def test_empty_inventory_defers_not_launches(self):
        tid, action, detail = supervised_run(self.db, "implement feature", self.checkout,
                                          [], self.pol, self.launcher)
        self.assertIsNone(tid)
        self.assertEqual(action, "blocked")

    def test_unsupported_subscription_inventory_never_reaches_launcher(self):
        inv = [frontier("claude", "claude-opus-4-5", "anthropic", 0.9)]
        tid, action, detail = EX.run_task(self.db, "implement a small feature", self.checkout,
                                          inv, self.pol, self.launcher, **capacity_kwargs())
        self.assertIsNone(tid)
        self.assertEqual(action, "blocked")
        self.assertEqual(self.launched, [])

    def test_launch_failure_blocks_safely(self):
        def bad_launcher(agent, model, prompt, cwd):
            raise RuntimeError("orca exploded")
        tid, action, detail = supervised_run(self.db, "implement feature", self.checkout,
                                          self.inv, self.pol, bad_launcher)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "blocked")
        self.assertIsNone(task["owner"])
        # An unexpected exception is not a verified pre-effect failure: the
        # attempt must stay launch-ambiguous (no ended_ts) and the task may only
        # be reconciled, never silently retried.
        self.assertIn("reconcile", task["next_action"])
        self.assertIn("do not start another worker", task["next_action"])
        row = self.db.execute(
            "SELECT status, ended_ts, evidence FROM attempts WHERE task_id=?", (tid,)).fetchone()
        self.assertEqual(row["status"], "launch-ambiguous")
        self.assertIsNone(row["ended_ts"])
        evidence = json.loads(row["evidence"])
        self.assertTrue(evidence["unexpected_launch_exception"])

    def test_definite_pre_effect_launch_error_is_resumable_deferral(self):
        def bad_launcher(agent, model, prompt, cwd):
            raise launchmod.LaunchError("selector_not_found: checkout is not registered")
        tid, action, detail = supervised_run(self.db, "implement feature", self.checkout,
                                          self.inv, self.pol, bad_launcher)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "deferred")
        self.assertEqual(task["return_phase"], "research")
        self.assertIsNone(task["owner"])


class TestReadOnlySupervisionGate(ExecCase):
    def test_enforced_antigravity_research_launches_without_explicit_supervision(self):
        inv = [frontier("antigravity", "gemini-4-neon", "google", 0.9, ctx=1000000)]
        tid, action, detail = EX.run_task(self.db, "implement a small feature", self.checkout,
                                          inv, self.pol, self.launcher, **capacity_kwargs())
        self.assertIsNotNone(tid)
        self.assertEqual(action, "dispatched", detail)
        self.assertEqual(self.launched[0]["agent"], "antigravity")
        self.assertTrue(self.launched[0]["metadata"]["read_only"])
        self.assertFalse(self.launched[0]["metadata"]["supervised"])

    def test_enforced_devin_research_launches_without_explicit_supervision(self):
        with patch("subr.integrations.write_sandbox_available", return_value=True):
            tid, action, detail = EX.run_task(self.db, "implement a small feature", self.checkout,
                                              self.inv, self.pol, self.launcher, **capacity_kwargs())
        self.assertIsNotNone(tid)
        self.assertEqual(action, "dispatched", detail)
        self.assertEqual(self.launched[0]["agent"], "devin")
        self.assertTrue(self.launched[0]["metadata"]["read_only"])
        self.assertFalse(self.launched[0]["metadata"]["supervised"])
        row = self.db.execute("SELECT evidence FROM attempts WHERE task_id=?", (tid,)).fetchone()
        enforcement = json.loads(row["evidence"])["enforcement"]
        self.assertEqual(enforcement["mode"], "enforced")

    @patch("subr.integrations.write_sandbox_available", return_value=False)
    def test_unsandboxed_research_does_not_launch_without_explicit_supervision(self, _sandbox):
        tid, action, detail = EX.run_task(self.db, "implement a small feature", self.checkout,
                                          self.inv, self.pol, self.launcher, **capacity_kwargs())
        self.assertIsNotNone(tid)
        self.assertEqual(action, "deferred")
        self.assertIn("supervision", detail)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "waiting_user")
        self.assertIn("--supervised-read-only", task["next_action"])
        count = self.db.execute("SELECT COUNT(*) c FROM attempts WHERE task_id=?", (tid,)).fetchone()["c"]
        self.assertEqual(count, 0)
        self.assertEqual(self.launched, [])

        action, _ = EX.resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher, **capacity_kwargs())
        self.assertEqual(action, "held")
        self.assertEqual(self.launched, [])

        action, detail = EX.resume(self.db, TS.get_task(self.db, tid), self.checkout,
                                   self.inv, self.pol, self.launcher,
                                   allow_supervised_read_only=True, **capacity_kwargs())
        self.assertEqual(action, "dispatched")
        self.assertEqual(len(self.launched), 1)

    def test_dispatch_evidence_exists_before_launcher_is_called(self):
        observed = {}

        def observing_launcher(agent, model, prompt, cwd, **kwargs):
            task_id = self.db.execute("SELECT id FROM tasks ORDER BY created_ts DESC LIMIT 1").fetchone()["id"]
            row = self.db.execute("SELECT id, evidence FROM attempts WHERE task_id=?", (task_id,)).fetchone()
            observed.update(json.loads(row["evidence"]))
            self.launched.append({"agent": agent, "model": model, "prompt": prompt,
                                  "metadata": kwargs})
            return fake_verified_receipt(agent, model, "fake-handle", checkout=cwd,
                                         evidence_dir=kwargs.get("evidence_dir"),
                                         attempt=kwargs.get("attempt_id"))

        tid, action, detail = supervised_run(self.db, "implement a small feature", self.checkout,
                                             self.inv, self.pol, observing_launcher)
        self.assertEqual(action, "dispatched")
        for key in ("artifact", "fingerprint", "head", "model_pin", "enforcement",
                    "completion_channel", "pin_evidence"):
            self.assertIn(key, observed)
        self.assertTrue(observed["read_only"])
        self.assertEqual(observed["enforcement"]["fingerprint"], "required")
        self.assertEqual(observed["model_pin"]["method"], "exact-inventory-id")
        metadata = self.launched[-1]["metadata"]
        for key in ("artifact_path", "evidence_dir", "instructions_path", "pin_evidence_path"):
            self.assertIn(key, metadata)
        self.assertEqual(metadata["artifact_path"], observed["artifact"])
        self.assertEqual(metadata["pin_evidence_path"], observed["pin_evidence"])
        row = self.db.execute("SELECT evidence FROM attempts WHERE task_id=?", (tid,)).fetchone()
        stored = json.loads(row["evidence"])
        self.assertEqual(stored["receipt"]["handle"], "fake-handle")
        self.assertEqual(stored["artifact"], observed["artifact"])


class TestTaskInitialHead(ExecCase):
    def test_non_object_legacy_attempt_evidence_falls_back_without_crashing(self):
        tid, action, detail = self.start()
        self.assertEqual(action, "dispatched", detail)
        row = self.db.execute(
            "SELECT id FROM attempts WHERE task_id=? ORDER BY started_ts LIMIT 1",
            (tid,)).fetchone()
        self.db.execute("UPDATE attempts SET evidence=? WHERE id=?", ("[1, 2]", row["id"]))
        self.db.commit()
        self.assertIsNone(EX.task_initial_head(self.db, tid))


class TestCompletionEvidence(ExecCase):
    def test_missing_dispatch_fingerprint_is_blocking_not_passing(self):
        tid, _, _ = self.start()
        row = self.db.execute("SELECT id, evidence FROM attempts WHERE task_id=?", (tid,)).fetchone()
        evidence = json.loads(row["evidence"])
        evidence.pop("fingerprint", None)
        self.db.execute("UPDATE attempts SET evidence=? WHERE id=?",
                        (json.dumps(evidence), row["id"]))
        self.db.commit()
        task = TS.get_task(self.db, tid)
        self.artifact(task, "research")
        action, detail = supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        self.assertEqual(action, "integrity-violation")
        self.assertIn("fingerprint", detail)

    def test_success_with_failing_check_is_self_contradictory(self):
        tid, _, _ = self.start()
        task = TS.get_task(self.db, tid)
        self.artifact(task, "research", status="success",
                      checks=[{"name": "tests", "result": "fail", "test": "test_x"}])
        action, detail = supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        self.assertEqual(action, "invalid-artifact")
        self.assertIn("contradicts", detail)

    def test_wrong_role_is_rejected(self):
        tid, _, _ = self.start()
        task = TS.get_task(self.db, tid)
        self.artifact(task, "plan")
        action, detail = supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        self.assertEqual(action, "invalid-artifact")
        self.assertIn("role mismatch", detail)
        self.assertEqual(TS.get_task(self.db, tid)["state"], "blocked")
        calls = len(self.launched)
        action, _ = supervised_resume(self.db, TS.get_task(self.db, tid), self.checkout,
                                      self.inv, self.pol, self.launcher)
        self.assertEqual(action, "held")
        self.assertEqual(len(self.launched), calls)

    def test_malformed_artifact_blocks_instead_of_waiting_forever(self):
        tid, _, _ = self.start()
        row = self.db.execute("SELECT evidence FROM attempts WHERE task_id=?", (tid,)).fetchone()
        evidence = json.loads(row["evidence"])
        with open(evidence["artifact"], "w") as f:
            f.write("{not valid json")
        old = time.time() - 10
        os.utime(evidence["artifact"], (old, old))
        task = TS.get_task(self.db, tid)
        action, detail = supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        self.assertEqual(action, "invalid-artifact")
        self.assertIn("not valid JSON", detail)
        self.assertEqual(TS.get_task(self.db, tid)["state"], "blocked")
        calls = len(self.launched)
        action, _ = supervised_resume(self.db, TS.get_task(self.db, tid), self.checkout,
                                      self.inv, self.pol, self.launcher)
        self.assertEqual(action, "held")
        self.assertEqual(len(self.launched), calls)

    def test_non_utf8_artifact_blocks_instead_of_crashing_resume(self):
        tid, _, _ = self.start()
        row = self.db.execute("SELECT evidence FROM attempts WHERE task_id=?", (tid,)).fetchone()
        evidence = json.loads(row["evidence"])
        with open(evidence["artifact"], "wb") as f:
            f.write(b"\xff\xfe\x00")
        old = time.time() - 10
        os.utime(evidence["artifact"], (old, old))
        task = TS.get_task(self.db, tid)
        action, detail = supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        self.assertEqual(action, "invalid-artifact")
        self.assertIn("not valid JSON", detail)
        self.assertEqual(TS.get_task(self.db, tid)["state"], "blocked")

    def test_fifo_artifact_blocks_instead_of_hanging_resume(self):
        tid, _, _ = self.start()
        row = self.db.execute("SELECT evidence FROM attempts WHERE task_id=?", (tid,)).fetchone()
        evidence = json.loads(row["evidence"])
        if not hasattr(os, "mkfifo"):
            self.skipTest("FIFOs unavailable")
        os.mkfifo(evidence["artifact"])
        old = time.time() - 10
        os.utime(evidence["artifact"], (old, old))
        task = TS.get_task(self.db, tid)
        action, detail = supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        self.assertEqual(action, "invalid-artifact")
        self.assertIn("not valid JSON", detail)
        self.assertEqual(TS.get_task(self.db, tid)["state"], "blocked")

    def test_excessively_nested_artifact_blocks_instead_of_crashing_resume(self):
        tid, _, _ = self.start()
        row = self.db.execute("SELECT evidence FROM attempts WHERE task_id=?", (tid,)).fetchone()
        evidence = json.loads(row["evidence"])
        depth = 2000
        with open(evidence["artifact"], "w") as f:
            f.write("[" * depth + "]" * depth)
        old = time.time() - 10
        os.utime(evidence["artifact"], (old, old))
        task = TS.get_task(self.db, tid)
        action, detail = supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        self.assertEqual(action, "invalid-artifact")
        self.assertTrue("not valid JSON" in detail or "artifact is not a JSON object" in detail,
                        detail)
        self.assertEqual(TS.get_task(self.db, tid)["state"], "blocked")

    def test_fresh_malformed_artifact_waits_as_a_possible_partial_write(self):
        tid, _, _ = self.start()
        row = self.db.execute("SELECT evidence FROM attempts WHERE task_id=?", (tid,)).fetchone()
        evidence = json.loads(row["evidence"])
        with open(evidence["artifact"], "w") as f:
            f.write("{not valid json")
        task = TS.get_task(self.db, tid)
        action, detail = supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        self.assertEqual(action, "waiting")
        self.assertIn("malformed result artifact", detail)
        self.assertNotEqual(TS.get_task(self.db, tid)["state"], "blocked")

    def test_artifact_predating_dispatch_is_rejected(self):
        tid, _, _ = self.start()
        task = TS.get_task(self.db, tid)
        self.artifact(task, "research")
        row = self.db.execute("SELECT id, evidence FROM attempts WHERE task_id=?", (tid,)).fetchone()
        evidence = json.loads(row["evidence"])
        target = evidence["artifact"]
        old = float(evidence["dispatch_ts"]) - 10
        os.utime(target, (old, old))
        action, detail = supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        self.assertEqual(action, "invalid-artifact")
        self.assertIn("predates", detail)

    def test_artifact_mtime_inside_filesystem_timestamp_granularity_is_not_stale(self):
        target = os.path.join(self.tmp, "att-time.result.json")
        with open(target, "w") as f:
            f.write("{}")
        dispatch_ts = 2000.9
        os.utime(target, (2000.0, 2000.0))
        problems = EX.artifact_file_problems(
            target, target, {"started_ts": dispatch_ts},
            {"artifact": target, "dispatch_ts": dispatch_ts})
        self.assertNotIn("result artifact predates this dispatch", problems)

    def test_receipt_alone_is_not_completion(self):
        tid, _, _ = self.start()
        row = self.db.execute("SELECT evidence FROM attempts WHERE task_id=?", (tid,)).fetchone()
        evidence = json.loads(row["evidence"])
        self.assertIn("receipt", evidence)
        task = TS.get_task(self.db, tid)
        action, detail = supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        self.assertEqual(action, "waiting")

    def test_missing_catalog_pin_evidence_blocks_completion(self):
        tid, _, _ = self.start()
        row = self.db.execute("SELECT id, evidence FROM attempts WHERE task_id=?", (tid,)).fetchone()
        evidence = json.loads(row["evidence"])
        evidence["receipt"].pop("model_verification", None)
        with open(evidence["pin_evidence"]) as f:
            stored_pin = json.load(f)
        stored_pin.pop("verification", None)
        with open(evidence["pin_evidence"], "w") as f:
            json.dump(stored_pin, f)
        self.db.execute("UPDATE attempts SET evidence=? WHERE id=?",
                        (json.dumps(evidence), row["id"]))
        self.db.commit()
        task = TS.get_task(self.db, tid)
        self.artifact(task, "research")
        action, detail = supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        self.assertEqual(action, "pin-unverified")
        self.assertIn("catalog", detail)
        self.assertEqual(TS.get_task(self.db, tid)["state"], "blocked")
        status = self.db.execute("SELECT status FROM attempts WHERE id=?", (row["id"],)).fetchone()["status"]
        self.assertEqual(status, "pin-unverified")

    def test_fifo_instructions_block_pin_verification_instead_of_hanging(self):
        tid, _, _ = self.start()
        row = self.db.execute("SELECT id, evidence FROM attempts WHERE task_id=?", (tid,)).fetchone()
        evidence = json.loads(row["evidence"])
        if not hasattr(os, "mkfifo"):
            self.skipTest("FIFOs unavailable")
        os.unlink(evidence["instructions"])
        os.mkfifo(evidence["instructions"])
        task = TS.get_task(self.db, tid)
        self.artifact(task, "research")
        action, detail = supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        self.assertEqual(action, "pin-unverified")
        self.assertIn("instructions", detail)
        self.assertEqual(TS.get_task(self.db, tid)["state"], "blocked")

    def test_receipt_does_not_replace_prelaunch_pin_file(self):
        tid, _, _ = self.start()
        row = self.db.execute("SELECT id, evidence FROM attempts WHERE task_id=?", (tid,)).fetchone()
        evidence = json.loads(row["evidence"])
        os.remove(evidence["pin_evidence"])
        task = TS.get_task(self.db, tid)
        self.artifact(task, "research")
        action, detail = supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        self.assertEqual(action, "pin-unverified")
        self.assertIn("pre-launch pin evidence", detail)
        self.assertEqual(TS.get_task(self.db, tid)["state"], "blocked")

    def test_pin_file_hash_is_checked_even_when_receipt_has_catalog_evidence(self):
        tid, _, _ = self.start()
        row = self.db.execute("SELECT id, evidence FROM attempts WHERE task_id=?", (tid,)).fetchone()
        evidence = json.loads(row["evidence"])
        with open(evidence["pin_evidence"]) as f:
            stored = json.load(f)
        stored["prompt_sha256"] = "0" * 64
        with open(evidence["pin_evidence"], "w") as f:
            json.dump(stored, f)
        task = TS.get_task(self.db, tid)
        self.artifact(task, "research")
        action, detail = supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        self.assertEqual(action, "pin-unverified")
        self.assertIn("instructions", detail)
        self.assertEqual(TS.get_task(self.db, tid)["state"], "blocked")

    def test_pin_file_attempt_and_checkout_binding_is_checked(self):
        for field, bad in (("attempt_id", "att-other"), ("checkout", "/elsewhere")):
            with self.subTest(field=field):
                tid, _, _ = self.start()
                row = self.db.execute("SELECT id, evidence FROM attempts WHERE task_id=?", (tid,)).fetchone()
                evidence = json.loads(row["evidence"])
                with open(evidence["pin_evidence"]) as f:
                    stored = json.load(f)
                stored[field] = bad
                with open(evidence["pin_evidence"], "w") as f:
                    json.dump(stored, f)
                task = TS.get_task(self.db, tid)
                self.artifact(task, "research")
                action, detail = supervised_resume(
                    self.db, task, self.checkout, self.inv, self.pol, self.launcher)
                self.assertEqual(action, "pin-unverified")
                self.assertIn(field.replace("_", " "), detail)
                self.assertEqual(TS.get_task(self.db, tid)["state"], "blocked")

    def test_fallback_pin_file_must_bind_to_attempt_instructions(self):
        tid, _, _ = self.start()
        row = self.db.execute("SELECT id, agent, model, evidence FROM attempts WHERE task_id=?",
                              (tid,)).fetchone()
        evidence = json.loads(row["evidence"])
        verification = dict(evidence["receipt"]["model_verification"])
        with open(evidence["pin_evidence"], "w") as f:
            json.dump({"schema": 1, "agent": row["agent"], "model": row["model"],
                       "attempt_id": row["id"], "checkout": os.path.realpath(self.checkout),
                       "prompt_sha256": "0" * 64, "verification": verification}, f)
        evidence.pop("receipt", None)
        _, _, problem = EX.completion_catalog_pin(row, evidence, self.checkout)
        self.assertIsNotNone(problem)
        self.assertIn("instructions", problem)

    def test_unverifiable_runtime_pin_blocks_completion(self):
        tid, _, _ = self.start()
        task = TS.get_task(self.db, tid)
        self.artifact(task, "research")

        def unsupported_auditor(agent, model, prompt, checkout, runtime, expected_pin=None):
            return {"status": "unsupported", "reason": "runtime journal unavailable"}

        action, detail = EX.resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher,
                                   allow_supervised_read_only=True, pin_auditor=unsupported_auditor, **capacity_kwargs())
        self.assertEqual(action, "pin-unverified")
        self.assertIn("runtime journal", detail)
        self.assertEqual(TS.get_task(self.db, tid)["state"], "blocked")

    def test_runtime_pin_mismatch_blocks_even_before_artifact(self):
        tid, _, _ = self.start()
        task = TS.get_task(self.db, tid)

        def mismatching_auditor(agent, model, prompt, checkout, runtime, expected_pin=None):
            raise launchmod.PinMismatchError("stream reports wrong-model")

        action, detail = EX.resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher,
                                   allow_supervised_read_only=True, pin_auditor=mismatching_auditor, **capacity_kwargs())
        self.assertEqual(action, "pin-mismatch")
        self.assertIn("wrong-model", detail)
        self.assertEqual(TS.get_task(self.db, tid)["state"], "blocked")

    def test_pending_runtime_pin_waits_without_accepting_artifact(self):
        tid, _, _ = self.start()
        task = TS.get_task(self.db, tid)
        self.artifact(task, "research")

        def pending_auditor(agent, model, prompt, checkout, runtime, expected_pin=None):
            return {"status": "pending", "reason": "runtime journal not visible yet"}

        action, detail = EX.resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher,
                                   allow_supervised_read_only=True, pin_auditor=pending_auditor, **capacity_kwargs())
        self.assertEqual(action, "waiting")
        self.assertIn("runtime model pin", detail)
        row = self.db.execute("SELECT status FROM attempts WHERE task_id=?", (tid,)).fetchone()
        self.assertEqual(row["status"], "dispatched")
        self.assertEqual(TS.get_task(self.db, tid)["state"], "researching")

    def test_runtime_pin_mismatch_blocks_for_human_review(self):
        tid, _, _ = self.start()
        task = TS.get_task(self.db, tid)
        self.artifact(task, "research")

        def mismatching_auditor(agent, model, prompt, checkout, runtime, expected_pin=None):
            raise launchmod.PinMismatchError("observed wrong-model")

        action, detail = EX.resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher,
                                   allow_supervised_read_only=True, pin_auditor=mismatching_auditor, **capacity_kwargs())
        self.assertEqual(action, "pin-mismatch")
        self.assertIn("wrong-model", detail)
        self.assertEqual(TS.get_task(self.db, tid)["state"], "blocked")
        row = self.db.execute("SELECT status FROM attempts WHERE task_id=?", (tid,)).fetchone()
        self.assertEqual(row["status"], "pin-mismatch")

    def test_antigravity_completion_waits_for_then_verifies_stream_init(self):
        inv = [frontier("antigravity", "gemini-4-neon", "google", 0.9, ctx=1000000)]
        tid, action, detail = EX.run_task(self.db, "implement a small feature", self.checkout,
                                          inv, self.pol, self.launcher, **capacity_kwargs())
        self.assertEqual(action, "dispatched", detail)
        row = self.db.execute("SELECT id, evidence FROM attempts WHERE task_id=?", (tid,)).fetchone()
        evidence = json.loads(row["evidence"])
        stream = os.path.join(evidence["evidence_dir"], row["id"] + ".agy-stream.jsonl")
        evidence["receipt"]["runtime_pin"] = {
            "method": "agy-stream-json-init", "status": "pending",
            "pin": "gemini-4-neon-high", "stream_log": stream,
        }
        self.db.execute("UPDATE attempts SET evidence=? WHERE id=?",
                        (json.dumps(evidence), row["id"]))
        self.db.commit()
        task = TS.get_task(self.db, tid)
        self.artifact(task, "research")

        action, detail = EX.resume(self.db, task, self.checkout, inv, self.pol, self.launcher, **capacity_kwargs())
        self.assertEqual(action, "waiting")
        self.assertIn("stream-json", detail)

        with open(stream, "w") as f:
            f.write(json.dumps({"event": "init", "conversation_id": "conv-test",
                                "init": {"cwd": self.checkout, "model": "gemini-4-neon-high",
                                         "permission_mode": "request-review", "tools": []}}) + "\n")
        action, detail = EX.resume(self.db, TS.get_task(self.db, tid), self.checkout,
                                   inv, self.pol, self.launcher, **capacity_kwargs())
        self.assertEqual(action, "phase-complete", detail)
        row = self.db.execute("SELECT evidence, status FROM attempts WHERE id=?", (row["id"],)).fetchone()
        stored = json.loads(row["evidence"])
        self.assertEqual(stored["receipt"]["runtime_pin"]["status"], "verified")
        self.assertEqual(stored["receipt"]["runtime_pin"]["observed_model"], "gemini-4-neon-high")

    def test_readonly_prompt_bounds_external_reads_and_requires_artifact_after_denial(self):
        """Regression: headless read-only workers must not probe unsupplied
        sibling/outside paths, where an auto-denied read can end the turn
        before the coordinator receives any result artifact."""
        path = os.path.join(self.checkout, "instructions.md")
        prompt = EX.write_instructions(
            path, "review the supplied diff", "/tmp/result.json", "review", True,
            task_id="task-x", attempt_id="att-x", phase="review")
        self.assertIn("checkout plus coordinator-protected input references", prompt)
        self.assertIn("Do not probe sibling repositories or other outside paths", prompt)
        self.assertIn("permission denial is never a reason to finish without writing", prompt)
        self.assertIn("record the limitation or exclusion", prompt)

    def test_review_prompt_contains_coordinator_computed_diff(self):
        tid, _, _ = self.start()
        for role in ("research", "plan"):
            task = TS.get_task(self.db, tid)
            self.artifact(task, role)
            supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        with open(os.path.join(self.checkout, "a.py"), "a") as f:
            f.write("feature = True\n")
        task = TS.get_task(self.db, tid)
        self.artifact(task, "implement", checks=[{"name": "tests", "result": "pass"}])
        supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        review_prompt = self.launched[-1]["prompt"]
        self.assertIn("+feature = True", review_prompt)
        self.assertNotIn("reviewer reads the actual diff", review_prompt)

    def test_review_prompt_includes_committed_implementation_diff_from_task_base(self):
        tid, action, detail = self.start()
        self.assertEqual(action, "dispatched", detail)
        base = subprocess.run(["git", "-C", self.checkout, "rev-parse", "HEAD"],
                              check=True, capture_output=True, text=True).stdout.strip()
        for role in ("research", "plan"):
            task = TS.get_task(self.db, tid)
            self.artifact(task, role)
            supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        with open(os.path.join(self.checkout, "a.py"), "a") as f:
            f.write("committed_feature = True\n")
        subprocess.run(["git", "-C", self.checkout, "add", "a.py"], check=True)
        subprocess.run(["git", "-C", self.checkout, "commit", "-qm", "implementation"], check=True)
        task = TS.get_task(self.db, tid)
        self.artifact(task, "implement", checks=[{"name": "tests", "result": "pass"}])
        action, detail = supervised_resume(
            self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        self.assertIn("next: dispatched", detail)
        review_prompt = self.launched[-1]["prompt"]
        self.assertIn("+committed_feature = True", review_prompt)
        row = self.db.execute(
            "SELECT evidence FROM attempts WHERE task_id=? AND role='review' "
            "ORDER BY started_ts DESC LIMIT 1", (tid,)).fetchone()
        scope = json.loads(row["evidence"]).get("review_scope") or {}
        self.assertEqual(scope.get("base_head"), base)
        self.assertIn("a.py", scope.get("review_files") or [])

    def test_oversized_review_diff_is_a_protected_accessible_reference(self):
        old_pol = self.pol
        self.pol = dict(self.pol)
        self.pol["brief_budget_tokens"] = 250
        try:
            tid, action, detail = self.start()
            self.assertEqual(action, "dispatched", detail)
            for role in ("research", "plan"):
                task = TS.get_task(self.db, tid)
                self.artifact(task, role)
                supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
            marker = "HUGE_DIFF_MARKER_" + ("x" * 5000)
            with open(os.path.join(self.checkout, "a.py"), "a") as f:
                f.write(marker + "\n")
            task = TS.get_task(self.db, tid)
            self.artifact(task, "implement", checks=[{"name": "tests", "result": "pass"}])
            supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        finally:
            self.pol = old_pol
        review = self.launched[-1]
        self.assertNotIn(marker, review["prompt"])
        self.assertIn("coordinator-generated diff", review["prompt"])
        self.assertIn("historical context", review["prompt"])
        self.assertIn("read-only shell inspection", review["prompt"])
        protected = review["metadata"].get("protected_paths") or []
        self.assertTrue(protected)
        diff_path = next((p for p in protected if p.endswith(".diff.patch")), None)
        self.assertIsNotNone(diff_path)
        self.assertFalse(EX.path_within(diff_path, self.checkout))
        with open(diff_path) as f:
            self.assertIn(marker, f.read())

    def test_mandatory_brief_overflow_blocks_with_size_explanation_before_launch(self):
        old_pol = self.pol
        self.pol = dict(self.pol)
        self.pol["brief_budget_tokens"] = 2
        try:
            tid, action, detail = self.start()
        finally:
            self.pol = old_pol
        self.assertIsNotNone(tid)
        self.assertEqual(action, "deferred")
        self.assertIn("context", detail)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "deferred")
        self.assertIn("context", task["next_action"])
        self.assertEqual(self.launched, [])

    def test_readonly_evidence_inside_checkout_blocks_before_launch(self):
        inside_root = os.path.join(self.checkout, "orchestrator")
        tid, action, detail = EX.run_task(
            self.db, "implement a small feature", self.checkout, self.inv, self.pol,
            self.launcher, root=inside_root, allow_supervised_read_only=True, **capacity_kwargs())
        self.assertIsNotNone(tid)
        self.assertEqual(action, "deferred")
        self.assertIn("outside the checkout", detail)
        self.assertEqual(TS.get_task(self.db, tid)["state"], "deferred")
        self.assertEqual(self.launched, [])
        count = self.db.execute("SELECT COUNT(*) c FROM attempts WHERE task_id=?", (tid,)).fetchone()["c"]
        self.assertEqual(count, 0)


class TestLostLaunchReceipts(ExecCase):
    def ambiguous_start(self):
        calls = []

        def ambiguous(agent, model, prompt, cwd, **kwargs):
            calls.append((agent, model))
            raise launchmod.AmbiguousLaunch("receipt lost", recovery={"kind": "test-recovery"})

        tid, action, detail = supervised_run(self.db, "implement a small feature", self.checkout,
                                             self.inv, self.pol, ambiguous)
        return tid, calls

    def test_ambiguous_launch_blocks_and_recovers_without_duplicate_dispatch(self):
        tid, calls = self.ambiguous_start()
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "blocked")
        row = self.db.execute("SELECT id, status, evidence FROM attempts WHERE task_id=?", (tid,)).fetchone()
        self.assertEqual(row["status"], "launch-ambiguous")

        action, detail = EX.resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher,
                                   allow_supervised_read_only=True, **capacity_kwargs())
        self.assertEqual(action, "ambiguous-launch")
        self.assertEqual(len(calls), 1)

        recovered = []

        def recovery(rec, checkout):
            recovered.append(rec)
            return fake_verified_receipt("devin", "swe-2-1-high", "handle-1", checkout=self.checkout)

        action, detail = EX.resume(self.db, TS.get_task(self.db, tid), self.checkout,
                                   self.inv, self.pol, self.launcher,
                                   allow_supervised_read_only=True,
                                   recovery_launcher=recovery, **capacity_kwargs())
        self.assertEqual(action, "waiting")
        self.assertEqual(len(recovered), 1)
        self.assertEqual(len(calls), 1)  # no duplicate fresh launch
        row = self.db.execute("SELECT status, evidence FROM attempts WHERE task_id=?", (tid,)).fetchone()
        self.assertEqual(row["status"], "dispatched")
        self.assertEqual(json.loads(row["evidence"])["receipt"]["handle"], "handle-1")
        self.assertEqual(TS.get_task(self.db, tid)["state"], "researching")

    def test_recovered_receipt_can_reconstruct_runtime_evidence_from_attempt_metadata(self):
        tid, _, _ = self.start()
        row = self.db.execute("SELECT id, agent, model, evidence FROM attempts WHERE task_id=?",
                              (tid,)).fetchone()
        evidence = json.loads(row["evidence"])
        verification = dict(evidence["receipt"]["model_verification"])
        with open(evidence["instructions"], "rb") as f:
            prompt_hash = hashlib.sha256(f.read()).hexdigest()
        with open(evidence["pin_evidence"], "w") as f:
            json.dump({"schema": 1, "agent": row["agent"], "model": row["model"],
                       "attempt_id": row["id"], "checkout": os.path.realpath(self.checkout),
                       "prompt_sha256": prompt_hash, "verification": verification}, f)
        evidence.pop("receipt", None)
        evidence["recovery"] = {"kind": "terminal-title", "title": "subr-lost"}
        self.db.execute("UPDATE attempts SET evidence=? WHERE id=?",
                        (json.dumps(evidence), row["id"]))
        self.db.commit()
        task = TS.get_task(self.db, tid)
        self.artifact(task, "research")

        def recovery(rec, checkout):
            return {"handle": "recovered-handle", "format": "fake-recovery"}

        seen = []

        def auditor(agent, model, prompt, checkout, runtime, expected_pin=None):
            seen.append(dict(runtime))
            return {"status": "verified", "pin": expected_pin, "observed_model": expected_pin}

        action, detail = EX.resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher,
                                   allow_supervised_read_only=True,
                                   recovery_launcher=recovery, pin_auditor=auditor, **capacity_kwargs())
        self.assertEqual(action, "phase-complete", detail)
        self.assertEqual(seen[0]["method"], "devin-session-db")
        self.assertEqual(seen[0]["pin"], row["model"])

    def test_antigravity_hard_crash_recovers_pin_and_stream_from_attempt_metadata(self):
        inv = [frontier("antigravity", "gemini-4-neon", "google", 0.9, ctx=1000000)]
        tid, action, detail = EX.run_task(self.db, "implement a small feature", self.checkout,
                                          inv, self.pol, self.launcher, **capacity_kwargs())
        self.assertEqual(action, "dispatched", detail)
        row = self.db.execute("SELECT id, agent, model, evidence FROM attempts WHERE task_id=?",
                              (tid,)).fetchone()
        evidence = json.loads(row["evidence"])
        verification = dict(evidence["receipt"]["model_verification"])
        with open(evidence["instructions"], "rb") as f:
            prompt_hash = hashlib.sha256(f.read()).hexdigest()
        with open(evidence["pin_evidence"], "w") as f:
            json.dump({"schema": 1, "agent": row["agent"], "model": row["model"],
                       "attempt_id": row["id"], "checkout": os.path.realpath(self.checkout),
                       "prompt_sha256": prompt_hash, "verification": verification}, f)
        stream = os.path.join(evidence["evidence_dir"], row["id"] + ".agy-stream.jsonl")
        with open(stream, "w") as f:
            f.write(json.dumps({"event": "init", "conversation_id": "conv-crash",
                                "init": {"cwd": self.checkout, "model": "gemini-4-neon-high",
                                         "permission_mode": "request-review", "tools": []}}) + "\n")
        evidence.pop("receipt", None)
        evidence["recovery"] = {"kind": "terminal-title", "title": "subr-" + row["id"]}
        reconstructed = EX.completion_runtime_pin(row, evidence, expected_pin="gemini-4-neon-high")
        self.assertEqual(
            reconstructed["sandbox_profile"],
            os.path.join(evidence["evidence_dir"], row["id"] + ".agy-sandbox.sb"))
        self.db.execute("UPDATE attempts SET evidence=? WHERE id=?",
                        (json.dumps(evidence), row["id"]))
        self.db.commit()
        task = TS.get_task(self.db, tid)
        self.artifact(task, "research")

        def recovery(rec, checkout):
            return {"handle": "recovered-handle", "format": "fake-recovery"}

        action, detail = EX.resume(self.db, task, self.checkout, inv, self.pol, self.launcher,
                                   recovery_launcher=recovery, **capacity_kwargs())
        self.assertEqual(action, "phase-complete", detail)
        row = self.db.execute("SELECT evidence FROM attempts WHERE id=?", (row["id"],)).fetchone()
        stored = json.loads(row["evidence"])
        self.assertEqual(stored["receipt"]["runtime_pin"]["status"], "verified")
        self.assertEqual(stored["receipt"]["runtime_pin"]["observed_model"], "gemini-4-neon-high")

    def test_missing_receipt_without_artifact_is_recovered_instead_of_waiting_forever(self):
        tid, _, _ = self.start()
        row = self.db.execute("SELECT id, evidence FROM attempts WHERE task_id=?", (tid,)).fetchone()
        evidence = json.loads(row["evidence"])
        evidence.pop("receipt", None)
        self.db.execute("UPDATE attempts SET evidence=? WHERE id=?",
                        (json.dumps(evidence), row["id"]))
        self.db.commit()
        task = TS.get_task(self.db, tid)

        recovered = []

        def recovery(rec, checkout):
            recovered.append(rec)
            return fake_verified_receipt("devin", "swe-2-1-high", "recovered-handle", checkout=self.checkout)

        action, detail = EX.resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher,
                                   allow_supervised_read_only=True,
                                   recovery_launcher=recovery, **capacity_kwargs())
        self.assertEqual(action, "waiting", detail)
        self.assertIn("recovered", detail)
        self.assertEqual(len(recovered), 1)
        row = self.db.execute("SELECT status, evidence FROM attempts WHERE id=?", (row["id"],)).fetchone()
        self.assertEqual(row["status"], "dispatched")
        self.assertEqual(json.loads(row["evidence"])["receipt"]["handle"], "recovered-handle")

    def test_artifact_with_missing_receipt_is_reconciled_before_acceptance(self):
        tid, _, _ = self.start()
        row = self.db.execute("SELECT id, evidence FROM attempts WHERE task_id=?", (tid,)).fetchone()
        evidence = json.loads(row["evidence"])
        evidence.pop("receipt", None)
        self.db.execute("UPDATE attempts SET evidence=? WHERE id=?",
                        (json.dumps(evidence), row["id"]))
        self.db.commit()
        task = TS.get_task(self.db, tid)
        self.artifact(task, "research")

        recovered = []

        def recovery(rec, checkout):
            recovered.append(rec)
            return fake_verified_receipt("devin", "swe-2-1-high", "recovered-handle", checkout=self.checkout)

        action, detail = EX.resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher,
                                   allow_supervised_read_only=True,
                                   recovery_launcher=recovery, **capacity_kwargs())
        self.assertEqual(len(recovered), 1)
        self.assertEqual(action, "phase-complete")
        self.assertEqual(TS.get_task(self.db, tid)["state"], "planning")

    def test_artifact_with_missing_receipt_and_no_recovery_is_not_accepted(self):
        tid, _, _ = self.start()
        row = self.db.execute("SELECT id, evidence FROM attempts WHERE task_id=?", (tid,)).fetchone()
        evidence = json.loads(row["evidence"])
        evidence.pop("receipt", None)
        self.db.execute("UPDATE attempts SET evidence=? WHERE id=?",
                        (json.dumps(evidence), row["id"]))
        self.db.commit()
        task = TS.get_task(self.db, tid)
        self.artifact(task, "research")
        action, detail = EX.resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher,
                                   allow_supervised_read_only=True, **capacity_kwargs())
        self.assertEqual(action, "ambiguous-launch")
        self.assertEqual(TS.get_task(self.db, tid)["state"], "researching")


REAL_EXHAUSTION_ERROR = ("5-hour third-party usage limit reached. Switch to Gemini models "
                         "or wait for your limit to reset. Resets in 4h47m24s. "
                         "(response may be truncated)")


def agy_init_event(checkout, model="gemini-4-neon-high"):
    return {"event": "init", "conversation_id": "conv-test",
            "init": {"cwd": checkout, "model": model, "permission_mode": "request-review",
                     "tools": []}}


def agy_result_error(error):
    return {"event": "result", "result": {
        "conversation_id": "conv-test", "status": "ERROR", "error": error,
        "finished_reason": "error", "response": "", "num_turns": 1, "duration_seconds": 10.0,
        "usage": {"input_tokens": 500, "output_tokens": 10, "thinking_tokens": 0,
                  "cache_read_tokens": 0, "total_tokens": 510}}}


def agy_result_success():
    return {"event": "result", "result": {
        "conversation_id": "conv-test", "status": "SUCCESS", "response": "done",
        "num_turns": 2, "duration_seconds": 30.0,
        "usage": {"input_tokens": 900, "output_tokens": 100, "thinking_tokens": 0,
                  "cache_read_tokens": 0, "total_tokens": 1000}}}


def probe_state(state, **extra):
    def probe(receipt, evidence, checkout):
        return {"state": state, **extra}
    return probe


class TestTerminalOutcomeResume(ExecCase):
    """3.3: terminal outcomes are reconciled before the artifact-wait path."""

    def start_agy(self):
        inv = [frontier("antigravity", "gemini-4-neon", "google", 0.9, ctx=1000000)]
        tid, action, detail = EX.run_task(self.db, "implement a small feature", self.checkout,
                                          inv, self.pol, self.launcher,
                                          allow_supervised_read_only=True, **capacity_kwargs())
        self.assertEqual(action, "dispatched", detail)
        row = self.db.execute(
            "SELECT id, evidence FROM attempts WHERE task_id=?", (tid,)).fetchone()
        evidence = json.loads(row["evidence"])
        return tid, inv, row, evidence

    def start_devin(self):
        inv = [swe("swe-2-1-high", "high")]
        tid, action, detail = EX.run_task(self.db, "implement a small feature", self.checkout,
                                          inv, self.pol, self.launcher,
                                          allow_supervised_read_only=True, **capacity_kwargs())
        self.assertEqual(action, "dispatched", detail)
        row = self.db.execute(
            "SELECT id, evidence FROM attempts WHERE task_id=?", (tid,)).fetchone()
        return tid, inv, row, json.loads(row["evidence"])

    def write_stream(self, row, evidence, events, age_seconds=None):
        path = evidence["receipt"]["runtime_pin"]["stream_log"]
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            for event in events:
                f.write(json.dumps(event) + "\n")
        if age_seconds:
            old = time.time() - age_seconds
            os.utime(path, (old, old))
        return path

    def resume(self, tid, inv, **extra):
        task = TS.get_task(self.db, tid)
        kwargs = {**capacity_kwargs(), **extra}
        return EX.resume(self.db, task, self.checkout, inv, self.pol, self.launcher,
                         allow_supervised_read_only=True, **kwargs)

    def attempt_row(self, tid):
        return self.db.execute(
            "SELECT id, status, usage, evidence FROM attempts WHERE task_id=?", (tid,)).fetchone()

    def test_active_worker_without_artifact_waits_without_duplicate(self):
        tid, inv, row, evidence = self.start_agy()
        self.write_stream(row, evidence, [agy_init_event(self.checkout)])
        action, detail = self.resume(tid, inv, terminal_probe=probe_state("running"))
        self.assertEqual(action, "waiting")
        self.assertEqual(len(self.launched), 1)
        action, _ = self.resume(tid, inv, terminal_probe=probe_state("running"))
        self.assertEqual(action, "waiting")
        self.assertEqual(len(self.launched), 1)
        self.assertEqual(self.attempt_row(tid)["status"], "dispatched")

    def test_terminal_failure_without_artifact_closes_and_blocks(self):
        tid, inv, row, evidence = self.start_agy()
        self.write_stream(row, evidence, [agy_init_event(self.checkout),
                                          agy_result_error("provider exploded")])
        with TS.write_transaction(self.db):
            self.db.execute("UPDATE tasks SET return_phase='review' WHERE id=?", (tid,))
        action, detail = self.resume(tid, inv, terminal_probe=probe_state("running"))
        self.assertEqual(action, "terminal-failure")
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "blocked")
        self.assertIsNone(task["return_phase"])
        self.assertIn("provider exploded", task["next_action"])
        attempt = self.attempt_row(tid)
        self.assertEqual(attempt["status"], "terminal-failure")
        self.assertEqual(task["corrections_total"], 0)
        # never replaced, never re-closed
        action, _ = self.resume(tid, inv, terminal_probe=probe_state("running"))
        self.assertEqual(len(self.launched), 1)

    def close_terminal_failure(self):
        tid, inv, row, evidence = self.start_agy()
        self.write_stream(row, evidence, [agy_init_event(self.checkout),
                                          agy_result_error("provider exploded")])
        action, detail = self.resume(tid, inv, terminal_probe=probe_state("running"))
        self.assertEqual(action, "terminal-failure", detail)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "blocked")
        return tid, inv, row, task

    def test_operator_reactivation_reenters_terminal_failure_phase_and_records_evidence(self):
        tid, inv, row, task = self.close_terminal_failure()
        reactivated = EX.reactivate_terminal_failure(
            self.db, task, self.checkout, note="operator inspected terminal: process died before any tool action",
            confirm_zero_effect=True)
        self.assertEqual(reactivated["state"], EX.active_state_for_role(reactivated["phase"]))
        self.assertIn(reactivated["phase"], ("research", "plan"))
        self.assertIsNone(reactivated["return_phase"])
        event = self.db.execute(
            "SELECT actor, kind, data FROM events WHERE task_id=? ORDER BY id DESC LIMIT 1",
            (tid,)).fetchone()
        self.assertEqual(event["kind"], "operator-reactivation")
        self.assertEqual(event["actor"], "user")
        data = json.loads(event["data"])
        self.assertEqual(data["attempt_id"], row["id"])
        self.assertTrue(data["machine_checks"]["artifact_absent"])
        self.assertTrue(data["machine_checks"]["checkout_unchanged"])
        self.assertEqual(data["machine_checks"]["mutation_scan"], "empty")
        self.assertTrue(data["operator_attestation"]["zero_effect_confirmed"])
        before = len(self.launched)
        supervised_resume(self.db, reactivated, self.checkout, inv, self.pol, self.launcher)
        self.assertEqual(len(self.launched), before + 1)

    def test_reactivation_tolerates_stale_return_phase_from_a_superseded_phase(self):
        tid, inv, row, task = self.close_terminal_failure()
        with TS.write_transaction(self.db):
            self.db.execute("UPDATE tasks SET return_phase='review' WHERE id=?", (tid,))
        task = TS.get_task(self.db, tid)
        reactivated = EX.reactivate_terminal_failure(
            self.db, task, self.checkout, note="legacy stale return_phase inspected; process died before effect",
            confirm_zero_effect=True)
        self.assertIsNone(reactivated["return_phase"])
        self.assertEqual(reactivated["state"], EX.active_state_for_role(reactivated["phase"]))

    def test_reactivation_requires_explicit_zero_effect_confirmation_and_note(self):
        tid, inv, row, task = self.close_terminal_failure()
        with self.assertRaises(EX.OperatorReactivationError):
            EX.reactivate_terminal_failure(
                self.db, task, self.checkout, note="inspected", confirm_zero_effect=False)
        with self.assertRaises(EX.OperatorReactivationError):
            EX.reactivate_terminal_failure(
                self.db, task, self.checkout, note="   ", confirm_zero_effect=True)
        self.assertEqual(TS.get_task(self.db, tid)["state"], "blocked")
        count = self.db.execute(
            "SELECT COUNT(*) c FROM events WHERE task_id=? AND kind='operator-reactivation'",
            (tid,)).fetchone()["c"]
        self.assertEqual(count, 0)

    def test_reactivation_refuses_mutating_action_evidence(self):
        tid, inv, row, evidence = self.start_agy()
        self.write_stream(row, evidence, [
            agy_init_event(self.checkout),
            {"event": "step_update", "step_update": {
                "conversation_id": "conv-test", "step_type": "tool",
                "tool_name": "write_file", "step_index": 1, "state": "DONE"}},
            agy_result_error("provider exploded"),
        ])
        action, detail = self.resume(tid, inv, terminal_probe=probe_state("running"))
        self.assertEqual(action, "terminal-failure", detail)
        task = TS.get_task(self.db, tid)
        with self.assertRaisesRegex(EX.OperatorReactivationError, "mutating actions"):
            EX.reactivate_terminal_failure(
                self.db, task, self.checkout, note="claimed zero effect",
                confirm_zero_effect=True)
        self.assertEqual(TS.get_task(self.db, tid)["state"], "blocked")

    def test_reactivation_refuses_late_artifact_or_checkout_drift(self):
        tid, inv, row, task = self.close_terminal_failure()
        evidence = json.loads(row["evidence"])
        with open(evidence["artifact"], "w") as f:
            f.write("{}")
        with self.assertRaisesRegex(EX.OperatorReactivationError, "result artifact"):
            EX.reactivate_terminal_failure(
                self.db, task, self.checkout, note="claimed zero effect",
                confirm_zero_effect=True)
        os.unlink(evidence["artifact"])
        with open(os.path.join(self.checkout, "a.py"), "a") as f:
            f.write("x = 2\n")
        with self.assertRaisesRegex(EX.OperatorReactivationError, "fingerprint changed"):
            EX.reactivate_terminal_failure(
                self.db, task, self.checkout, note="claimed zero effect",
                confirm_zero_effect=True)

    def test_reactivation_refuses_when_not_blocked_on_terminal_failure(self):
        tid, inv, row, task = self.close_terminal_failure()
        reactivated = EX.reactivate_terminal_failure(
            self.db, task, self.checkout, note="verified zero effect",
            confirm_zero_effect=True)
        with self.assertRaisesRegex(EX.OperatorReactivationError, "not blocked"):
            EX.reactivate_terminal_failure(
                self.db, reactivated, self.checkout, note="verified again",
                confirm_zero_effect=True)

    def test_observed_exhaustion_shape_closes_capacity_exhausted_without_corrections(self):
        """Regression: verified init, then usage-limit ERROR, no artifact — must not wait forever.

        With only same-group alternatives in inventory, the failover decision is
        made (zero effect proven) but the replacement cannot be admitted: the
        task defers instead of retrying the exhausted group."""
        tid, inv, row, evidence = self.start_agy()
        self.write_stream(row, evidence, [agy_init_event(self.checkout),
                                          agy_result_error(REAL_EXHAUSTION_ERROR)])
        action, detail = self.resume(tid, inv, terminal_probe=probe_state("running"))
        self.assertEqual(action, "capacity-exhausted", detail)
        self.assertIn("Resets in 4h47m24s", detail)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["corrections_total"], 0)
        attempt = self.attempt_row(tid)
        self.assertEqual(attempt["status"], "capacity-exhausted")
        usage = json.loads(attempt["usage"] or "{}")
        self.assertEqual(usage.get("input_tokens"), 500)
        # consumption is conservatively counted: the reservation is reconciled, not released
        reservations = self.db.execute(
            "SELECT status FROM capacity_reservations WHERE attempt_id=?", (attempt["id"],)).fetchall()
        self.assertTrue(reservations)
        self.assertTrue(all(r["status"] == "reconciled" for r in reservations),
                        [r["status"] for r in reservations])
        self.assertEqual(len(self.launched), 1)
        # failover was decided: zero mutating actions, unchanged checkout
        self.assertEqual(task["state"], "researching", task["next_action"])
        lineage = self.db.execute(
            "SELECT * FROM failover_lineage WHERE task_id=?", (tid,)).fetchall()
        self.assertEqual(len(lineage), 1)
        self.assertEqual(lineage[0]["status"], "pending")
        self.assertEqual(lineage[0]["exhausted_attempt_id"], attempt["id"])
        # durable quarantine: exhaustion observations recorded per reservation window
        observations = self.db.execute(
            "SELECT * FROM quota_observations WHERE kind='exhaustion'").fetchall()
        self.assertTrue(observations)
        self.assertTrue(all(json.loads(o["evidence"]).get("attempt_id") == attempt["id"]
                            for o in observations))
        # correction invariance: failure signatures untouched
        self.assertEqual(task["failure_counts"], {})
        # the replacement dispatch cannot admit: every candidate is in the
        # quarantined group, so the task defers instead of retrying it
        action, detail = self.resume(tid, inv, terminal_probe=probe_state("running"))
        self.assertEqual(action, "deferred", detail)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "deferred")
        self.assertIn("quarantined", detail)
        self.assertEqual(len(self.launched), 1)
        lineage = self.db.execute(
            "SELECT * FROM failover_lineage WHERE task_id=?", (tid,)).fetchall()
        self.assertEqual(lineage[0]["status"], "deferred")
        # and the deferral is stable: no retry storm, no further launches
        self.resume(tid, inv, terminal_probe=probe_state("running"))
        self.assertEqual(len(self.launched), 1)

    def test_terminal_success_within_grace_waits_for_artifact(self):
        tid, inv, row, evidence = self.start_agy()
        self.write_stream(row, evidence, [agy_init_event(self.checkout), agy_result_success()])
        action, detail = self.resume(tid, inv, terminal_probe=probe_state("exited"))
        self.assertEqual(action, "waiting")
        self.assertIn("settle", detail)
        self.assertEqual(self.attempt_row(tid)["status"], "dispatched")

    def test_terminal_success_past_grace_blocks_without_replacement(self):
        tid, inv, row, evidence = self.start_agy()
        self.write_stream(row, evidence, [agy_init_event(self.checkout), agy_result_success()],
                          age_seconds=120)
        action, detail = self.resume(tid, inv, terminal_probe=probe_state("exited"))
        self.assertEqual(action, "missing-completion-evidence", detail)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "blocked")
        self.assertIn("grace", task["next_action"])
        self.assertEqual(len(self.launched), 1)
        # and a later resume still does not replace the worker
        self.resume(tid, inv, terminal_probe=probe_state("exited"))
        self.assertEqual(len(self.launched), 1)

    def test_missing_completion_zero_effect_reactivation_reenters_phase(self):
        """Regression: a worker that completed artifactlessly with zero effect
        is a terminal evidence failure, not a permanent dead end, when the
        operator explicitly confirms the machine-verified zero-effect proof."""
        tid, inv, row, evidence = self.start_agy()
        self.write_stream(row, evidence, [agy_init_event(self.checkout), agy_result_success()],
                          age_seconds=120)
        action, detail = self.resume(tid, inv, terminal_probe=probe_state("exited"))
        self.assertEqual(action, "missing-completion-evidence", detail)
        task = TS.get_task(self.db, tid)
        reactivated = EX.reactivate_terminal_failure(
            self.db, task, self.checkout,
            note="operator inspected stream and checkout: terminal SUCCESS, no artifact, no tool mutation",
            confirm_zero_effect=True)
        self.assertEqual(reactivated["state"], EX.active_state_for_role(reactivated["phase"]))
        event = self.db.execute(
            "SELECT actor, kind, data FROM events WHERE task_id=? ORDER BY id DESC LIMIT 1",
            (tid,)).fetchone()
        self.assertEqual(event["kind"], "operator-reactivation")
        data = json.loads(event["data"])
        self.assertEqual(data["attempt_id"], row["id"])
        before = len(self.launched)
        supervised_resume(self.db, reactivated, self.checkout, inv, self.pol, self.launcher)
        self.assertEqual(len(self.launched), before + 1)

    def test_grace_period_uses_configured_value(self):
        pol = dict(self.pol)
        pol["capacity"] = dict(pol["capacity"])
        pol["capacity"]["artifact_settling_grace_seconds"] = 300
        tid, inv, row, evidence = self.start_agy()
        self.write_stream(row, evidence, [agy_init_event(self.checkout), agy_result_success()],
                          age_seconds=120)
        task = TS.get_task(self.db, tid)
        action, detail = EX.resume(self.db, task, self.checkout, inv, pol, self.launcher,
                                   allow_supervised_read_only=True,
                                   terminal_probe=probe_state("exited"), **capacity_kwargs())
        self.assertEqual(action, "waiting")
        self.assertEqual(self.attempt_row(tid)["status"], "dispatched")

    def test_ambiguous_termination_never_dispatches_duplicate(self):
        tid, inv, row, evidence = self.start_agy()
        self.write_stream(row, evidence, [agy_init_event(self.checkout)])
        for _ in range(3):
            action, detail = self.resume(tid, inv, terminal_probe=probe_state(
                "unknown", reason="terminal handle missing"))
            self.assertEqual(action, "waiting")
            self.assertIn("ambiguous", detail)
        self.assertEqual(len(self.launched), 1)
        self.assertEqual(self.attempt_row(tid)["status"], "dispatched")

    def test_unwitnessed_process_exit_closes_terminal_failure(self):
        tid, inv, row, evidence = self.start_agy()
        self.write_stream(row, evidence, [agy_init_event(self.checkout)])
        action, detail = self.resume(tid, inv, terminal_probe=probe_state("exited"))
        self.assertEqual(action, "terminal-failure", detail)
        stored = json.loads(self.attempt_row(tid)["evidence"])
        self.assertEqual(stored["terminal_outcome"]["error_class"], "unwitnessed-exit")
        self.assertEqual(len(self.launched), 1)

    def test_dead_before_init_closes_terminal_not_pin_unverified(self):
        tid, inv, row, evidence = self.start_agy()
        self.write_stream(row, evidence, [agy_result_error(REAL_EXHAUSTION_ERROR)])
        action, detail = self.resume(tid, inv, terminal_probe=probe_state("running"))
        self.assertEqual(action, "capacity-exhausted", detail)
        self.assertNotEqual(self.attempt_row(tid)["status"], "pin-unverified")

    def test_pin_mismatch_dominates_terminal_classification(self):
        tid, inv, row, evidence = self.start_agy()
        # a still-pending runtime pin is re-audited from the stream; a wrong-model
        # init there is an integrity violation that dominates the terminal outcome
        evidence["receipt"]["runtime_pin"] = dict(evidence["receipt"]["runtime_pin"])
        evidence["receipt"]["runtime_pin"]["status"] = "pending"
        self.db.execute("UPDATE attempts SET evidence=? WHERE id=?",
                        (json.dumps(evidence), row["id"]))
        self.db.commit()
        wrong = agy_init_event(self.checkout, model="gemini-4-neon-low")
        self.write_stream(row, evidence, [wrong, agy_result_error(REAL_EXHAUSTION_ERROR)])
        action, detail = self.resume(tid, inv, terminal_probe=probe_state("running"))
        self.assertEqual(action, "pin-mismatch", detail)

    def test_terminal_close_preserves_dispatch_evidence_chain(self):
        tid, inv, row, evidence = self.start_agy()
        self.write_stream(row, evidence, [agy_init_event(self.checkout),
                                          agy_result_error(REAL_EXHAUSTION_ERROR)])
        before = set(evidence.keys())
        self.resume(tid, inv, terminal_probe=probe_state("running"))
        stored = json.loads(self.attempt_row(tid)["evidence"])
        missing = before - set(stored.keys())
        self.assertFalse(missing, f"terminal close erased dispatch evidence: {sorted(missing)}")
        self.assertIn("receipt", stored)
        self.assertIn("capacity_admission", stored)
        self.assertIn("terminal_outcome", stored)

    def test_close_and_block_are_atomic_when_transition_fails(self):
        tid, inv, row, evidence = self.start_agy()
        self.write_stream(row, evidence, [agy_init_event(self.checkout),
                                          agy_result_error(REAL_EXHAUSTION_ERROR)])
        original = TS.transition
        def boom(db, task_id, version, actor, kind, *args, **kwargs):
            if kind == "capacity-failover":
                raise TS.TransitionError("forced stale version")
            return original(db, task_id, version, actor, kind, *args, **kwargs)
        TS.transition = boom
        try:
            with self.assertRaises(TS.TransitionError):
                self.resume(tid, inv, terminal_probe=probe_state("running"))
        finally:
            TS.transition = original
        # the attempt close must have rolled back with the failed transition
        self.assertEqual(self.attempt_row(tid)["status"], "dispatched")
        task = TS.get_task(self.db, tid)
        events = self.db.execute(
            "SELECT kind FROM events WHERE task_id=? AND kind='capacity-failover'",
            (tid,)).fetchall()
        self.assertFalse(events)
        # the reservation reconciliation must have rolled back with it: rows
        # stay active rather than partially reconciled
        rows = self.db.execute(
            "SELECT status FROM capacity_reservations WHERE attempt_id=?",
            (row["id"],)).fetchall()
        self.assertTrue(rows)
        self.assertTrue(all(r["status"] == "active" for r in rows),
                        [r["status"] for r in rows])
        # quarantine recording and lineage are inside the same transaction:
        # nothing partially persists
        self.assertEqual(self.db.execute(
            "SELECT COUNT(*) c FROM quota_observations").fetchone()["c"], 0)
        self.assertEqual(self.db.execute(
            "SELECT COUNT(*) c FROM failover_lineage").fetchone()["c"], 0)
        # and the next resume retries the close cleanly and exactly once
        action, detail = self.resume(tid, inv, terminal_probe=probe_state("running"))
        self.assertEqual(action, "capacity-exhausted", detail)
        self.assertEqual(TS.get_task(self.db, tid)["state"], "researching")
        rows = self.db.execute(
            "SELECT status FROM capacity_reservations WHERE attempt_id=?",
            (row["id"],)).fetchall()
        self.assertTrue(all(r["status"] == "reconciled" for r in rows),
                        [r["status"] for r in rows])
        self.assertEqual(self.db.execute(
            "SELECT COUNT(*) c FROM failover_lineage").fetchone()["c"], 1)

    def test_unwitnessed_exit_reservation_terminal_ts_is_observation(self):
        tid, inv, row, evidence = self.start_agy()
        path = self.write_stream(row, evidence, [agy_init_event(self.checkout)])
        ancient = time.time() - 7200
        os.utime(path, (ancient, ancient))
        observed = time.time() - 5
        def probe(receipt, ev, checkout):
            return {"state": "exited", "observed_ts": observed}
        action, detail = self.resume(tid, inv, terminal_probe=probe)
        self.assertEqual(action, "terminal-failure", detail)
        rows = self.db.execute(
            "SELECT evidence FROM capacity_reservations WHERE attempt_id=?",
            (row["id"],)).fetchall()
        self.assertTrue(rows)
        for r in rows:
            ev = json.loads(r["evidence"])
            self.assertEqual(ev.get("terminal_ts"), observed,
                             "reservation must not anchor terminal_ts at the stale stream mtime")

    def _make_devin_db(self, session_id, last_activity_at):
        import sqlite3
        path = os.path.join(self.tmp, "devin-sessions.db")
        db = sqlite3.connect(path)
        db.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, last_activity_at INTEGER)")
        db.execute("INSERT INTO sessions (id, last_activity_at) VALUES (?,?)",
                   (session_id, last_activity_at))
        db.commit()
        db.close()
        return path

    def _pending_pin_devin_receipt(self, row):
        evidence = json.loads(row["evidence"])
        receipt = dict(evidence["receipt"])
        receipt["runtime_pin"] = {"method": "devin-session-db", "status": "pending",
                                  "pin": "swe-2-1-high"}
        evidence["receipt"] = receipt
        TS.update_attempt_evidence(self.db, row["id"], {"receipt": receipt})
        return evidence

    def verified_devin_auditor(self, agent, model, prompt, checkout, runtime, expected_pin=None):
        return {"method": "devin-session-db", "status": "verified", "pin": model,
                "observed_model": model, "session_id": "sess-real",
                "working_directory": checkout, "timestamp": 1}

    def test_devin_writeback_binds_session_and_detects_contradiction(self):
        """F5: a pending launch-time pin gains its session binding from the
        verified audit writeback, enabling post-exit activity contradiction."""
        tid, inv, row, evidence = self.start_devin()
        self._pending_pin_devin_receipt(row)
        exit_ts = time.time() - 30
        activity = exit_ts + 20  # session activity AFTER the observed exit
        dbpath = self._make_devin_db("sess-real", activity)
        old_env = os.environ.get("SUBR_DEVIN_DB")
        os.environ["SUBR_DEVIN_DB"] = dbpath
        try:
            def probe(receipt, ev, checkout):
                return {"state": "exited", "observed_ts": exit_ts}
            action, detail = self.resume(tid, inv, terminal_probe=probe,
                                         pin_auditor=self.verified_devin_auditor)
        finally:
            if old_env is None:
                os.environ.pop("SUBR_DEVIN_DB", None)
            else:
                os.environ["SUBR_DEVIN_DB"] = old_env
        self.assertEqual(action, "waiting", detail)
        # Q7: 'waiting' alone is non-discriminating — prove the outcome was the
        # contradiction ambiguity rather than any other non-close path.
        self.assertIn("ambiguous", detail, detail)
        self.assertIn("postdates the observed process exit", detail, detail)
        attempt = self.attempt_row(tid)
        self.assertEqual(attempt["status"], "dispatched")
        stored = json.loads(attempt["evidence"])
        self.assertEqual(stored["receipt"]["runtime_pin"].get("session_id"), "sess-real",
                         "verified audit must be written back into the receipt binding")
        self.assertEqual(stored["receipt"]["runtime_pin"].get("status"), "verified")

    def test_devin_writeback_binding_allows_clean_close_when_activity_precedes_exit(self):
        tid, inv, row, evidence = self.start_devin()
        self._pending_pin_devin_receipt(row)
        exit_ts = time.time() - 30
        activity = exit_ts - 20  # all session activity precedes the exit: no contradiction
        dbpath = self._make_devin_db("sess-real", activity)
        old_env = os.environ.get("SUBR_DEVIN_DB")
        os.environ["SUBR_DEVIN_DB"] = dbpath
        try:
            def probe(receipt, ev, checkout):
                return {"state": "exited", "observed_ts": exit_ts}
            action, detail = self.resume(tid, inv, terminal_probe=probe,
                                         pin_auditor=self.verified_devin_auditor)
        finally:
            if old_env is None:
                os.environ.pop("SUBR_DEVIN_DB", None)
            else:
                os.environ["SUBR_DEVIN_DB"] = old_env
        self.assertEqual(action, "terminal-failure", detail)
        self.assertEqual(TS.get_task(self.db, tid)["state"], "blocked")

    def test_terminal_close_is_idempotent_across_resumes(self):
        tid, inv, row, evidence = self.start_agy()
        self.write_stream(row, evidence, [agy_init_event(self.checkout),
                                          agy_result_error(REAL_EXHAUSTION_ERROR)])
        self.resume(tid, inv, terminal_probe=probe_state("running"))
        first = self.attempt_row(tid)
        self.resume(tid, inv, terminal_probe=probe_state("running"))
        second = self.attempt_row(tid)
        self.assertEqual(first["status"], second["status"])
        self.assertEqual(len(self.launched), 1)

    def no_session(self, receipt, evidence):
        return None

    def test_devin_live_process_waits(self):
        tid, inv, row, evidence = self.start_devin()
        action, detail = self.resume(tid, inv, terminal_probe=probe_state("running"),
                                     session_probe=self.no_session)
        self.assertEqual(action, "waiting")
        self.assertEqual(len(self.launched), 1)

    def test_devin_exited_process_without_artifact_closes_terminal_failure(self):
        tid, inv, row, evidence = self.start_devin()
        action, detail = self.resume(tid, inv, terminal_probe=probe_state("exited"),
                                     session_probe=self.no_session)
        self.assertEqual(action, "terminal-failure", detail)
        self.assertEqual(TS.get_task(self.db, tid)["state"], "blocked")
        self.assertEqual(len(self.launched), 1)

    def test_devin_session_contradiction_detected_across_resumes(self):
        """Activity postdating the durable exit stamp is contradictory on every
        resume; re-stamping would erase the contradiction, so persistence matters."""
        tid, inv, row, evidence = self.start_devin()
        base = time.time() - 100
        session = {"session_id": "fake-session", "last_activity_at": base + 50}

        def exited_probe(receipt, ev, checkout):
            return {"state": "exited"}

        def session_probe(receipt, ev):
            return session

        # first exit observation at base: activity at base+50 postdates it -> ambiguous
        task = TS.get_task(self.db, tid)
        action, detail = EX.resume(self.db, task, self.checkout, inv, self.pol, self.launcher,
                                   allow_supervised_read_only=True, now=base,
                                   terminal_probe=exited_probe, session_probe=session_probe,
                                   **capacity_kwargs())
        self.assertEqual(action, "waiting", detail)
        self.assertIn("ambiguous", detail)
        # much later, activity now predates wall-clock — but the durable exit stamp
        # at base still makes it contradictory; re-stamping would close it as failed
        task = TS.get_task(self.db, tid)
        action, detail = EX.resume(self.db, task, self.checkout, inv, self.pol, self.launcher,
                                   allow_supervised_read_only=True, now=base + 500,
                                   terminal_probe=exited_probe, session_probe=session_probe,
                                   **capacity_kwargs())
        self.assertEqual(action, "waiting", detail)
        self.assertIn("ambiguous", detail)
        self.assertEqual(self.attempt_row(tid)["status"], "dispatched")
        self.assertEqual(len(self.launched), 1)

    def test_devin_consistent_exit_closes_on_first_observation(self):
        tid, inv, row, evidence = self.start_devin()
        base = time.time() - 100
        session = {"session_id": "fake-session", "last_activity_at": base - 50}

        def exited_probe(receipt, ev, checkout):
            return {"state": "exited"}

        task = TS.get_task(self.db, tid)
        action, detail = EX.resume(self.db, task, self.checkout, inv, self.pol, self.launcher,
                                   allow_supervised_read_only=True, now=base,
                                   terminal_probe=exited_probe,
                                   session_probe=lambda r, e: session,
                                   **capacity_kwargs())
        self.assertEqual(action, "terminal-failure", detail)
        self.assertEqual(len(self.launched), 1)



if __name__ == "__main__":
    unittest.main()


def agy_tool_step(name, index=5, state="DONE", conversation="conv-test"):
    return {"event": "step_update", "step_update": {
        "conversation_id": conversation, "step_index": index, "state": state,
        "step_type": "tool", "tool_name": name,
        "tool_info": {"name": name, "parameters": {}}}}


class TestResumeCliWiring(unittest.TestCase):
    def test_reconcile_only_flag_reaches_execution_engine(self):
        class FakeDB:
            def close(self):
                pass
        db = FakeDB()
        with patch.object(climod, "_execution_context", return_value=(db, {}, [], {})), \
             patch.object(climod.taskstore, "get_task", return_value={"id": "task-1"}), \
             patch.object(climod.execmod, "resume", return_value=("noop", "ok")) as resume_mock, \
             redirect_stdout(StringIO()):
            code = climod.main(["resume", "task-1", "--reconcile-only"])
        self.assertEqual(code, 0)
        self.assertTrue(resume_mock.call_args.kwargs["reconcile_only"])

    def test_operator_recovery_commands_dispatch_reentered_preimplementation_phase(self):
        class FakeDB:
            def close(self):
                pass
        for command, recovery_fn in (
                ("accept-artifact", "accept_invalid_artifact"),
                ("continue-correction", "continue_correction_cap")):
            with self.subTest(command=command):
                db = FakeDB()
                recovered = {"id": "task-1", "state": "planning", "phase": "plan"}
                with patch.object(climod, "_execution_context", return_value=(db, {}, [], {})), \
                     patch.object(climod.taskstore, "get_task", return_value={"id": "task-1"}), \
                     patch.object(climod.execmod, recovery_fn,
                                  return_value=(recovered, "correction-needed", "re-enter planning")), \
                     patch.object(climod.execmod, "dispatch",
                                  return_value=(True, "dispatched planning")) as dispatch_mock, \
                     redirect_stdout(StringIO()):
                    code = climod.main([command, "task-1", "--note", "operator verified recovery"])
                self.assertEqual(code, 0)
                self.assertTrue(dispatch_mock.called)


class TestOperatorArtifactAcceptance(ExecCase):
    """Issue #42: operator-accepted invalid artifacts feed downstream briefs."""

    def reach_review(self):
        tid, action, detail = self.start("refactor reporting across services")
        self.assertEqual(action, "dispatched", detail)
        while True:
            task = TS.get_task(self.db, tid)
            if task["phase"] == "review":
                return tid, task
            role = task["phase"]
            if role == "implement":
                with open(os.path.join(self.checkout, "a.py"), "a") as f:
                    f.write("implementation change\n")
                self.artifact(task, role, checks=[{"name": "tests", "result": "pass"}])
            elif role == "checks":
                self.artifact(task, role, checks=[{"name": "tests", "result": "pass"}])
            else:
                self.artifact(task, role)
            supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)

    def contradictory_review(self, tid, task):
        findings = [{"severity": "blocker", "blocking": True, "path": "a.py",
                     "summary": "FINDING_MARK: tokenizer recursion drops nested input"}]
        self.artifact(task, "review", status="success",
                      checks=[{"name": "tests", "result": "fail", "test": "test_tokenizer"}],
                      findings=findings,
                      summary="request changes: three verified findings")
        row = self.db.execute(
            "SELECT id, evidence FROM attempts WHERE task_id=? AND status='dispatched' "
            "ORDER BY started_ts DESC LIMIT 1", (tid,)).fetchone()
        evidence = json.loads(row["evidence"])
        with open(evidence["artifact"], "rb") as f:
            original_bytes = f.read()
        action, detail = supervised_resume(
            self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "blocked", detail)
        self.assertIn("invalid", action)
        return row["id"], evidence["artifact"], original_bytes, task

    def test_acceptance_enters_correction_cycle_with_faithful_bookkeeping_and_content(self):
        tid, task = self.reach_review()
        attempt_id, artifact, original_bytes, task = self.contradictory_review(tid, task)
        before_launches = len(self.launched)
        accepted, action, detail = EX.accept_invalid_artifact(
            self.db, task,
            note="review substance is a request-changes verdict; status field misuse only",
            pol=self.pol)
        self.assertEqual(accepted["state"], "correcting")
        self.assertEqual(accepted["corrections_total"], 1)
        counts = accepted["failure_counts"]
        if isinstance(counts, str):
            counts = json.loads(counts)
        self.assertIn("tests:test_tokenizer", counts)
        # the acceptance event is the human checkpoint: actor user, rationale recorded
        event = self.db.execute(
            "SELECT actor, kind, data FROM events WHERE task_id=? AND "
            "kind='operator-artifact-acceptance'", (tid,)).fetchone()
        self.assertIsNotNone(event)
        self.assertEqual(event["actor"], "user")
        edata = json.loads(event["data"])
        self.assertEqual(edata["attempt_id"], attempt_id)
        self.assertIn("request-changes", edata["rationale"])
        # the original artifact file is byte-for-byte untouched
        with open(artifact, "rb") as f:
            self.assertEqual(f.read(), original_bytes)
        # the correction dispatch carries the finding content with no manual messaging
        supervised_resume(self.db, accepted, self.checkout, self.inv, self.pol, self.launcher)
        self.assertEqual(len(self.launched), before_launches + 1)
        correct_prompt = self.launched[-1]["prompt"]
        self.assertIn("FINDING_MARK", correct_prompt)
        self.assertIn("request changes", correct_prompt)

    def test_correction_terminal_failure_can_reactivate_without_stale_return_phase(self):
        tid, task = self.reach_review()
        findings = [{"id": "F3", "severity": "high", "blocking": True,
                     "path": "a.py", "start_line": 1,
                     "title": "claim lock admits delayed issuance",
                     "content": "the lock is acquired before eligibility is rechecked",
                     "recommendation": "recheck inside the lock"}]
        self.artifact(task, "review", status="failed", findings=findings,
                      summary="request changes: delayed second issuance")
        action, detail = supervised_resume(
            self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        self.assertEqual(action, "correction-needed", detail)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "correcting")
        row = self.db.execute(
            "SELECT * FROM attempts WHERE task_id=? AND role='correct' AND status='dispatched'",
            (tid,)).fetchone()
        self.assertIsNotNone(row, "premise: correction worker dispatched")

        action, detail = supervised_resume(
            self.db, task, self.checkout, self.inv, self.pol, self.launcher,
            terminal_probe=probe_state("exited", observed_ts=time.time()))
        self.assertEqual(action, "terminal-failure", detail)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "blocked")
        self.assertIsNone(task["return_phase"])

        reactivated = EX.reactivate_terminal_failure(
            self.db, task, self.checkout,
            note="operator inspected the correction terminal: process exited before artifact or checkout mutation",
            confirm_zero_effect=True)
        self.assertEqual((reactivated["state"], reactivated["phase"]), ("correcting", "correct"))
        self.assertIsNone(reactivated["return_phase"])

    def test_reconcile_only_suppresses_validation_then_ordinary_resume_runs_it(self):
        tid, action, detail = self.start("refactor reporting across services")
        self.assertEqual(action, "dispatched", detail)
        while True:
            task = TS.get_task(self.db, tid)
            if task["phase"] == "implement":
                break
            self.artifact(task, task["phase"])
            supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        with open(os.path.join(self.checkout, "a.py"), "a") as f:
            f.write("implementation change\n")
        self.artifact(task, "implement", checks=[{"name": "tests", "result": "pass"}])
        fd, marker = tempfile.mkstemp()
        os.close(fd)
        os.unlink(marker)
        command = ("python3 -c \"from pathlib import Path; "
                   f"Path({marker!r}).write_text('ran')\"")
        old_commands = self.pol["validation_commands"]
        self.pol["validation_commands"] = [command]
        try:
            action, detail = supervised_resume(
                self.db, task, self.checkout, self.inv, self.pol, self.launcher,
                reconcile_only=True)
            self.assertEqual(action, "phase-complete", detail)
            self.assertIn("reconcile-only", detail)
            self.assertFalse(os.path.exists(marker), "validation command ran during reconcile-only")
            task = TS.get_task(self.db, tid)
            self.assertEqual((task["state"], task["phase"]), ("validating", "checks"))

            action, detail = supervised_resume(
                self.db, task, self.checkout, self.inv, self.pol, self.launcher)
            self.assertIn("validation recovered", detail)
            self.assertTrue(os.path.exists(marker), "ordinary resume did not run validation")
        finally:
            self.pol["validation_commands"] = old_commands
            if os.path.exists(marker):
                os.unlink(marker)

    def test_reconcile_only_suppresses_correction_dispatch_until_ordinary_resume(self):
        tid, task = self.reach_review()
        findings = [{"id": "F2", "severity": "high", "blocking": True,
                     "path": "a.py", "start_line": 1,
                     "title": "stale snapshot overwrites activation",
                     "content": "the conditional write is not fenced",
                     "recommendation": "compare-and-swap the state transition"}]
        self.artifact(task, "review", status="failed", findings=findings,
                      summary="request changes: stale snapshot overwrite")
        with TS.write_transaction(self.db):
            self.db.execute("UPDATE tasks SET return_phase='review' WHERE id=?", (tid,))
        task = TS.get_task(self.db, tid)
        before_launches = len(self.launched)
        action, detail = supervised_resume(
            self.db, task, self.checkout, self.inv, self.pol, self.launcher,
            reconcile_only=True)
        self.assertEqual(action, "correction-needed", detail)
        self.assertIn("reconcile-only", detail)
        self.assertEqual(len(self.launched), before_launches)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "correcting")
        self.assertIsNone(task["return_phase"])

        action, detail = supervised_resume(
            self.db, task, self.checkout, self.inv, self.pol, self.launcher,
            reconcile_only=True)
        self.assertEqual(action, "noop")
        self.assertIn("dispatch suppressed", detail)
        self.assertEqual(len(self.launched), before_launches)

        action, detail = supervised_resume(
            self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        self.assertEqual(action, "dispatched", detail)
        self.assertEqual(len(self.launched), before_launches + 1)
        self.assertIn("stale snapshot overwrites activation", self.launched[-1]["prompt"])

    def test_valid_failed_review_details_reach_correction_brief(self):
        tid, task = self.reach_review()
        findings = [{"id": "F9", "severity": "high", "blocking": True,
                     "path": "a.py", "start_line": 42,
                     "title": "overlap restores access",
                     "content": "worker A resumes after operator removal",
                     "recommendation": "fence checkpoint creation"},
                    {"id": "F10", "blocking": True,
                     "path": "a.py", "start_line": 7,
                     "title": "missing severity remains readable",
                     "content": "badge formatting must not invent None"}]
        self.artifact(task, "review", status="failed", findings=findings,
                      summary="request changes: overlap restores access")
        row = self.db.execute(
            "SELECT evidence FROM attempts WHERE task_id=? AND status='dispatched' "
            "ORDER BY started_ts DESC LIMIT 1", (tid,)).fetchone()
        evidence = json.loads(row["evidence"])
        with open(evidence["artifact"]) as f:
            data = json.load(f)
        data["failures"] = ["F9: overlap restores access"]
        with open(evidence["artifact"], "w") as f:
            json.dump(data, f)
        before_launches = len(self.launched)
        action, detail = supervised_resume(
            self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        self.assertEqual(action, "correction-needed", detail)
        self.assertEqual(len(self.launched), before_launches + 1)
        prompt = self.launched[-1]["prompt"]
        self.assertIn("F9: overlap restores access", prompt)
        self.assertIn("a.py:42", prompt)
        self.assertIn("worker A resumes after operator removal", prompt)
        self.assertIn("Recommendation: fence checkpoint creation", prompt)
        self.assertIn("F10 [blocking] a.py:7 missing severity remains readable", prompt)
        self.assertNotIn("[None/blocking]", prompt)

    def test_correction_dispatch_blocks_before_omitting_required_findings(self):
        tid, task = self.reach_review()
        huge_detail = "interleaving detail " + ("x" * 20000)
        findings = [{"id": "F1", "severity": "high", "blocking": True,
                     "path": "a.py", "start_line": 1,
                     "title": "overlap restores access",
                     "content": huge_detail,
                     "recommendation": "fence the conditional write"}]
        self.artifact(task, "review", status="failed", findings=findings,
                      summary="request changes: overlap restores access")
        row = self.db.execute(
            "SELECT evidence FROM attempts WHERE task_id=? AND status='dispatched' "
            "ORDER BY started_ts DESC LIMIT 1", (tid,)).fetchone()
        evidence = json.loads(row["evidence"])
        with open(evidence["artifact"]) as f:
            data = json.load(f)
        data["failures"] = ["F1: overlap restores access"]
        with open(evidence["artifact"], "w") as f:
            json.dump(data, f)
        before_launches = len(self.launched)
        old_budget = self.pol["brief_budget_tokens"]
        self.pol["brief_budget_tokens"] = 1000
        try:
            action, detail = supervised_resume(
                self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        finally:
            self.pol["brief_budget_tokens"] = old_budget
        self.assertEqual(action, "correction-needed")
        self.assertIn("mandatory brief context exceeds", detail)
        self.assertEqual(len(self.launched), before_launches)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "deferred")
        self.assertIn("mandatory brief context does not fit", task["next_action"])
        correct_rows = self.db.execute(
            "SELECT COUNT(*) c FROM attempts WHERE task_id=? AND role='correct'",
            (tid,)).fetchone()
        self.assertEqual(correct_rows["c"], 0)

        self.pol["brief_budget_tokens"] = 30000
        try:
            action, detail = supervised_resume(
                self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        finally:
            self.pol["brief_budget_tokens"] = old_budget
        self.assertEqual(action, "dispatched", detail)
        self.assertEqual(len(self.launched), before_launches + 1)
        self.assertIn("overlap restores access", self.launched[-1]["prompt"])

    def test_without_acceptance_invalid_content_never_reaches_correction_briefs(self):
        tid, task = self.reach_review()
        attempt_id, artifact, original_bytes, task = self.contradictory_review(tid, task)
        evidence = EX.collect_evidence(self.db, TS.orch_root(), task, "correct")
        self.assertNotIn("FINDING_MARK", evidence.get("failures", ""))
        self.assertNotIn("request changes", evidence.get("failures", ""))

    def test_acceptance_requires_rationale_and_correct_state(self):
        tid, task = self.reach_review()
        attempt_id, artifact, original_bytes, task = self.contradictory_review(tid, task)
        with self.assertRaises(EX.OperatorAcceptanceError):
            EX.accept_invalid_artifact(self.db, task, note="  ", pol=self.pol)
        accepted, action, detail = EX.accept_invalid_artifact(
            self.db, task, note="sound substance", pol=self.pol)
        # once the correction cycle has begun the task is no longer blocked on
        # invalid evidence, so no further acceptance is possible at all
        with self.assertRaises(EX.OperatorAcceptanceError):
            EX.accept_invalid_artifact(
                self.db, accepted, note="again", pol=self.pol)
        with self.assertRaises(EX.OperatorAcceptanceError):
            EX.accept_invalid_artifact(
                self.db, accepted, attempt_id=999999, note="x", pol=self.pol)

    def test_identity_problems_are_not_acceptable(self):
        tid, task = self.reach_review()
        # a phase-mismatched artifact is invalid for identity reasons, not a
        # verdict contradiction: there is nothing trustworthy to reinterpret
        row = self.db.execute(
            "SELECT id, evidence FROM attempts WHERE task_id=? AND status='dispatched' "
            "ORDER BY started_ts DESC LIMIT 1", (tid,)).fetchone()
        evidence = json.loads(row["evidence"])
        data = {"schema_version": 1, "task_id": tid, "attempt_id": row["id"],
                "phase": "implement", "role": "implement", "status": "success",
                "summary": "wrong phase identity", "decisions": [],
                "checks": [{"name": "tests", "result": "fail", "test": "t"}],
                "failures": [], "findings": []}
        with open(evidence["artifact"], "w") as f:
            json.dump(data, f)
        action, detail = supervised_resume(
            self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "blocked", detail)
        with self.assertRaisesRegex(EX.OperatorAcceptanceError, "identity or shape"):
            EX.accept_invalid_artifact(
                self.db, task, note="trying", pol=self.pol)

    def test_stale_acceptance_does_not_flow_modified_bytes(self):
        tid, task = self.reach_review()
        attempt_id, artifact, original_bytes, task = self.contradictory_review(tid, task)
        accepted, action, detail = EX.accept_invalid_artifact(
            self.db, task, note="sound substance", pol=self.pol)
        # if the artifact file changes after acceptance, the acceptance is stale
        # and the content no longer flows — the operator accepted exact bytes
        data = json.loads(original_bytes.decode())
        data["summary"] = "tampered after acceptance"
        with open(artifact, "w") as f:
            json.dump(data, f)
        evidence = EX.collect_evidence(self.db, TS.orch_root(), accepted, "correct")
        self.assertNotIn("FINDING_MARK", evidence.get("failures", ""))


class TestCapacityFailover(ExecCase):
    """4.3/4.4: bounded effect-aware failover after capacity exhaustion."""

    def start_agy_multi(self):
        inv = [frontier("antigravity", "gemini-4-neon", "google", 0.9, ctx=1000000),
               frontier("antigravity", "claude-opus-5-5", "anthropic", 0.9)]
        tid, action, detail = EX.run_task(self.db, "implement a small feature", self.checkout,
                                          inv, self.pol, self.launcher,
                                          allow_supervised_read_only=True, **capacity_kwargs())
        self.assertEqual(action, "dispatched", detail)
        row = self.db.execute(
            "SELECT id, evidence FROM attempts WHERE task_id=?", (tid,)).fetchone()
        return tid, inv, row, json.loads(row["evidence"])

    def write_stream(self, row, evidence, events, age_seconds=None):
        path = evidence["receipt"]["runtime_pin"]["stream_log"]
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            for event in events:
                f.write(json.dumps(event) + "\n")
        if age_seconds:
            old = time.time() - age_seconds
            os.utime(path, (old, old))
        return path

    def resume(self, tid, inv, **extra):
        task = TS.get_task(self.db, tid)
        kwargs = {**capacity_kwargs(), **extra}
        return EX.resume(self.db, task, self.checkout, inv, self.pol, self.launcher,
                         allow_supervised_read_only=True, **kwargs)

    def attempt_row(self, tid):
        row = self.db.execute(
            "SELECT * FROM attempts WHERE task_id=? ORDER BY started_ts DESC LIMIT 1",
            (tid,)).fetchone()
        return row

    def exhaust_stream(self, row, evidence, events=None):
        stream = events if events is not None else [
            agy_init_event(self.checkout), agy_result_error(REAL_EXHAUSTION_ERROR)]
        return self.write_stream(row, evidence, stream)

    def lineage_rows(self, tid):
        return self.db.execute(
            "SELECT * FROM failover_lineage WHERE task_id=? ORDER BY failover_index",
            (tid,)).fetchall()

    def close_first_exhaustion(self, tid, inv, row, evidence, events=None):
        self.exhaust_stream(row, evidence, events=events)
        action, detail = self.resume(tid, inv, terminal_probe=probe_state("running"))
        self.assertEqual(action, "capacity-exhausted", detail)
        return detail

    def test_readonly_failover_admits_independent_group_replacement(self):
        """Spec: read-only review/research dies pre-effect — a different eligible
        model in a fresh attempt, never a correction."""
        tid, inv, row, evidence = self.start_agy_multi()
        first_attempt = row["id"]
        self.close_first_exhaustion(tid, inv, row, evidence)
        # replacement dispatch: quarantined gemini group is excluded, claude is admitted
        action, detail = self.resume(tid, inv, terminal_probe=probe_state("running"))
        self.assertEqual(action, "dispatched", detail)
        self.assertEqual(len(self.launched), 2)
        replacement = self.launched[-1]
        self.assertEqual(replacement["model"], "claude-opus-5-5")
        replacement_id = replacement["metadata"]["attempt_id"]
        self.assertNotEqual(replacement_id, first_attempt)
        # lineage binds the replacement exactly once and preserves the count
        rows = self.lineage_rows(tid)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "dispatched")
        self.assertEqual(rows[0]["replacement_attempt_id"], replacement_id)
        self.assertEqual(rows[0]["exhausted_attempt_id"], first_attempt)
        self.assertEqual(rows[0]["failover_index"], 1)
        # correction counters and failure signatures are invariant
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["corrections_total"], 0)
        self.assertEqual(task["failure_counts"], {})
        # the replacement's admission is not in the quarantined group
        admissions = self.db.execute(
            "SELECT * FROM capacity_admissions WHERE attempt_id=?", (replacement_id,)).fetchall()
        final = [a for a in admissions if a["status"] == "final"]
        self.assertTrue(final)
        self.assertNotEqual(final[0]["quota_group"],
                            self.db.execute("SELECT quota_group FROM capacity_admissions "
                                            "WHERE attempt_id=? AND status='final'",
                                            (first_attempt,)).fetchone()["quota_group"])

    def test_failover_loop_beyond_bounded_count_defers(self):
        """Spec: successive replacements also exhausting beyond the bound defer
        rather than continuously consuming quota."""
        tid, inv, row, evidence = self.start_agy_multi()
        self.close_first_exhaustion(tid, inv, row, evidence)
        action, detail = self.resume(tid, inv, terminal_probe=probe_state("running"))
        self.assertEqual(action, "dispatched", detail)
        self.assertEqual(len(self.launched), 2)
        # the replacement also dies of capacity exhaustion
        repl_row = self.attempt_row(tid)
        repl_evidence = json.loads(repl_row["evidence"])
        self.close_first_exhaustion(tid, inv, repl_row, repl_evidence)
        # the bounded count (default 1) is now exhausted: defer, never a third worker
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "deferred", task["next_action"])
        self.assertIn("bounded failover count exhausted", task["next_action"])
        rows = self.lineage_rows(tid)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "exhausted")
        for _ in range(2):
            action, detail = self.resume(tid, inv, terminal_probe=probe_state("running"))
            self.assertNotEqual(action, "dispatched", detail)
        self.assertEqual(len(self.launched), 2)

    def test_failover_count_survives_resume_reconnect(self):
        """Spec: persisted failover lineage preserves the bounded count across resume."""
        tid, inv, row, evidence = self.start_agy_multi()
        self.close_first_exhaustion(tid, inv, row, evidence)
        self.resume(tid, inv, terminal_probe=probe_state("running"))
        repl_row = self.attempt_row(tid)
        repl_evidence = json.loads(repl_row["evidence"])
        self.close_first_exhaustion(tid, inv, repl_row, repl_evidence)
        self.assertEqual(TS.get_task(self.db, tid)["state"], "deferred")
        # simulate a coordinator crash: brand-new connection to the same store
        self.db.close()
        self.db = TS.connect()
        rows = self.lineage_rows(tid)
        self.assertEqual(len(rows), 1)
        self.assertEqual(EX.failover_replacements_used(self.db, tid, rows[0]["phase"]), 1)
        for _ in range(2):
            action, detail = self.resume(tid, inv, terminal_probe=probe_state("running"))
            self.assertNotEqual(action, "dispatched", detail)
        self.assertEqual(len(self.launched), 2)

    def drive_to_implement_multi(self, tid, inv):
        task = TS.get_task(self.db, tid)
        for role in ("research", "plan"):
            if task["phase"] == role:
                self.artifact(task, role)
                # a completed artifact means the worker finished: driving phases
                # with a running probe would hit the usage-settling defer, which
                # is correct production behavior for genuinely-alive workers
                self.resume(tid, inv, terminal_probe=probe_state("exited"))
                task = TS.get_task(self.db, tid)
        self.assertEqual(task["phase"], "implement")
        return task

    def test_mutable_worker_zero_effect_failover_admitted(self):
        """Spec: implementation worker dies with authoritative zero-effect proof —
        a bounded replacement implementation worker may be admitted."""
        tid, inv, row, evidence = self.start_agy_multi()
        self.drive_to_implement_multi(tid, inv)
        impl_row = self.attempt_row(tid)
        impl_evidence = json.loads(impl_row["evidence"])
        self.assertEqual(impl_row["role"], "implement")
        # stream shows only read-only investigation before the exhaustion
        self.exhaust_stream(impl_row, impl_evidence, events=[
            agy_init_event(self.checkout), agy_tool_step("read_file"),
            agy_result_error(REAL_EXHAUSTION_ERROR)])
        action, detail = self.resume(tid, inv, terminal_probe=probe_state("running"))
        self.assertEqual(action, "capacity-exhausted", detail)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "implementing", task["next_action"])
        rows = self.lineage_rows(tid)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["role"], "implement")
        action, detail = self.resume(tid, inv, terminal_probe=probe_state("running"))
        self.assertEqual(action, "dispatched", detail)
        replacement = self.launched[-1]
        self.assertEqual(replacement["model"], "claude-opus-5-5")

    def test_mutable_worker_mutation_evidence_never_duplicates_writer(self):
        """Spec: implementation worker dies after mutating — checkpoint evidence
        is preserved and no duplicate writer ever starts."""
        tid, inv, row, evidence = self.start_agy_multi()
        self.drive_to_implement_multi(tid, inv)
        impl_row = self.attempt_row(tid)
        impl_evidence = json.loads(impl_row["evidence"])
        self.exhaust_stream(impl_row, impl_evidence, events=[
            agy_init_event(self.checkout), agy_tool_step("write_file"),
            agy_result_error(REAL_EXHAUSTION_ERROR)])
        action, detail = self.resume(tid, inv, terminal_probe=probe_state("running"))
        self.assertEqual(action, "capacity-exhausted", detail)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "blocked", task["next_action"])
        self.assertIn("mutation", task["next_action"])
        # no lineage, no replacement — the checkpoint evidence is preserved in the close
        self.assertFalse(self.lineage_rows(tid))
        events = self.db.execute(
            "SELECT data FROM events WHERE task_id=? AND kind='capacity-exhausted'",
            (tid,)).fetchall()
        self.assertTrue(events)
        data = json.loads(events[0]["data"])
        self.assertEqual(data["failover_decision"], "block")
        self.assertIn("mutating_actions", data["gate_evidence"])
        for _ in range(2):
            action, _ = self.resume(tid, inv, terminal_probe=probe_state("running"))
            self.assertNotEqual(action, "dispatched")
        self.assertEqual(len(self.launched), 3)  # research, plan, implement only

    def test_changed_checkout_blocks_failover(self):
        """Spec gate: the coordinator checkout fingerprint must be unchanged."""
        tid, inv, row, evidence = self.start_agy_multi()
        # modify the checkout after dispatch: fingerprint no longer matches
        with open(os.path.join(self.checkout, "interference.txt"), "w") as f:
            f.write("external write")
        self.exhaust_stream(row, evidence)
        action, detail = self.resume(tid, inv, terminal_probe=probe_state("running"))
        self.assertEqual(action, "capacity-exhausted", detail)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "blocked", task["next_action"])
        self.assertIn("fingerprint", task["next_action"])
        self.assertFalse(self.lineage_rows(tid))
        self.assertEqual(len(self.launched), 1)

    def test_failover_replacement_respects_family_independence(self):
        """Failover never weakens review/planner family independence: the
        replacement dispatch shares capacity_candidates with every dispatch,
        so the independence exclusion cannot be bypassed. This test exercises
        the mechanism directly at critical level, where independence is
        actually required (at medium level it is deliberately off)."""
        inv = [frontier("antigravity", "gemini-4-neon", "google", 0.9, ctx=1000000),
               frontier("antigravity", "claude-opus-5-5", "anthropic", 0.9)]
        tid, action, detail = EX.run_task(self.db, "migrate the payment authentication system",
                                          self.checkout, inv, self.pol, self.launcher,
                                          allow_supervised_read_only=True, **capacity_kwargs())
        task = TS.get_task(self.db, tid)
        # critical classification is the premise that makes independence real;
        # without it this test would be vacuous
        from subr import plan as planmod
        _, _, level, _, _ = planmod.classify(task["request"])
        self.assertEqual(level, "critical")
        self.assertTrue(EX.independent_review_required(task))
        # record a planner attempt on the google family in durable evidence
        self.db.execute("""INSERT INTO attempts
            (id, task_id, phase, role, agent, model, started_ts, status, evidence)
            VALUES ('att-plan-google', ?, 'plan', 'plan', 'antigravity',
                    'gemini-4-neon', 1.0, 'failed', '{}')""", (tid,))
        self.db.execute("""INSERT INTO capacity_admissions
            (id, lineage_id, version, task_id, attempt_id, role, agent, model, family,
             integration, quota_group, windows, probe_ts, cost_estimate, alternatives,
             blockers, instruction_fingerprint, status, created_ts)
            VALUES ('adm-plan', 'adl-plan', 1, ?, 'att-plan-google', 'plan', 'antigravity',
                    'gemini-4-neon', 'google', 'antigravity', 'Gemini Models', '{}', 1.0,
                    '{}', '[]', '[]', 'fp-plan', 'final', 1.0)""", (tid,))
        self.db.commit()
        assignment = {"agent": "antigravity", "model": "claude-opus-5-5", "allocation": "frontier"}
        candidates = EX.capacity_candidates(self.db, task, "review", assignment, inv, self.pol)
        self.assertTrue(candidates)
        families = {next(m2["family"] for m2 in inv if m2["model"] == c["model"]) for c in candidates}
        self.assertNotIn("google", families)
        self.assertIn("anthropic", families)

    def test_defer_capacity_transition_conflict_still_closes_attempt(self):
        """F9: a concurrent task transition conflicting with the deferral must
        not leave the never-launched attempt 'dispatched' without a receipt —
        that would wedge every later resume in recover_ambiguous_launch."""
        tid, inv, row, evidence = self.start_agy_multi()
        self.close_first_exhaustion(tid, inv, row, evidence)
        # the failover is admitted; at the replacement dispatch, force the
        # defer-time task transition to conflict exactly once
        original_transition = TS.transition
        state = {"raised": False}
        def conflicting_transition(db, task_id, expected_version, actor, kind, data=None, **fields):
            if kind == "capacity-deferred" and not state["raised"]:
                state["raised"] = True
                raise TS.TransitionError("simulated concurrent transition")
            return original_transition(db, task_id, expected_version, actor, kind, data, **fields)
        # make admission impossible so dispatch takes the defer path: exhaust
        # every window in the probe
        import unittest.mock as mock
        no_capacity = fake_capacity_probe(groups={"Gemini Models": 0.0,
                                                  "Claude and GPT models": 0.0})
        with mock.patch.object(TS, "transition", conflicting_transition):
            with self.assertRaises(TS.TransitionError):
                self.resume(tid, inv, terminal_probe=probe_state("running"),
                            capacity_probe=no_capacity)
        attempt = self.attempt_row(tid)
        self.assertNotEqual(attempt["status"], "dispatched")
        self.assertIsNotNone(attempt["ended_ts"])

    def test_exhaustion_quarantines_every_reserved_window_conservatively(self):
        """Attribution is always conservative: even when the error prose names
        a single window, every reserved window is quarantined. Prose-based
        narrowing was removed after four adversarial review rounds each found
        new under-quarantine paths — incorrect narrowing fails unsafe."""
        tid, inv, row, evidence = self.start_agy_multi()
        self.close_first_exhaustion(tid, inv, row, evidence)
        rows = self.db.execute("""SELECT DISTINCT window FROM quota_observations
            WHERE kind='exhaustion'""").fetchall()
        self.assertEqual(sorted(r["window"] for r in rows), ["5h", "weekly"])

    def test_exhaustion_without_window_prose_still_quarantines_all(self):
        """Error text naming no window at all quarantines every reserved
        window — the same conservative outcome as precise-looking prose."""
        tid, inv, row, evidence = self.start_agy_multi()
        error = "usage limit reached for Claude models. Resets in 4h47m24s."
        self.close_first_exhaustion(
            tid, inv, row, evidence,
            events=[agy_init_event(self.checkout), agy_result_error(error)])
        rows = self.db.execute("""SELECT DISTINCT window FROM quota_observations
            WHERE kind='exhaustion'""").fetchall()
        self.assertEqual(sorted(r["window"] for r in rows), ["5h", "weekly"])

    def test_narrowing_prose_never_reduces_quarantine(self):
        """Regression invariant: no error text — however precisely it appears
        to identify one window — may reduce the quarantine below every
        reserved window. This is the safety invariant the deleted attribution
        heuristic kept violating."""
        tid, inv, row, evidence = self.start_agy_multi()
        error = "weekly usage limit reached for Claude models. Resets in 5 hours."
        self.close_first_exhaustion(
            tid, inv, row, evidence,
            events=[agy_init_event(self.checkout), agy_result_error(error)])
        rows = self.db.execute("""SELECT DISTINCT window FROM quota_observations
            WHERE kind='exhaustion'""").fetchall()
        self.assertEqual(sorted(r["window"] for r in rows), ["5h", "weekly"])

    def test_malformed_stream_lines_block_failover(self):
        """F3: unparseable stream lines may hide a mutating step — zero effect
        is unprovable, so the outcome blocks instead of failing over."""
        tid, inv, row, evidence = self.start_agy_multi()
        stream_path = evidence["receipt"]["runtime_pin"]["stream_log"]
        os.makedirs(os.path.dirname(stream_path), exist_ok=True)
        with open(stream_path, "w") as f:
            f.write(json.dumps(agy_init_event(self.checkout)) + "\n")
            f.write("{this is not json — possibly a truncated mutating step\n")
            f.write(json.dumps(agy_result_error(REAL_EXHAUSTION_ERROR)) + "\n")
        action, detail = self.resume(tid, inv, terminal_probe=probe_state("running"))
        self.assertEqual(action, "capacity-exhausted", detail)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "blocked", detail)
        self.assertIn("unparseable", detail)
        self.assertEqual(self.lineage_rows(tid), [])

    def test_failover_gates_reject_missing_mutation_evidence_methods(self):
        """F3: evidence methods without mutation scanning can never prove zero
        externally visible effect."""
        tid, inv, row, evidence = self.start_agy_multi()
        task = TS.get_task(self.db, tid)
        outcome = {"method": "devin-process-session", "mutating_actions": [],
                   "outcome": "capacity-exhausted"}
        decision, gate = EX.evaluate_failover_gates(
            self.db, task, self.attempt_row(tid), outcome, self.checkout, self.pol)
        self.assertEqual(decision, "block")
        self.assertIn("mutation evidence is unavailable", gate["reason"])

    def test_failover_gates_reject_scan_error_outcomes(self):
        tid, inv, row, evidence = self.start_agy_multi()
        task = TS.get_task(self.db, tid)
        outcome = {"method": "agy-stream-json", "mutating_actions": [],
                   "malformed_events": 0, "scan_error": "stream read truncated: x",
                   "outcome": "capacity-exhausted"}
        decision, gate = EX.evaluate_failover_gates(
            self.db, task, self.attempt_row(tid), outcome, self.checkout, self.pol)
        self.assertEqual(decision, "block")
        self.assertIn("scan incomplete", gate["reason"])

    def test_launch_failure_returns_lineage_to_pending_for_rebind(self):
        """F5: a replacement whose launch verifiably fails pre-effect must not
        wedge the failover chain — the retry rebinds the same lineage row."""
        tid, inv, row, evidence = self.start_agy_multi()
        self.close_first_exhaustion(tid, inv, row, evidence)
        # make the next launch fail pre-effect exactly once
        original = self.launcher
        calls = {"n": 0}
        def fail_once(*a, **k):
            calls["n"] += 1
            if calls["n"] == 1:
                from subr import launch as launchmod
                raise launchmod.LaunchError("terminal registration failed")
            return original(*a, **k)
        self.launcher = fail_once
        self.resume(tid, inv, terminal_probe=probe_state("running"))
        rows = self.lineage_rows(tid)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "pending")
        self.assertIsNone(rows[0]["replacement_attempt_id"])
        # committed-state proof: a second connection must see the unbind and
        # the task transition — same-connection reads cannot distinguish
        # committed writes from a poisoned never-committing transaction chain
        verify = sqlite3.connect(TS.db_path())
        verify.row_factory = sqlite3.Row
        try:
            committed = verify.execute(
                "SELECT status, replacement_attempt_id FROM failover_lineage WHERE task_id=?",
                (tid,)).fetchone()
            self.assertEqual(committed["status"], "pending")
            self.assertIsNone(committed["replacement_attempt_id"])
            committed_task = verify.execute(
                "SELECT state FROM tasks WHERE id=?", (tid,)).fetchone()
            self.assertEqual(committed_task["state"], "deferred")
        finally:
            verify.close()
        # retry binds the same row to the attempt that actually launches
        self.resume(tid, inv, terminal_probe=probe_state("running"))
        rows = self.lineage_rows(tid)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "dispatched")
        self.assertIsNotNone(rows[0]["replacement_attempt_id"])

    def test_capacity_exhausted_closures_count_dead_workers_not_decisions(self):
        """F7: the failover budget metric counts every capacity-exhausted
        closure — including ones that blocked — so the close-time gate and the
        dispatch-time backstop can never diverge."""
        tid, inv, row, evidence = self.start_agy_multi()
        # simulate a prior blocked exhaustion in this phase: one closure, no lineage
        self.db.execute("""INSERT INTO attempts
            (id, task_id, phase, role, agent, model, started_ts, ended_ts, status, evidence)
            VALUES ('att-prior-blocked', ?, 'research', 'research', 'antigravity',
                    'claude-opus-5-5', 1.0, 2.0, 'capacity-exhausted', '{}')""", (tid,))
        self.db.commit()
        self.assertEqual(EX.capacity_exhausted_closures(self.db, tid, "research"), 1)
        # with the default bound of 1, one prior closure plus the current close
        # must defer immediately — even though zero failover lineage rows exist
        self.assertEqual(EX.failover_replacements_used(self.db, tid, "research"), 0)
        detail = self.close_first_exhaustion(tid, inv, row, evidence)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "deferred", detail)
        self.assertEqual(self.lineage_rows(tid), [])

    def test_abandonment_marks_lineage_without_releasing_reservations(self):
        """Spec 4.5/11: task abandonment ends dispatch without releasing active
        or ambiguous reservations; open lineage rows become visibly abandoned."""
        tid, inv, row, evidence = self.start_agy_multi()
        self.close_first_exhaustion(tid, inv, row, evidence)
        self.assertTrue(self.lineage_rows(tid))
        # F11: the taskstore-level abandon ends open chain links itself — no
        # caller-side helper wiring required
        TS.abandon(self.db, tid, reason="operator gave up")
        rows = self.lineage_rows(tid)
        self.assertEqual(rows[0]["status"], "abandoned")
        reservations = self.db.execute(
            "SELECT status FROM capacity_reservations WHERE attempt_id=?", (row["id"],)).fetchall()
        self.assertTrue(reservations)
        self.assertTrue(all(r["status"] in ("active", "reconciled") for r in reservations),
                        [r["status"] for r in reservations])
        # abandoned tasks never dispatch again
        action, detail = self.resume(tid, inv, terminal_probe=probe_state("running"))
        self.assertNotEqual(action, "dispatched")
        self.assertEqual(len(self.launched), 1)

    def test_never_exhausted_group_cannot_exceed_bounded_count(self):
        """Hole regression: with the bound exhausted, a retry must not dispatch
        a replacement even in a group that never exhausted — the bound is
        absolute per task+phase, not per group."""
        pol = P.load_policy({"orchestration": {"capacity": {"failover_count": 0}}})
        inv = [frontier("antigravity", "gemini-4-neon", "google", 0.9, ctx=1000000),
               frontier("antigravity", "claude-opus-5-5", "anthropic", 0.9)]
        tid, action, detail = EX.run_task(self.db, "implement a small feature", self.checkout,
                                          inv, pol, self.launcher,
                                          allow_supervised_read_only=True, **capacity_kwargs())
        self.assertEqual(action, "dispatched", detail)
        row = self.db.execute(
            "SELECT id, evidence FROM attempts WHERE task_id=?", (tid,)).fetchone()
        evidence = json.loads(row["evidence"])
        self.exhaust_stream(row, evidence)
        task = TS.get_task(self.db, tid)
        action, detail = EX.resume(self.db, task, self.checkout, inv, pol, self.launcher,
                                   allow_supervised_read_only=True,
                                   terminal_probe=probe_state("running"), **capacity_kwargs())
        self.assertEqual(action, "capacity-exhausted", detail)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "deferred", task["next_action"])
        self.assertFalse(self.lineage_rows(tid))
        # retries never admit the never-exhausted claude group either
        for _ in range(3):
            task = TS.get_task(self.db, tid)
            action, detail = EX.resume(self.db, task, self.checkout, inv, pol, self.launcher,
                                       allow_supervised_read_only=True,
                                       terminal_probe=probe_state("running"), **capacity_kwargs())
            self.assertNotEqual(action, "dispatched", detail)
        self.assertEqual(len(self.launched), 1)

    def test_deferral_operator_surface_names_group_reset_and_count(self):
        """4.5: capacity-deferred tasks surface group/reset/count evidence,
        never a generic failure."""
        tid, inv, row, evidence = self.start_agy_multi()
        self.close_first_exhaustion(tid, inv, row, evidence)
        self.resume(tid, inv, terminal_probe=probe_state("running"))
        repl_row = self.attempt_row(tid)
        repl_evidence = json.loads(repl_row["evidence"])
        self.close_first_exhaustion(tid, inv, repl_row, repl_evidence)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "deferred")
        surface = EX.capacity_deferral_evidence(self.db, tid)
        self.assertIsNotNone(surface)
        self.assertEqual(surface["kind"], "capacity-deferred")
        self.assertEqual(surface["failover_decision"], "defer")
        # two workers closed capacity-exhausted in this phase: the closures
        # metric counts quota-consuming dead workers, not admitted replacements
        self.assertEqual(surface["failover_closures_used"], 2)
        self.assertEqual(surface["failover_count_bound"], 1)
        self.assertEqual(surface["quota_group"], "Claude and GPT models")
        self.assertTrue(surface["exhaustion_observations"])
        self.assertTrue(surface["failover_lineage"])
        self.assertIn("reset", (surface.get("reset_evidence") or "").lower())
        # never presented as a generic failure
        self.assertNotIn("correction", task["next_action"])
        self.assertIn("capacity", task["next_action"])

    def test_live_closure_count_reaches_surface_through_role_only_events(self):
        """R6 regression: capacity events carry 'role', never 'phase' — the
        live closure lookup keyed on 'phase' was dead code. A thin deferral
        episode with no count evidence in any event must still surface the
        durable count from the attempts table."""
        tid, inv, row, evidence = self.start_agy_multi()
        # two capacity-exhausted closures for this task+phase in the durable table
        self.close_first_exhaustion(tid, inv, row, evidence)
        self.resume(tid, inv, terminal_probe=probe_state("running"))
        repl_row = self.attempt_row(tid)
        self.close_first_exhaustion(tid, inv, repl_row, json.loads(repl_row["evidence"]))
        # overwrite the event log with a THIN deferral carrying only role —
        # no gate evidence, no closures keys anywhere
        self.db.execute("DELETE FROM events WHERE task_id=?", (tid,))
        phase = self.db.execute("SELECT phase FROM attempts WHERE id=?",
                                (row["id"],)).fetchone()["phase"]
        self.db.execute("INSERT INTO events (task_id, ts, kind, actor, data) VALUES (?,?,?,?,?)",
                        (tid, 9999999999.0, "capacity-deferred", "coordinator",
                         json.dumps({"role": phase, "detail": "thin retry deferral"})))
        self.db.commit()
        surface = EX.capacity_deferral_evidence(self.db, tid)
        self.assertIsNotNone(surface)
        self.assertEqual(surface.get("failover_closures_used"), 2,
                         "thin episodes must surface the live durable closure count")

    def test_operator_surface_includes_human_resolution_identity(self):
        """4.5: recorded human resolution identifies actor and evidence."""
        tid, inv, row, evidence = self.start_agy_multi()
        self.close_first_exhaustion(tid, inv, row, evidence)
        CAP.human_resolve_attempt_reservations(
            self.db, row["id"], "operator-cesar", "release-zero-usage",
            "provider console confirms zero consumption")
        surface = EX.capacity_deferral_evidence(self.db, tid)
        resolutions = surface.get("human_resolutions") or []
        self.assertTrue(resolutions)
        self.assertEqual(resolutions[0]["actor"], "operator-cesar")
        self.assertEqual(resolutions[0]["resolution"], "release-zero-usage")
        self.assertIn("zero consumption", resolutions[0]["note"])

    def test_counted_reservations_visible_in_operator_summary(self):
        """4.5: ambiguous/active reservation blocks are visible with attempt identity."""
        tid, inv, row, evidence = self.start_agy_multi()
        summary = EX.capacity_operator_summary(self.db)
        self.assertGreaterEqual(summary["counted_reservations"], 1)
        attempt_ids = {r["attempt_id"] for r in summary["reservations"]}
        self.assertIn(row["id"], attempt_ids)

    def test_deferred_failover_chain_rebinds_on_later_retry(self):
        """Regression: a failover chain whose first replacement dispatch deferred
        must rebind to the attempt that eventually launches — not crash the
        dispatch with a spurious exactly-once violation."""
        tid, inv, row, evidence = self.start_agy_multi()
        self.close_first_exhaustion(tid, inv, row, evidence)
        # first retry: both groups effectively unadmittable — force claude's
        # group to zero capacity so the replacement defers
        depleted_probe = fake_capacity_probe(
            groups={"Gemini Models": 0.0, "Claude and GPT models": 0.0})
        task = TS.get_task(self.db, tid)
        action, detail = EX.resume(self.db, task, self.checkout, inv, self.pol, self.launcher,
                                   allow_supervised_read_only=True,
                                   terminal_probe=probe_state("running"),
                                   capacity_probe=depleted_probe,
                                   quota_probe_cache=CAP.QuotaProbeCache())
        self.assertNotEqual(action, "dispatched", detail)
        self.assertEqual(TS.get_task(self.db, tid)["state"], "deferred")
        rows = self.lineage_rows(tid)
        self.assertEqual(rows[0]["status"], "deferred")
        self.assertIsNone(rows[0]["replacement_attempt_id"])
        # later retry with capacity back: the chain binds the launching attempt
        action, detail = self.resume(tid, inv, terminal_probe=probe_state("running"))
        self.assertEqual(action, "dispatched", detail)
        rows = self.lineage_rows(tid)
        self.assertEqual(rows[0]["status"], "dispatched")
        self.assertEqual(rows[0]["replacement_attempt_id"],
                         self.launched[-1]["metadata"]["attempt_id"])

    def test_lost_receipt_ambiguity_never_triggers_failover(self):
        """4.3: when the launch receipt is lost, even perfect stream exhaustion
        evidence cannot prove exactly one matching worker reached unambiguous
        termination — no close, no quarantine, no failover replacement."""
        tid, inv, row, evidence = self.start_agy_multi()
        # erase the receipt from attempt evidence: the launch is unwitnessed
        stripped = dict(evidence)
        stripped.pop("receipt", None)
        self.db.execute("UPDATE attempts SET evidence=? WHERE id=?",
                        (json.dumps(stripped), row["id"]))
        self.db.commit()
        self.exhaust_stream(row, evidence)
        for _ in range(2):
            action, detail = self.resume(tid, inv, terminal_probe=probe_state("running"),
                                         recovery_launcher=None)
            self.assertNotEqual(action, "dispatched", detail)
            self.assertNotEqual(action, "capacity-exhausted", detail)
        self.assertFalse(self.lineage_rows(tid))
        self.assertEqual(self.db.execute(
            "SELECT COUNT(*) c FROM quota_observations").fetchone()["c"], 0)
        self.assertEqual(len(self.launched), 1)

    def test_failover_lineage_unique_per_exhausted_attempt(self):
        """each exhaustion in a chain produces exactly one lineage row keyed to
        its own exhausted attempt — the audit trail never merges or repeats"""
        pol = P.load_policy({"orchestration": {"capacity": {"failover_count": 2}}})
        inv = [frontier("antigravity", "gemini-4-neon", "google", 0.9, ctx=1000000),
               frontier("antigravity", "claude-opus-5-5", "anthropic", 0.9)]
        tid, action, detail = EX.run_task(self.db, "implement a small feature", self.checkout,
                                          inv, pol, self.launcher,
                                          allow_supervised_read_only=True, **capacity_kwargs())
        self.assertEqual(action, "dispatched", detail)
        exhausted_ids = []
        for _ in range(2):
            row = self.db.execute(
                "SELECT id, evidence FROM attempts WHERE task_id=? ORDER BY started_ts DESC LIMIT 1",
                (tid,)).fetchone()
            evidence = json.loads(row["evidence"])
            self.exhaust_stream(row, evidence)
            task = TS.get_task(self.db, tid)
            action, detail = EX.resume(self.db, task, self.checkout, inv, pol, self.launcher,
                                       allow_supervised_read_only=True,
                                       terminal_probe=probe_state("running"), **capacity_kwargs())
            self.assertEqual(action, "capacity-exhausted", detail)
            exhausted_ids.append(row["id"])
            # let the failover replacement dispatch
            task = TS.get_task(self.db, tid)
            action, detail = EX.resume(self.db, task, self.checkout, inv, pol, self.launcher,
                                       allow_supervised_read_only=True,
                                       terminal_probe=probe_state("running"), **capacity_kwargs())
        rows = self.lineage_rows(tid)
        self.assertEqual(len(rows), 2)
        self.assertEqual(sorted(r["exhausted_attempt_id"] for r in rows), sorted(exhausted_ids))
        self.assertEqual(len({r["exhausted_attempt_id"] for r in rows}), 2)
        self.assertEqual([r["failover_index"] for r in rows], [1, 2])

class TestUsageAccounting(ExecCase):
    """ws5 spec scenarios: raw usage extraction and idempotent normalized
    accounting for successful and failed metered attempts."""

    def with_conversion(self):
        cap = self.pol["capacity"]
        cap["quota_conversion_units_per_window"] = {
            "antigravity": {"Gemini Models": {"5h": 100000, "weekly": 700000},
                            "Claude and GPT models": {"5h": 100000, "weekly": 700000}}}
        return cap

    def start(self, conversion=True):
        if conversion:
            self.with_conversion()
        inv = [frontier("antigravity", "gemini-4-neon", "google", 0.9, ctx=1000000)]
        tid, action, detail = EX.run_task(self.db, "implement a small feature", self.checkout,
                                          inv, self.pol, self.launcher,
                                          allow_supervised_read_only=True, **capacity_kwargs())
        self.assertEqual(action, "dispatched", detail)
        row = self.db.execute("SELECT id, evidence FROM attempts WHERE task_id=?", (tid,)).fetchone()
        return tid, inv, row, json.loads(row["evidence"])

    def write_stream(self, evidence, events):
        path = evidence["receipt"]["runtime_pin"]["stream_log"]
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            for event in events:
                f.write(json.dumps(event) + "\n")
        return path

    def resume(self, tid, inv):
        return EX.resume(self.db, TS.get_task(self.db, tid), self.checkout, inv, self.pol,
                         self.launcher, allow_supervised_read_only=True, **capacity_kwargs())

    def usage_rows(self, attempt_id):
        return self.db.execute("""SELECT * FROM usage_observations
            WHERE attempt_id=? ORDER BY kind""", (attempt_id,)).fetchall()

    def test_failed_review_still_records_consumption_once(self):
        """Spec scenario: capacity exhaustion after reported usage — raw
        counters recorded once even though no result artifact exists."""
        tid, inv, row, evidence = self.start()
        self.write_stream(evidence, [agy_init_event(self.checkout),
                                     agy_result_error("5-hour third-party usage limit reached. Resets in 4h47m24s.")])
        self.resume(tid, inv)
        rows = self.usage_rows(row["id"])
        terminal = [r for r in rows if r["kind"] == "terminal-cumulative"]
        self.assertEqual(len(terminal), 1)
        counters = json.loads(terminal[0]["counters"])
        self.assertEqual(counters.get("input_tokens"), 500)
        self.assertEqual(terminal[0]["session_identity"], "conv-test")

    def test_repeated_recording_is_idempotent_no_op(self):
        """Spec scenario: reapplying identical terminal evidence is a no-op."""
        tid, inv, row, evidence = self.start()
        kwargs = dict(db=self.db, attempt_id=row["id"], integration="antigravity",
                      quota_group="Gemini Models", session_identity="conv-1",
                      terminal_usage={"input_tokens": 1000, "output_tokens": 200},
                      capacity_policy=self.pol["capacity"])
        CAP.record_usage_observations(**kwargs)
        first = self.usage_rows(row["id"])
        CAP.record_usage_observations(**kwargs)
        second = self.usage_rows(row["id"])
        self.assertEqual([r["id"] for r in first], [r["id"] for r in second])
        self.assertEqual(len(second), 1)

    def test_terminal_cumulative_supersedes_partial_in_normalization(self):
        """Spec scenario: partial usage before terminal cumulative — normalized
        accounting uses the cumulative counters and never adds partials."""
        tid, inv, row, evidence = self.start()
        cap = self.with_conversion()
        # the dispatch already created the real final admission + active
        # reservations for this attempt — fractions math is what this verifies
        result = CAP.record_usage_observations(
            self.db, row["id"], "antigravity", "Gemini Models", "conv-1",
            partial_usage={"input_tokens": 300, "output_tokens": 40},
            terminal_usage={"input_tokens": 1000, "output_tokens": 200, "thinking_tokens": 0,
                            "cache_read_tokens": 0, "total_tokens": 1200},
            capacity_policy=cap)
        self.assertTrue(result["superseded"])
        # cumulative units: 1000 + 200 = 1200 — never plus the partial 340
        self.assertAlmostEqual(result["usage_fractions"]["5h"], 1200 / 100000)
        rows = self.usage_rows(row["id"])
        partial_row = [r for r in rows if r["kind"] == "partial"][0]
        self.assertIsNotNone(partial_row["superseded_by"])
        terminal_row = [r for r in rows if r["kind"] == "terminal-cumulative"][0]
        self.assertEqual(json.loads(terminal_row["normalized"])["weighted_units"], 1200)

    def test_unknown_conversion_remains_unconverted_evidence(self):
        """Spec: unknown conversion is labelled unconverted, never zero cost."""
        tid, inv, row, evidence = self.start(conversion=False)
        result = CAP.record_usage_observations(
            self.db, row["id"], "antigravity", "Gemini Models", "conv-1",
            terminal_usage={"input_tokens": 1000, "output_tokens": 200},
            capacity_policy=self.pol["capacity"])
        self.assertEqual(result["conversion"], "unconverted")
        self.assertIsNone(result["usage_fractions"])
        rows = self.usage_rows(row["id"])
        self.assertEqual(rows[0]["conversion"], "unconverted")

    def test_init_then_error_close_captures_usage_end_to_end(self):
        """5.1: usage extraction works on the init-then-error stream shape."""
        tid, inv, row, evidence = self.start()
        self.write_stream(evidence, [agy_init_event(self.checkout),
                                     agy_result_error("5-hour third-party usage limit reached. Resets in 4h47m24s.")])
        self.resume(tid, inv)
        rows = self.usage_rows(row["id"])
        self.assertTrue(rows, "close must persist usage observations end to end")
        self.assertTrue(any(r["kind"] == "terminal-cumulative" for r in rows))

    def test_close_replaces_estimates_with_measured_actuals_in_ledger(self):
        """Spec 5.2 core: understood units update the admission ledger — the
        reservation's held estimate is replaced by the measured fraction at
        close, so subsequent headroom reflects actual consumption."""
        tid, inv, row, evidence = self.start()
        before = self.db.execute("""SELECT window, reserved_fraction FROM capacity_reservations
            WHERE attempt_id=? AND status='active'""", (row["id"],)).fetchall()
        self.assertTrue(before, "dispatch must hold active reservations")
        estimates = {r["window"]: r["reserved_fraction"] for r in before}
        for w, est in estimates.items():
            self.assertIsNotNone(est, f"dispatch must hold a numeric {w} estimate for this test to discriminate")
        self.write_stream(evidence, [agy_init_event(self.checkout),
                                     agy_result_error("5-hour third-party usage limit reached. Resets in 4h47m24s.")])
        self.resume(tid, inv)
        after = self.db.execute("""SELECT * FROM capacity_reservations
            WHERE attempt_id=?""", (row["id"],)).fetchall()
        self.assertTrue(after)
        for r in after:
            self.assertEqual(r["status"], "reconciled")
            rev = json.loads(r["evidence"])
            measured = rev.get("terminal_usage_fraction")
            self.assertIsNotNone(measured, f"window {r['window']} must carry measured actuals")
            # fixture usage: 500 input + 10 output = 510 units over 100000/700000
            expected = 510 / (100000 if r["window"] == "5h" else 700000)
            self.assertAlmostEqual(measured, expected, places=8)
            self.assertAlmostEqual(r["reserved_fraction"], expected, places=8)
            self.assertEqual(rev.get("original_estimated_fraction"), estimates[r["window"]])
            self.assertNotEqual(estimates[r["window"]], expected,
                                "test only discriminates when estimate differs from actuals")

    def test_measured_consumption_reduces_subsequent_admission_headroom(self):
        """Spec scenario: failed manual-evidence attempt affects admission —
        subsequent admission evaluation sees the measured reduction, replacing
        the estimate rather than adding to it."""
        tid, inv, row, evidence = self.start()
        windows = {"5h": {"remaining_fraction": 0.9, "reset_ts": None},
                   "weekly": {"remaining_fraction": 0.9, "reset_ts": None}}
        cost = CAP.estimate_cost("small prompt", {}, "implement", self.pol["capacity"],
                                 integration="antigravity", quota_group="Gemini Models",
                                 windows=list(windows))
        # probe evidence captured before the close: its remaining fraction does
        # not yet include the attempt's consumption, so the reconciled
        # reservation must carry it — exactly the production admission case
        probe_ts = time.time()
        before = CAP.evaluate_capacity_fit(
            self.db, "antigravity", "Gemini Models", windows, cost, probe_ts)
        pre_5h = before["headroom"]["windows"]["5h"]["effective_remaining"]
        self.write_stream(evidence, [agy_init_event(self.checkout),
                                     agy_result_error("5-hour third-party usage limit reached. Resets in 4h47m24s.")])
        self.resume(tid, inv)
        after = CAP.evaluate_capacity_fit(
            self.db, "antigravity", "Gemini Models", windows, cost, probe_ts)
        post_5h = after["headroom"]["windows"]["5h"]["effective_remaining"]
        # measured: 510 units / 100000 = 0.0051 of the 5h window; the estimate
        # held at dispatch is replaced, so effective headroom is provider minus
        # the measured fraction exactly
        self.assertAlmostEqual(post_5h, 0.9 - 510 / 100000, places=8)
        self.assertLess(post_5h, 0.9,
                        "measured consumption must reduce admission headroom below the provider-reported fraction")
        # replacing the large dispatch estimate with small measured actuals
        # correctly FREES headroom — accounting moves either direction truthfully
        self.assertGreater(post_5h, pre_5h)

    def test_unconverted_close_never_zeroes_the_ledger(self):
        """Spec: unknown conversion stays visible unconverted evidence — the
        estimate stands as conservative consumption, never zero cost."""
        # bounded fallback estimates exist at dispatch even though conversion
        # is unknown — the test discriminates numeric preservation, not vacuity
        self.pol["capacity"]["unknown_conversion_fractions"] = {"5h": 0.2, "weekly": 0.1}
        tid, inv, row, evidence = self.start(conversion=False)
        before = self.db.execute("""SELECT window, reserved_fraction FROM capacity_reservations
            WHERE attempt_id=? AND status='active'""", (row["id"],)).fetchall()
        estimates = {r["window"]: r["reserved_fraction"] for r in before}
        self.write_stream(evidence, [agy_init_event(self.checkout),
                                     agy_result_error("5-hour third-party usage limit reached. Resets in 4h47m24s.")])
        self.resume(tid, inv)
        after = self.db.execute("""SELECT * FROM capacity_reservations
            WHERE attempt_id=?""", (row["id"],)).fetchall()
        self.assertTrue(after)
        for r in after:
            rev = json.loads(r["evidence"])
            self.assertIsNone(rev.get("terminal_usage_fraction"))
            self.assertIsNotNone(estimates[r["window"]],
                                 "fallback estimates must be numeric for this test to discriminate")
            self.assertAlmostEqual(r["reserved_fraction"], estimates[r["window"]],
                                   msg="unconverted consumption must keep the estimate, never zero")
        rows = self.usage_rows(row["id"])
        self.assertEqual([r["conversion"] for r in rows], ["unconverted"])

    def test_successful_attempt_usage_recorded_end_to_end(self):
        """Spec: successful attempts count too — the artifact-close path
        records terminal counters and reconciles measured actuals."""
        tid, inv, row, evidence = self.start()
        self.with_conversion()
        success = {"event": "result", "result": {
            "conversation_id": "conv-test", "status": "SUCCESS", "response": "done",
            "num_turns": 2, "duration_seconds": 30.0,
            "usage": {"input_tokens": 900, "output_tokens": 100, "thinking_tokens": 0,
                      "cache_read_tokens": 0, "total_tokens": 1000}}}
        self.write_stream(evidence, [agy_init_event(self.checkout), success])
        task = TS.get_task(self.db, tid)
        self.artifact(task, task["phase"])
        self.resume(tid, inv)
        rows = self.usage_rows(row["id"])
        terminal = [r for r in rows if r["kind"] == "terminal-cumulative"]
        self.assertEqual(len(terminal), 1, "success close must record terminal usage")
        self.assertEqual(json.loads(terminal[0]["counters"])["input_tokens"], 900)
        self.assertEqual(terminal[0]["conversion"], "normalized")
        reservations = self.db.execute("""SELECT * FROM capacity_reservations
            WHERE attempt_id=?""", (row["id"],)).fetchall()
        self.assertTrue(reservations)
        for r in reservations:
            rev = json.loads(r["evidence"])
            expected = 1000 / (100000 if r["window"] == "5h" else 700000)
            self.assertAlmostEqual(rev.get("terminal_usage_fraction"), expected, places=8)
        attempt_row = self.db.execute("SELECT usage FROM attempts WHERE id=?",
                                      (row["id"],)).fetchone()
        self.assertIsNotNone(attempt_row["usage"],
                             "the success close must persist counters on the attempt row")

    def test_conflicting_terminal_evidence_never_rewrites_and_yields_no_fractions(self):
        """Evidence corruption defense: a conflicting terminal reapplication
        keeps the durable counters, flags the conflict, and returns no
        fractions — the reservation estimate stands."""
        tid, inv, row, evidence = self.start()
        cap = self.with_conversion()
        first = CAP.record_usage_observations(
            self.db, row["id"], "antigravity", "Gemini Models", "conv-test",
            terminal_usage={"input_tokens": 1000, "output_tokens": 200},
            capacity_policy=cap)
        self.assertEqual(first["conversion"], "normalized")
        self.assertIsNotNone(first["usage_fractions"])
        conflict = CAP.record_usage_observations(
            self.db, row["id"], "antigravity", "Gemini Models", "conv-test",
            terminal_usage={"input_tokens": 9999, "output_tokens": 200},
            capacity_policy=cap)
        self.assertTrue(conflict["conflict"])
        self.assertIsNone(conflict["usage_fractions"])
        rows = self.usage_rows(row["id"])
        self.assertEqual(len(rows), 1)
        self.assertEqual(json.loads(rows[0]["counters"])["input_tokens"], 1000,
                         "durable counters must never be silently rewritten")
        self.assertEqual(rows[0]["conversion"], "normalized")
        self.assertEqual(conflict["conversion"], "normalized",
                         "result reports the durable row state, not the conflicting input")

    def test_devin_usage_persists_without_admission_row(self):
        """F8/spec: devin is unmetered — no capacity admission exists — yet
        provider usage evidence must still persist keyed by attempt/session,
        conversion unconverted, never feeding the admission ledger."""
        inv = [swe("swe-2-1-high", "high")]
        tid, action, detail = EX.run_task(self.db, "implement a small feature", self.checkout,
                                          inv, self.pol, self.launcher,
                                          allow_supervised_read_only=True, **capacity_kwargs())
        self.assertEqual(action, "dispatched", detail)
        row = self.db.execute("SELECT id, evidence FROM attempts WHERE task_id=?", (tid,)).fetchone()
        admissions = self.db.execute(
            "SELECT COUNT(*) FROM capacity_admissions WHERE attempt_id=?", (row["id"],)).fetchone()[0]
        self.assertEqual(admissions, 0, "test premise: devin is unmetered, no admission row")
        usage = {"input_tokens": 4200, "output_tokens": 300, "total_tokens": 4500}

        def probe_with_usage(receipt, ev):
            return {"session_id": "devin-sess-1", "usage": usage}

        evidence = json.loads(row["evidence"])
        task = TS.get_task(self.db, tid)
        EX.resume(self.db, task, self.checkout, inv, self.pol, self.launcher,
                  allow_supervised_read_only=True,
                  terminal_probe=probe_state("exited"), session_probe=probe_with_usage,
                  **capacity_kwargs())
        rows = self.usage_rows(row["id"])
        self.assertTrue(rows, "unmetered attempts must still persist raw usage evidence")
        terminal = [r for r in rows if r["kind"] == "terminal-cumulative"]
        self.assertEqual(len(terminal), 1)
        self.assertEqual(terminal[0]["session_identity"], "devin-sess-1")
        self.assertEqual(terminal[0]["conversion"], "unconverted",
                         "no admission windows means nothing to convert against")
        self.assertEqual(json.loads(terminal[0]["counters"])["input_tokens"], 4200)
        # and no reconciliation side effects exist without reservations
        reservations = self.db.execute(
            "SELECT COUNT(*) FROM capacity_reservations WHERE attempt_id=?", (row["id"],)).fetchone()[0]
        self.assertEqual(reservations, 0)

    def test_partial_rollforward_updates_raw_counters_without_crashing(self):
        """R2-F1: repeated partial applications must not crash on sqlite3.Row
        access — counters roll forward for operator visibility, never normalize."""
        tid, inv, row, evidence = self.start()
        CAP.record_usage_observations(
            self.db, row["id"], "antigravity", "Gemini Models", "conv-1",
            partial_usage={"input_tokens": 300, "output_tokens": 40},
            capacity_policy=self.pol["capacity"])
        second = CAP.record_usage_observations(
            self.db, row["id"], "antigravity", "Gemini Models", "conv-1",
            partial_usage={"input_tokens": 500, "output_tokens": 60},
            capacity_policy=self.pol["capacity"])
        rows = self.usage_rows(row["id"])
        partial = [r for r in rows if r["kind"] == "partial"]
        self.assertEqual(len(partial), 1)
        self.assertEqual(json.loads(partial[0]["counters"])["input_tokens"], 500,
                         "counters must roll forward to the latest observation")
        self.assertEqual(partial[0]["conversion"], "unconverted")
        self.assertEqual(second["conversion"], "unconverted",
                         "R2-F9: result reports durable state, never None")
        self.assertIsNone(second["usage_fractions"])

    def test_contradictory_terminal_stream_never_normalizes_usage(self):
        """R2-F7: contradictory terminal events corrupt the evidence chain —
        neither declaration's counters may replace the estimate, even when the
        artifact close path performs the extraction."""
        tid, inv, row, evidence = self.start()
        events = [agy_init_event(self.checkout),
                  {"event": "result", "result": {
                      "conversation_id": "conv-test", "status": "SUCCESS", "response": "x",
                      "num_turns": 1, "duration_seconds": 1.0,
                      "usage": {"input_tokens": 10, "output_tokens": 5}}},
                  {"event": "result", "result": {
                      "conversation_id": "conv-test", "status": "ERROR",
                      "usage": {"input_tokens": 10, "output_tokens": 5}}}]
        self.write_stream(evidence, events)
        # a valid result artifact forces the artifact close path — extraction
        # runs and must distrust the contradictory stream. Without it the pass
        # never closes and every assertion below passes vacuously.
        artifact_path = evidence["artifact"]
        os.makedirs(os.path.dirname(artifact_path), exist_ok=True)
        full = self.db.execute("SELECT phase, role FROM attempts WHERE id=?", (row["id"],)).fetchone()
        with open(artifact_path, "w") as f:
            json.dump({"schema_version": 1, "task_id": tid, "attempt_id": row["id"],
                       "phase": full["phase"], "role": full["role"], "status": "success",
                       "summary": "ok"}, f)
        before = self.db.execute("""SELECT window, reserved_fraction FROM capacity_reservations
            WHERE attempt_id=? AND status='active'""", (row["id"],)).fetchall()
        estimates = {r["window"]: r["reserved_fraction"] for r in before}
        kwargs = dict(capacity_kwargs(), terminal_probe=probe_state("exited"))
        action, detail = EX.resume(self.db, TS.get_task(self.db, tid), self.checkout, inv, self.pol,
                  self.launcher, allow_supervised_read_only=True, **kwargs)
        self.assertNotEqual(action, "waiting", detail)
        attempt = self.db.execute("SELECT usage, evidence, ended_ts FROM attempts WHERE id=?",
                                  (row["id"],)).fetchone()
        self.assertIsNotNone(attempt["ended_ts"], "the artifact close must actually happen")
        close_evidence = json.loads(attempt["evidence"] or "{}")
        self.assertIn("contradictory", close_evidence.get("usage_extraction_error", ""),
                      "extraction must record why the counters were distrusted")
        self.assertIsNone(attempt["usage"])
        self.assertEqual([r for r in self.usage_rows(row["id"])
                          if r["kind"] == "terminal-cumulative"], [],
                         "contradictory counters must never become durable terminal rows")
        after = self.db.execute("""SELECT * FROM capacity_reservations
            WHERE attempt_id=?""", (row["id"],)).fetchall()
        for r in after:
            rev = json.loads(r["evidence"])
            self.assertIsNone(rev.get("terminal_usage_fraction"),
                              "contradictory usage must never normalize into the ledger")
            self.assertAlmostEqual(r["reserved_fraction"], estimates[r["window"]])

    def test_double_close_is_once_only(self):
        """R2-F4: a second terminal close for the same attempt raises rather
        than overwriting the first close's evidence."""
        tid, inv, row, evidence = self.start()
        TS.finish_attempt(self.db, row["id"], "terminal-failure")
        with self.assertRaises(EX.CAP.CapacityReservationError):
            EX.finish_terminal_attempt(self.db, row["id"], "success")

    def test_burn_projection_sweep_exports_for_committed_rows(self):
        """R2-F6: burns are a replayable projection — the sweep exports exactly
        once for any closed attempt with durable terminal usage."""
        tid, inv, row, evidence = self.start()
        CAP.record_usage_observations(
            self.db, row["id"], "antigravity", "Gemini Models", "conv-test",
            terminal_usage={"input_tokens": 900, "output_tokens": 100, "total_tokens": 1000},
            capacity_policy=self.pol["capacity"])
        TS.finish_attempt(self.db, row["id"], "success")
        from subr import store
        self.assertEqual([b for b in store.load_burns()
                          if b.get("key") == "subr-attempt:" + row["id"]], [])
        first = EX.export_missing_usage_burns(self.db)
        self.assertEqual(first, 1)
        second = EX.export_missing_usage_burns(self.db)
        self.assertEqual(second, 0, "projection is idempotent across sweeps")
        burns = [b for b in store.load_burns() if b.get("key") == "subr-attempt:" + row["id"]]
        self.assertEqual(len(burns), 1)
        self.assertEqual(burns[0]["tokens"], 1000)

    def test_devin_acu_budget_never_receives_token_burns(self):
        """R2-F2: devin's ACU-denominated budget must never receive token
        exports — unit corruption would exhaust it instantly."""
        self.assertFalse(EX.export_usage_burn("att-devin-1", "devin", "swe-2-1-high",
                                              {"input_tokens": 4200, "total_tokens": 4500}))
        from subr import store
        self.assertEqual([b for b in store.load_burns() if b.get("key") == "subr-attempt:att-devin-1"], [])

    def test_burn_fallback_sum_excludes_cache_reads(self):
        """R2-F5: provider total semantics exclude cache reads — the fallback
        sum mirrors input+output+thinking, never the cache-inflated total."""
        usage = {"input_tokens": 100, "output_tokens": 50, "thinking_tokens": 10,
                 "cache_read_tokens": 900000}
        self.assertTrue(EX.export_usage_burn("att-cache-1", "antigravity", "m", usage))
        from subr import store
        burn = [b for b in store.load_burns() if b.get("key") == "subr-attempt:att-cache-1"][0]
        self.assertEqual(burn["tokens"], 160)

    def test_artifact_close_defers_while_process_alive_within_grace(self):
        """R2-F3: a valid artifact plus a provably-running process defers the
        close — terminal usage evidence is still arriving."""
        tid, inv, row, evidence = self.start()
        # stream has init only — terminal event not yet flushed
        self.write_stream(evidence, [agy_init_event(self.checkout)])
        artifact_path = evidence["artifact"]
        os.makedirs(os.path.dirname(artifact_path), exist_ok=True)
        full = self.db.execute("SELECT phase, role FROM attempts WHERE id=?", (row["id"],)).fetchone()
        with open(artifact_path, "w") as f:
            json.dump({"schema_version": 1, "task_id": tid, "attempt_id": row["id"],
                       "phase": full["phase"], "role": full["role"], "status": "success",
                       "summary": "ok"}, f)
        # fresh artifact (age ~0) + running process → defer
        kwargs = dict(capacity_kwargs(), terminal_probe=probe_state("running"))
        action, detail = EX.resume(self.db, TS.get_task(self.db, tid), self.checkout, inv,
                                   self.pol, self.launcher, allow_supervised_read_only=True, **kwargs)
        self.assertEqual(action, "waiting", detail)
        self.assertIn("terminal usage evidence", detail)
        self.assertEqual(self.usage_rows(row["id"]), [],
                         "a deferred close must not record partial-only accounting prematurely")
        # the defer anchor is coordinator-owned and durable
        anchored = json.loads(self.db.execute("SELECT evidence FROM attempts WHERE id=?",
                                              (row["id"],)).fetchone()["evidence"] or "{}")
        self.assertIsInstance(anchored.get("usage_settling_first_observed_ts"), (int, float),
                              "first observation must persist in attempt evidence")
        # part 2 (anti-wedge): a lingering worker keeps the artifact mtime fresh
        # — but the coordinator anchor has aged past grace, so the close must
        # proceed degraded rather than wait forever
        os.utime(artifact_path, None)  # worker re-touches: mtime fresh again
        TS.update_attempt_evidence(self.db, row["id"],
                                   {"usage_settling_first_observed_ts": time.time() - 400})
        kwargs2 = dict(capacity_kwargs(), terminal_probe=probe_state("running"))
        action2, detail2 = EX.resume(self.db, TS.get_task(self.db, tid), self.checkout, inv,
                                     self.pol, self.launcher, allow_supervised_read_only=True, **kwargs2)
        self.assertNotEqual(action2, "waiting", detail2)
        closed = json.loads(self.db.execute("SELECT evidence, ended_ts FROM attempts WHERE id=?",
                                            (row["id"],)).fetchone()["evidence"] or "{}")
        self.assertIn("settling grace expired", closed.get("usage_settling_note", ""),
                      "the degraded close must record why measured usage is absent")

    def test_burn_export_stamps_consumption_time_not_sweep_time(self):
        """R3-F1: a delayed projection must charge the window the worker
        actually burned — the stamp is the attempt end, never the sweep time,
        or rolling windows re-charge expired consumption against fresh ones."""
        tid, inv, row, evidence = self.start()
        CAP.record_usage_observations(
            self.db, row["id"], "antigravity", "Gemini Models", "conv-test",
            terminal_usage={"input_tokens": 900, "output_tokens": 100, "total_tokens": 1000},
            capacity_policy=self.pol["capacity"])
        TS.finish_attempt(self.db, row["id"], "success")
        old_end = time.time() - 8 * 86400  # closed eight days ago, sweep delayed
        self.db.execute("UPDATE attempts SET ended_ts=? WHERE id=?", (old_end, row["id"]))
        self.db.commit()
        self.assertEqual(EX.export_missing_usage_burns(self.db, now=time.time()), 1)
        from subr import store
        burn = [b for b in store.load_burns() if b.get("key") == "subr-attempt:" + row["id"]][0]
        self.assertAlmostEqual(burn["ts"], old_end, delta=2.0,
                               msg="the burn must charge the consumption-time window")

    def test_final_close_exports_burn_in_the_closing_pass_itself(self):
        """R3-F1: the burn for a close must be projected by the end of the very
        pass that closed it — once a task completes, the terminal-state early
        return means no later pass can ever pick it up."""
        tid, inv, row, evidence = self.start()
        self.write_stream(evidence, [agy_init_event(self.checkout), agy_result_success()])
        artifact_path = evidence["artifact"]
        os.makedirs(os.path.dirname(artifact_path), exist_ok=True)
        full = self.db.execute("SELECT phase, role FROM attempts WHERE id=?", (row["id"],)).fetchone()
        with open(artifact_path, "w") as f:
            json.dump({"schema_version": 1, "task_id": tid, "attempt_id": row["id"],
                       "phase": full["phase"], "role": full["role"], "status": "success",
                       "summary": "ok"}, f)
        kwargs = dict(capacity_kwargs(), terminal_probe=probe_state("exited"))
        action, detail = EX.resume(self.db, TS.get_task(self.db, tid), self.checkout, inv,
                                   self.pol, self.launcher, allow_supervised_read_only=True, **kwargs)
        self.assertNotEqual(action, "waiting", detail)
        self.assertIsNotNone(self.db.execute("SELECT ended_ts FROM attempts WHERE id=?",
                                             (row["id"],)).fetchone()["ended_ts"])
        from subr import store
        burns = [b for b in store.load_burns() if b.get("key") == "subr-attempt:" + row["id"]]
        self.assertEqual(len(burns), 1,
                         "the closing pass itself must project the burn — no later pass may be needed")
        self.assertEqual(burns[0]["tokens"], 1000)

    def test_artifactless_close_exports_burn_in_the_closing_pass_itself(self):
        """R3-F1: the artifactless terminal close ends its pass with a return
        and has no explicit post-close export — only the pass-end sweep can
        project its burn, and it must do so in that very pass: once no
        non-terminal task remains, no later pass exists to pick it up."""
        tid, inv, row, evidence = self.start()
        self.write_stream(evidence, [agy_init_event(self.checkout),
                                     agy_result_error("provider exploded")])
        # no result artifact: the close_terminal_outcome path closes the attempt
        # and returns — the burn must still be projected before the pass ends
        kwargs = dict(capacity_kwargs(), terminal_probe=probe_state("exited"))
        action, detail = EX.resume(self.db, TS.get_task(self.db, tid), self.checkout, inv,
                                   self.pol, self.launcher, allow_supervised_read_only=True, **kwargs)
        self.assertIsNotNone(self.db.execute("SELECT ended_ts FROM attempts WHERE id=?",
                                             (row["id"],)).fetchone()["ended_ts"],
                             f"close must happen: {action} {detail}")
        from subr import store
        burns = [b for b in store.load_burns() if b.get("key") == "subr-attempt:" + row["id"]]
        self.assertEqual(len(burns), 1,
                         "the pass-end sweep must project closes that end their own pass")
        self.assertEqual(burns[0]["tokens"], 510)

    def test_pin_mismatch_not_masked_by_usage_settling_defer(self):
        """R3-F3: integrity evidence dominates settling — a wrong-model worker
        with a fresh artifact and a live process blocks on pin-mismatch
        immediately rather than deferring for terminal usage evidence."""
        tid, inv, row, evidence = self.start()
        evidence["receipt"]["runtime_pin"] = dict(evidence["receipt"]["runtime_pin"])
        evidence["receipt"]["runtime_pin"]["status"] = "pending"
        self.db.execute("UPDATE attempts SET evidence=? WHERE id=?",
                        (json.dumps(evidence), row["id"]))
        self.db.commit()
        self.write_stream(evidence, [agy_init_event(self.checkout, model="gemini-4-neon-low")])
        artifact_path = evidence["artifact"]
        os.makedirs(os.path.dirname(artifact_path), exist_ok=True)
        full = self.db.execute("SELECT phase, role FROM attempts WHERE id=?", (row["id"],)).fetchone()
        with open(artifact_path, "w") as f:
            json.dump({"schema_version": 1, "task_id": tid, "attempt_id": row["id"],
                       "phase": full["phase"], "role": full["role"], "status": "success",
                       "summary": "ok"}, f)
        # fresh artifact + provably live process: if the defer ran before the
        # pin audit this pass would return 'waiting' instead of failing closed
        kwargs = dict(capacity_kwargs(), terminal_probe=probe_state("running"))
        action, detail = EX.resume(self.db, TS.get_task(self.db, tid), self.checkout, inv,
                                   self.pol, self.launcher, allow_supervised_read_only=True, **kwargs)
        self.assertEqual(action, "pin-mismatch", detail)

    def test_burn_export_rejects_unrepresentable_timestamps(self):
        """R4-F3: bool/NaN/non-positive caller timestamps never occupy the
        dedupe key with a burn no window can ever charge."""
        from subr import store
        usage = {"input_tokens": 100, "total_tokens": 100}
        # bool and NaN consumed_ts fall through to the wall clock, never to json NaN
        self.assertTrue(EX.export_usage_burn("att-ts-1", "antigravity", "m", usage, consumed_ts=True))
        self.assertTrue(EX.export_usage_burn("att-ts-2", "antigravity", "m", usage, consumed_ts=float("nan")))
        for key in ("att-ts-1", "att-ts-2"):
            burn = [b for b in store.load_burns() if b.get("key") == "subr-attempt:" + key][0]
            self.assertIsInstance(burn["ts"], (int, float))
            self.assertNotIsInstance(burn["ts"], bool)
            self.assertTrue(math.isfinite(burn["ts"]) and burn["ts"] > 0)

    def test_post_close_evidence_write_is_noop(self):
        """R4-F4: a terminal close is immutable — evidence enrichment racing
        the close from another pass must never mutate the closed record."""
        tid, inv, row, evidence = self.start()
        TS.finish_attempt(self.db, row["id"], "success")
        before = self.db.execute("SELECT evidence FROM attempts WHERE id=?",
                                 (row["id"],)).fetchone()["evidence"]
        TS.update_attempt_evidence(self.db, row["id"], {"late_key": "late-value"})
        after = self.db.execute("SELECT evidence FROM attempts WHERE id=?",
                                (row["id"],)).fetchone()["evidence"]
        self.assertEqual(before, after, "closed attempt evidence must be immutable")

    def test_missing_stream_close_records_extraction_marker(self):
        """R4-F6: a close whose stream log never existed must record why the
        reservation reconciled on the estimate rather than measured actuals."""
        tid, inv, row, evidence = self.start()
        artifact_path = evidence["artifact"]
        os.makedirs(os.path.dirname(artifact_path), exist_ok=True)
        full = self.db.execute("SELECT phase, role FROM attempts WHERE id=?", (row["id"],)).fetchone()
        with open(artifact_path, "w") as f:
            json.dump({"schema_version": 1, "task_id": tid, "attempt_id": row["id"],
                       "phase": full["phase"], "role": full["role"], "status": "success",
                       "summary": "ok"}, f)
        # no stream written at all — extraction must degrade with explicit evidence
        kwargs = dict(capacity_kwargs(), terminal_probe=probe_state("exited"))
        action, detail = EX.resume(self.db, TS.get_task(self.db, tid), self.checkout, inv,
                                   self.pol, self.launcher, allow_supervised_read_only=True, **kwargs)
        self.assertNotEqual(action, "waiting", detail)
        closed = json.loads(self.db.execute("SELECT evidence FROM attempts WHERE id=?",
                                            (row["id"],)).fetchone()["evidence"] or "{}")
        self.assertIn("no stream log found", closed.get("usage_extraction_error", ""))

    def test_cross_key_supersession_when_conversation_arrives_late(self):
        """R2-F8: a partial keyed by the per-attempt fallback (scan before any
        conversation evidence) is still superseded when the terminal arrives
        keyed by the real conversation id — one attempt is one session."""
        tid, inv, row, evidence = self.start()
        CAP.record_usage_observations(
            self.db, row["id"], "antigravity", "Gemini Models", None,
            partial_usage={"input_tokens": 300, "output_tokens": 40},
            capacity_policy=self.pol["capacity"])
        rows = self.usage_rows(row["id"])
        self.assertEqual(rows[0]["session_identity"], "attempt:" + row["id"])
        CAP.record_usage_observations(
            self.db, row["id"], "antigravity", "Gemini Models", "conv-real",
            terminal_usage={"input_tokens": 1000, "output_tokens": 200},
            capacity_policy=self.pol["capacity"])
        rows = self.usage_rows(row["id"])
        partial = [r for r in rows if r["kind"] == "partial"][0]
        self.assertIsNotNone(partial["superseded_by"],
                             "fallback-keyed partials supersede once the terminal exists")

    def test_crash_sweep_reconciles_with_recorded_actuals_not_estimates(self):
        """F1: a crash between usage recording and reconciliation must still
        apply measured actuals — the restart sweep reads usage_observations."""
        tid, inv, row, evidence = self.start()
        # simulate the crash window: usage rows committed, attempt terminal,
        # reservations still active
        CAP.record_usage_observations(
            self.db, row["id"], "antigravity", "Gemini Models", "conv-test",
            terminal_usage={"input_tokens": 900, "output_tokens": 100,
                            "total_tokens": 1000},
            capacity_policy=self.pol["capacity"])
        TS.finish_attempt(self.db, row["id"], "success")
        before = self.db.execute("""SELECT window, reserved_fraction FROM capacity_reservations
            WHERE attempt_id=? AND status='active'""", (row["id"],)).fetchall()
        self.assertTrue(before, "reservations must still be active for the sweep to matter")
        outcome = CAP.reconcile_crash_stale_reservations(self.db)
        self.assertGreaterEqual(outcome["reconciled"], 1)
        after = self.db.execute("""SELECT * FROM capacity_reservations
            WHERE attempt_id=?""", (row["id"],)).fetchall()
        for r in after:
            rev = json.loads(r["evidence"])
            expected = 1000 / (100000 if r["window"] == "5h" else 700000)
            self.assertAlmostEqual(rev.get("terminal_usage_fraction"), expected, places=8,
                                   msg="sweep must apply measured actuals, not the stale estimate")

    def test_identical_reapplication_is_noop_even_under_config_change(self):
        """F4/spec: reapplying identical terminal evidence is a true no-op —
        conversion config changes never mutate the durable first application."""
        tid, inv, row, evidence = self.start()
        first = CAP.record_usage_observations(
            self.db, row["id"], "antigravity", "Gemini Models", "conv-test",
            terminal_usage={"input_tokens": 1000, "output_tokens": 200},
            capacity_policy=self.pol["capacity"])
        self.assertEqual(first["conversion"], "normalized")
        rows_before = [(r["id"], r["conversion"], r["normalized"], r["counters"])
                       for r in self.usage_rows(row["id"])]
        # operator config change between applications: still a no-op
        self.pol["capacity"]["quota_conversion_units_per_window"]["antigravity"]["Gemini Models"]["5h"] = 50000
        second = CAP.record_usage_observations(
            self.db, row["id"], "antigravity", "Gemini Models", "conv-test",
            terminal_usage={"input_tokens": 1000, "output_tokens": 200},
            capacity_policy=self.pol["capacity"])
        rows_after = [(r["id"], r["conversion"], r["normalized"], r["counters"])
                      for r in self.usage_rows(row["id"])]
        self.assertEqual(rows_before, rows_after,
                         "identical reapplication must not mutate durable evidence")
        # but the durable fractions are returned so a crashed close can reconcile
        self.assertIsNotNone(second["usage_fractions"])
        self.assertAlmostEqual(second["usage_fractions"]["5h"], 1200 / 100000,
                               "returned fractions are the first application's, not recomputed")

    def test_invalid_artifact_close_records_usage(self):
        """F5: malformed completion evidence closes must still account the
        capacity the worker consumed before the evidence problem was seen."""
        tid, inv, row, evidence = self.start()
        success = {"event": "result", "result": {
            "conversation_id": "conv-test", "status": "SUCCESS", "response": "done",
            "num_turns": 1, "duration_seconds": 5.0,
            "usage": {"input_tokens": 900, "output_tokens": 100, "total_tokens": 1000}}}
        self.write_stream(evidence, [agy_init_event(self.checkout), success])
        # malformed artifact: invalid JSON content
        artifact_path = evidence["artifact"]
        os.makedirs(os.path.dirname(artifact_path), exist_ok=True)
        with open(artifact_path, "w") as f:
            f.write("{not json")
        # age the file past the malformed-settle grace
        old = time.time() - 400
        os.utime(artifact_path, (old, old))
        self.resume(tid, inv)
        rows = self.usage_rows(row["id"])
        self.assertTrue(any(r["kind"] == "terminal-cumulative" for r in rows),
                        "invalid-artifact close must record measured consumption")
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "blocked")

    def test_burn_export_dedupes_by_attempt_key(self):
        """F8: measured terminal consumption lands in the manual-window burn
        ledger exactly once — replay never double-counts."""
        tid, inv, row, evidence = self.start()
        usage = {"input_tokens": 900, "output_tokens": 100, "total_tokens": 1000}
        self.assertTrue(EX.export_usage_burn(row["id"], "antigravity", "gemini-4-neon", usage))
        self.assertFalse(EX.export_usage_burn(row["id"], "antigravity", "gemini-4-neon", usage),
                         "identical re-export must dedupe")
        from subr import store
        keys = [b.get("key") for b in store.load_burns() if b.get("key") == "subr-attempt:" + row["id"]]
        self.assertEqual(len(keys), 1)
        burns = [b for b in store.load_burns() if b.get("key") == "subr-attempt:" + row["id"]]
        self.assertEqual(burns[0]["tokens"], 1000)
        self.assertEqual(burns[0]["sub"], "antigravity")

    def test_partial_after_terminal_is_superseded_and_never_authoritative(self):
        """OCR-Q2/F4: a partial arriving after the terminal row exists is
        superseded on sight and never drives normalization."""
        tid, inv, row, evidence = self.start()
        CAP.record_usage_observations(
            self.db, row["id"], "antigravity", "Gemini Models", "conv-test",
            terminal_usage={"input_tokens": 1000, "output_tokens": 200},
            capacity_policy=self.pol["capacity"])
        replay = CAP.record_usage_observations(
            self.db, row["id"], "antigravity", "Gemini Models", "conv-test",
            partial_usage={"input_tokens": 500, "output_tokens": 90},
            capacity_policy=self.pol["capacity"])
        rows = self.usage_rows(row["id"])
        partial = [r for r in rows if r["kind"] == "partial"]
        self.assertEqual(len(partial), 1)
        self.assertIsNotNone(partial[0]["superseded_by"])
        terminal = [r for r in rows if r["kind"] == "terminal-cumulative"][0]
        self.assertEqual(json.loads(terminal["normalized"])["weighted_units"], 1200,
                         "normalization is terminal-only even after partial replay")

    def test_partial_stream_usage_captured_for_artifactless_death(self):
        """5.1: a worker dying without any terminal event still leaves partial
        step counters as raw evidence — never normalized, since per-step deltas
        cannot reconstruct session consumption — and the estimate stands."""
        scan_events = [agy_init_event(self.checkout),
                       {"event": "step_update", "step_update": {
                           "conversation_id": "conv-test", "step_index": 1, "state": "DONE",
                           "step_type": "agent_response",
                           "usage": {"input_tokens": 300, "output_tokens": 40,
                                     "total_tokens": 340}}}]
        tid, inv, row, evidence = self.start()
        self.write_stream(evidence, scan_events)
        before = self.db.execute("""SELECT window, reserved_fraction FROM capacity_reservations
            WHERE attempt_id=? AND status='active'""", (row["id"],)).fetchall()
        estimates = {r["window"]: r["reserved_fraction"] for r in before}
        kwargs = dict(capacity_kwargs(), terminal_probe=probe_state("exited"))
        EX.resume(self.db, TS.get_task(self.db, tid), self.checkout, inv, self.pol,
                  self.launcher, allow_supervised_read_only=True, **kwargs)
        rows = self.usage_rows(row["id"])
        partial = [r for r in rows if r["kind"] == "partial"]
        self.assertEqual(len(partial), 1, "the close must persist partial raw evidence")
        self.assertEqual(json.loads(partial[0]["counters"])["input_tokens"], 300)
        self.assertEqual(partial[0]["conversion"], "unconverted",
                         "per-step partials are never normalized into the ledger")
        after = self.db.execute("""SELECT * FROM capacity_reservations
            WHERE attempt_id=?""", (row["id"],)).fetchall()
        for r in after:
            rev = json.loads(r["evidence"])
            self.assertIsNone(rev.get("terminal_usage_fraction"))
            self.assertAlmostEqual(r["reserved_fraction"], estimates[r["window"]],
                                   msg="partial-only evidence never replaces the estimate downward")

