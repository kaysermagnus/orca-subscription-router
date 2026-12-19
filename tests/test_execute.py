"""State machine tests for supervised execution. Fake launchers only —
these tests never launch a real agent."""
import json
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from subr import execute as EX
from subr import inventory as invmod
from subr import policy as P
from subr import taskstore as TS
from tests.test_plan import full_inventory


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

    def tearDown(self):
        self.db.close()
        if self._old is None:
            os.environ.pop("SUBR_HOME", None)
        else:
            os.environ["SUBR_HOME"] = self._old

    def launcher(self, agent, model, prompt, cwd):
        self.launched.append({"agent": agent, "model": model, "prompt": prompt})
        return f"receipt-{len(self.launched)}"

    def artifact(self, task, role, status="success", checks=None, findings=None, summary="done"):
        """Write a result artifact for the task's pending attempt."""
        row = self.db.execute(
            "SELECT id, evidence FROM attempts WHERE task_id=? AND status='dispatched' "
            "ORDER BY started_ts DESC LIMIT 1", (task["id"],)).fetchone()
        evidence = json.loads(row["evidence"])
        data = {"schema_version": 1, "task_id": task["id"], "attempt_id": row["id"],
                "phase": task["phase"], "role": role, "status": status, "summary": summary,
                "decisions": [], "checks": checks or [], "failures": [], "findings": findings or []}
        with open(evidence["artifact"], "w") as f:
            json.dump(data, f)

    def start(self, task_text="implement a small feature", level_task=None):
        tid, action, detail = EX.run_task(self.db, task_text, self.checkout,
                                          self.inv, self.pol, self.launcher)
        return tid, action, detail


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
            EX.resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        task = TS.get_task(self.db, tid)
        # after implement artifact: validation has no commands -> advances past checks
        # medium level ends with review
        self.assertIn(task["state"], ("reviewing", "complete"))
        if task["state"] == "reviewing":
            self.artifact(task, "review")
            EX.resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "complete")
        # every worker was a verified free SWE model for medium
        models = [l["model"] for l in self.launched]
        self.assertTrue(all(m.startswith("swe") for m in models))

    def test_artifact_contract_in_instructions(self):
        tid, _, _ = self.start()
        prompt = self.launched[0]["prompt"]
        self.assertIn("result artifact", prompt)
        self.assertIn("schema_version", prompt)


