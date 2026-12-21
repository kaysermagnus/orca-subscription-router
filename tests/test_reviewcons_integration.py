"""Integration regression tests for frontier review conservation (ws6, spec 6.1-6.3).

These drive the orchestration loop end-to-end with fake launchers: corrections
are simulated by writing to the checkout between phases, exactly what a real
correction worker would do. No live workers are ever launched.
"""

import json
import os
import unittest

import subr.taskstore as TS
from tests.test_execute import ExecCase, supervised_resume


def write_file(checkout, relpath, text):
    path = os.path.join(checkout, relpath)
    os.makedirs(os.path.dirname(path), exist_ok=True) if os.path.dirname(relpath) else None
    with open(path, "w") as f:
        f.write(text)


class ReviewConservationCase(ExecCase):
    def setUp(self):
        super().setUp()
        # validation evidence exists only when the coordinator actually runs
        # commands: the tests-only amendment reduction is gated on it
        self.pol["validation_commands"] = ["true"]

    def reach_reviewing(self, tid):
        task = TS.get_task(self.db, tid)
        for role in ("research", "plan", "implement"):
            task = TS.get_task(self.db, tid)
            if task["phase"] == "review":
                break
            self.artifact(task, role)
            supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
            task = TS.get_task(self.db, tid)
            if task["state"] == "reviewing":
                break
        return TS.get_task(self.db, tid)

    def review_attempt_evidence(self, tid):
        row = self.db.execute(
            "SELECT id, evidence, model FROM attempts WHERE task_id=? AND role='review' "
            "ORDER BY started_ts DESC LIMIT 1", (tid,)).fetchone()
        return (json.loads(row["evidence"]), row["model"]) if row else (None, None)

    def close_review(self, task, findings=None):
        # the artifact contract forbids success carrying blocking findings: a
        # review that did its job and found problems closes as failed, and
        # reconcile routes it to correcting exactly the same
        findings = findings or []
        status = "failed" if any(f.get("blocking") for f in findings) else "success"
        self.artifact(task, "review", status=status, findings=findings)
        return supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)

    def correction_cycle(self, tid, amendments, findings=None):
        """Close review round with blocking findings, amend the checkout as the
        correction would, close the correction, land back in review."""
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["phase"], "review")
        self.close_review(task, findings=findings or
                          [{"blocking": True, "summary": "must fix alpha", "path": "alpha.py"}])
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "correcting", task["next_action"])
        for relpath, text in amendments.items():
            write_file(self.checkout, relpath, text)
        task = TS.get_task(self.db, tid)
        self.artifact(task, "correct")
        supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        return TS.get_task(self.db, tid)


class TestFirstReviewBinding(ReviewConservationCase):
    def test_first_review_is_full_scope_with_binding(self):
        write_file(self.checkout, "alpha.py", "alpha = 1\n")
        tid, action, detail = self.start()
        task = self.reach_reviewing(tid)
        self.assertEqual(task["state"], "reviewing")
        ev, model = self.review_attempt_evidence(tid)
        self.assertIsNotNone(ev)
        # 6.1: exact machine-readable binding persisted at dispatch
        self.assertIn("review_revision", ev)
        self.assertIn("alpha.py", ev["review_revision"]["files"])
        scope = ev["review_scope"]
        self.assertEqual(scope["scope"], "full")
        self.assertIsNone(scope["target_override"])
        self.assertIn("no usable prior coverage", scope["rationale"])

    def test_successful_review_writes_coverage_record(self):
        write_file(self.checkout, "alpha.py", "alpha = 1\n")
        tid, _, _ = self.start()
        task = self.reach_reviewing(tid)
        self.close_review(task)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "complete", task["next_action"])
        records = TS.review_coverage_for_task(self.db, tid)
        self.assertEqual(len(records), 1)
        rec = records[0]
        self.assertEqual(rec["scope"], "full")
        self.assertEqual(rec["blocking_count"], 0)
        self.assertIn("alpha.py", rec["revision"]["files"])
        self.assertIsInstance(rec["files_reviewed"], list)


class TestTestsOnlyAmendment(ReviewConservationCase):
    def test_tests_only_amendment_reduces_to_lower_cost(self):
        """Spec 6.2: a final amendment changing only tests after exact coverage,
        with execution evidence validating them, may use targeted lower-cost
        independent evidence instead of another full review."""
        write_file(self.checkout, "alpha.py", "alpha = 1\n")
        tid, _, _ = self.start()
        task = self.reach_reviewing(tid)
        # round 1: full review, blocking finding, valid coverage of the scope
        task = self.correction_cycle(
            tid, {"tests/test_alpha.py": "def test_alpha(): assert True\n"})
        self.assertEqual(task["state"], "reviewing", task["next_action"])
        ev, model = self.review_attempt_evidence(tid)
        scope = ev["review_scope"]
        self.assertEqual(scope["scope"], "lower-cost-independent", scope["rationale"])
        self.assertEqual(scope["target_override"], "swe:medium", scope)
        self.assertIsNotNone(scope["base_coverage_id"])
        self.assertIn("tests/test_alpha.py", scope["review_files"])
        # the override actually shaped selection: cheaper than swe:max
        self.assertNotIn("max", model or "")
        # the findings obligation carries forward into the scoped brief: the
        # reviewer is instructed to verify the round-1 finding's resolution
        prompt = self.launched[-1]["prompt"]
        self.assertIn("must fix alpha", prompt)
        self.assertIn("MUST verify", prompt)

    def test_missing_validation_escalates_to_full(self):
        """Spec 6.1/6.2: without execution evidence validating the amendment,
        even a tests-only delta escalates to full review."""
        self.pol["validation_commands"] = []
        write_file(self.checkout, "alpha.py", "alpha = 1\n")
        tid, _, _ = self.start()
        task = self.reach_reviewing(tid)
        task = self.correction_cycle(
            tid, {"tests/test_alpha.py": "def test_alpha(): assert True\n"})
        self.assertEqual(task["state"], "reviewing", task["next_action"])
        ev, model = self.review_attempt_evidence(tid)
        scope = ev["review_scope"]
        self.assertEqual(scope["scope"], "full", scope["rationale"])
        self.assertIn("execution evidence", scope["rationale"])
        self.assertIsNone(scope["target_override"])


class TestSmallProductionDelta(ReviewConservationCase):
    def test_production_delta_is_focused_not_lower_cost(self):
        """Spec 6.2: production changes after exact prior coverage get a focused
        review of the delta at the required tier — never a cheaper one."""
        write_file(self.checkout, "alpha.py", "alpha = 1\n")
        write_file(self.checkout, "beta.py", "beta = 1\n")
        tid, _, _ = self.start()
        task = self.reach_reviewing(tid)
        task = self.correction_cycle(tid, {"alpha.py": "alpha = 2\n"})
        self.assertEqual(task["state"], "reviewing", task["next_action"])
        ev, model = self.review_attempt_evidence(tid)
        scope = ev["review_scope"]
        self.assertEqual(scope["scope"], "focused-delta", scope["rationale"])
        self.assertIsNone(scope["target_override"], "focused review keeps the matrix tier")
        self.assertEqual(scope["review_files"], ["alpha.py"])
        self.assertIn("beta.py", scope["chain_carried_files"])
        # the scoped brief carries the scope statement and only the delta sections
        prompt = self.launched[-1]["prompt"]
        self.assertIn("REVIEW SCOPE: focused-delta", prompt)
        self.assertIn("chain", prompt.lower())