class TestEvidenceFlow(ExecCase):
    def test_plan_and_decisions_reach_implementer(self):
        tid, _, _ = self.start()
        for role, summary in (("research", "repo uses recursive descent"),
                              ("plan", "PLAN_MARK: write tokenizer first")):
            task = TS.get_task(self.db, tid)
            self.artifact(task, role, summary=summary)
            EX.resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        impl_prompt = self.launched[-1]["prompt"]
        self.assertIn("PLAN_MARK", impl_prompt)

    def test_failed_attempts_reach_correction(self):
        tid, _, _ = self.start()
        task = TS.get_task(self.db, tid)
        for role in ("research", "plan"):
            self.artifact(task, role)
            EX.resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
            task = TS.get_task(self.db, tid)
        self.artifact(task, "implement", status="failed",
                      checks=[{"name": "tests", "result": "fail", "test": "test_x"}],
                      summary="regex approach broke on nested input")
        EX.resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "correcting")
        correct_prompt = self.launched[-1]["prompt"]
        self.assertIn("regex approach", correct_prompt)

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
                EX.resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
                task = TS.get_task(self.db, tid)
        return task

    def test_failed_check_enters_correcting_then_recovers(self):
        tid, _, _ = self.start()
        task = self.drive_to_implement(tid)
        self.assertEqual(task["phase"], "implement")
        self.artifact(task, "implement", status="failed",
                      checks=[{"name": "tests", "result": "fail", "test": "test_parser"}])
        EX.resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "correcting")
        self.assertEqual(task["corrections_total"], 1)
        # correction succeeds -> validation -> review/complete
        self.artifact(task, "correct", checks=[{"name": "tests", "result": "pass"}])
        EX.resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        task = TS.get_task(self.db, tid)
        self.assertIn(task["state"], ("reviewing", "complete", "validating"))

    def test_same_signature_twice_triggers_diagnosis(self):
        tid, _, _ = self.start()
        task = self.drive_to_implement(tid)
        for round_ in range(2):
            self.artifact(task, task["phase"] if task["phase"] in ("implement", "correct") else "implement",
                          status="failed",
                          checks=[{"name": "tests", "result": "fail", "test": "test_parser"}])
            EX.resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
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
            EX.resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
            task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "diagnosing")
        # diagnosis completes -> correcting
        self.artifact(task, "diagnose", summary="root cause: off-by-one")
        EX.resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "correcting")
        # post-diagnosis correction fails with same signature -> stop for human input
        self.artifact(task, "correct", status="failed",
                      checks=[{"name": "tests", "result": "fail", "test": "test_parser"}])
        EX.resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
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
            EX.resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
            task = TS.get_task(self.db, tid)
        self.assertEqual(task["corrections_total"], 5)
        # sixth failure: cap reached -> waiting for human
        self.artifact(task, "correct", status="failed",
                      checks=[{"name": "tests", "result": "fail", "test": "test_5"}])
        EX.resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "waiting_user")

    def test_counters_survive_resume(self):
        tid, _, _ = self.start()
        task = self.drive_to_implement(tid)
        self.artifact(task, "implement", status="failed",
                      checks=[{"name": "tests", "result": "fail", "test": "test_x"}])
        EX.resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        first = TS.get_task(self.db, tid)["corrections_total"]
        # resume again without new artifacts must not change counters
        action, detail = EX.resume(self.db, TS.get_task(self.db, tid), self.checkout,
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
        action, detail = EX.resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        self.assertEqual(action, "invalid-artifact")
        self.assertIn("task mismatch", detail)

    def test_missing_artifact_waits(self):
        tid, _, _ = self.start()
        task = TS.get_task(self.db, tid)
        action, detail = EX.resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        self.assertEqual(action, "waiting")

    def test_readonly_violation_blocks(self):
        tid, _, _ = self.start()  # medium starts with research (read-only)
        task = TS.get_task(self.db, tid)
        # the research worker illegally modifies the checkout
        with open(os.path.join(self.checkout, "a.py"), "a") as f:
            f.write("illegal = True\n")
        self.artifact(task, "research")
        action, detail = EX.resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        self.assertEqual(action, "integrity-violation")
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "blocked")

    def test_mutable_phase_may_write(self):
        tid, _, _ = self.start()
        task = TS.get_task(self.db, tid)
        for role in ("research", "plan"):
            self.artifact(task, role)
            EX.resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
            task = TS.get_task(self.db, tid)
        # implementer writes — that is its job
        with open(os.path.join(self.checkout, "a.py"), "a") as f:
            f.write("feature = True\n")
        self.artifact(task, "implement", checks=[{"name": "tests", "result": "pass"}])
        action, detail = EX.resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        self.assertNotEqual(action, "integrity-violation")


class TestCriticalGate(ExecCase):
    def test_critical_waits_for_approval_before_edits(self):
        tid, _, _ = self.start("production payment authorization migration")
        self.assertIsNotNone(tid)
        # drive research and planning
        task = TS.get_task(self.db, tid)
        for role in ("research", "plan"):
            self.assertEqual(task["phase"], role)
            self.artifact(task, role)
            EX.resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
            task = TS.get_task(self.db, tid)
        # reaching implement should gate
        self.assertEqual(task["state"], "waiting_user")
        self.assertIn("approve", task["next_action"])
        # resume while unapproved stays held
        action, _ = EX.resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        self.assertEqual(action, "held")
        # approve, then resume dispatches implementation
        TS.approve_plan(self.db, tid)
        action, detail = EX.resume(self.db, TS.get_task(self.db, tid), self.checkout,
                                   self.inv, self.pol, self.launcher)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "implementing")

    def test_changed_plan_reinvalidates_approval(self):
        tid, _, _ = self.start("production payment authorization migration")
        task = TS.get_task(self.db, tid)
        for role in ("research", "plan"):
            self.artifact(task, role)
            EX.resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
            task = TS.get_task(self.db, tid)
        TS.approve_plan(self.db, tid)
        # plan changes afterwards
        task = TS.get_task(self.db, tid)
        TS.transition(self.db, tid, task["version"], "coordinator", "plan-revised",
                      plan_revision=task["plan_revision"] + 1)
        task = TS.get_task(self.db, tid)
        self.assertTrue(EX.edits_gated(task, self.pol))


class TestDeferredAndBlocked(ExecCase):
    def test_empty_inventory_defers_not_launches(self):
        tid, action, detail = EX.run_task(self.db, "implement feature", self.checkout,
                                          [], self.pol, self.launcher)
        self.assertIsNone(tid)
        self.assertEqual(action, "blocked")

    def test_launch_failure_blocks_safely(self):
        def bad_launcher(agent, model, prompt, cwd):
            raise RuntimeError("orca exploded")
        tid, action, detail = EX.run_task(self.db, "implement feature", self.checkout,
                                          self.inv, self.pol, bad_launcher)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "blocked")
        self.assertIsNone(task["owner"])


if __name__ == "__main__":
    unittest.main()