class TestCoverageValidation(ReviewConservationCase):
    def test_zero_findings_empty_selection_rejected(self):
        """Spec 6.3: zero findings with an empty file selection over a non-empty
        scope is not clean coverage — the review does not count as approval."""
        write_file(self.checkout, "alpha.py", "alpha = 1\n")
        tid, _, _ = self.start()
        task = self.reach_reviewing(tid)
        # a dishonest review artifact: success, no findings, empty coverage
        row = self.db.execute(
            "SELECT id, evidence FROM attempts WHERE task_id=? AND status='dispatched' "
            "ORDER BY started_ts DESC LIMIT 1", (tid,)).fetchone()
        evidence = json.loads(row["evidence"])
        data = {"schema_version": 1, "task_id": tid, "attempt_id": row["id"],
                "phase": task["phase"], "role": "review", "status": "success",
                "summary": "looks fine", "decisions": [], "checks": [],
                "failures": [], "findings": [],
                "coverage": {"files": [], "excluded": [], "limitations": ""}}
        with open(evidence["artifact"], "w") as f:
            json.dump(data, f)
        supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        task = TS.get_task(self.db, tid)
        self.assertNotEqual(task["state"], "complete",
                            "rubber-stamp review must never complete the task")
        self.assertEqual(task["state"], "reviewing", task["next_action"])
        row = self.db.execute(
            "SELECT status, evidence FROM attempts WHERE task_id=? AND role='review' "
            "ORDER BY started_ts DESC", (tid,)).fetchall()
        self.assertEqual(row[1]["status"], "insufficient-coverage", [r["status"] for r in row])
        # no coverage record seeds the chain from rejected evidence
        records = TS.review_coverage_for_task(self.db, tid)
        self.assertEqual(records, [])

    def test_persistent_coverage_failure_escalates_to_human(self):
        write_file(self.checkout, "alpha.py", "alpha = 1\n")
        tid, _, _ = self.start()
        task = self.reach_reviewing(tid)
        for round_no in (1, 2):
            task = TS.get_task(self.db, tid)
            row = self.db.execute(
                "SELECT id, evidence FROM attempts WHERE task_id=? AND status='dispatched' "
                "ORDER BY started_ts DESC LIMIT 1", (tid,)).fetchone()
            self.assertIsNotNone(row, f"round {round_no}: review should have dispatched")
            evidence = json.loads(row["evidence"])
            data = {"schema_version": 1, "task_id": tid, "attempt_id": row["id"],
                    "phase": task["phase"], "role": "review", "status": "success",
                    "summary": "rubber stamp", "decisions": [], "checks": [],
                    "failures": [], "findings": [],
                    "coverage": {"files": [], "excluded": [], "limitations": ""}}
            with open(evidence["artifact"], "w") as f:
                json.dump(data, f)
            supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "waiting_user", task["next_action"])
        self.assertIn("coverage", task["next_action"])

    def test_excluded_in_scope_production_voids_coverage(self):
        """Spec 6.3: excluding in-scope production files voids coverage even
        when the reviewer claims engagement."""
        write_file(self.checkout, "alpha.py", "alpha = 1\n")
        tid, _, _ = self.start()
        task = self.reach_reviewing(tid)
        row = self.db.execute(
            "SELECT id, evidence FROM attempts WHERE task_id=? AND status='dispatched' "
            "ORDER BY started_ts DESC LIMIT 1", (tid,)).fetchone()
        evidence = json.loads(row["evidence"])
        data = {"schema_version": 1, "task_id": tid, "attempt_id": row["id"],
                "phase": task["phase"], "role": "review", "status": "success",
                "summary": "partial look", "decisions": [], "checks": [],
                "failures": [], "findings": [],
                "coverage": {"files": ["tests/"],
                             "excluded": [{"path": "alpha.py", "reason": "too complex"}],
                             "limitations": ""}}
        with open(evidence["artifact"], "w") as f:
            json.dump(data, f)
        supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        task = TS.get_task(self.db, tid)
        self.assertNotEqual(task["state"], "complete")
        rows = self.db.execute(
            "SELECT status FROM attempts WHERE task_id=? AND role='review'", (tid,)).fetchall()
        self.assertIn("insufficient-coverage", [r["status"] for r in rows])


if __name__ == "__main__":
    unittest.main()
