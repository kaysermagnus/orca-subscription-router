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
            if task["state"] == "waiting_user":
                # high/critical tasks gate on operator plan approval — the
                # harness plays the operator
                TS.approve_plan(self.db, tid)
                task = TS.get_task(self.db, tid)
                supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
                task = TS.get_task(self.db, tid)
                if task["phase"] == "review" or task["state"] == "reviewing":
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
        # round 1: full review, blocking finding on a TESTS file, valid coverage.
        # production findings would hold the review at the matrix tier — only
        # non-production findings permit the lower-cost reduction
        task = self.correction_cycle(
            tid, {"tests/test_alpha.py": "def test_alpha(): assert True\n"},
            findings=[{"blocking": True, "summary": "test coverage insufficient",
                       "path": "tests/test_alpha.py"}])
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
        self.assertIn("test coverage insufficient", prompt)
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


class TestRound1RegressionFixes(ReviewConservationCase):
    def test_validation_attempt_durable_across_reconnect(self):
        """F1: validation rows must be committed, not lost in an implicit
        transaction. Invoking the persist directly and closing the connection
        IMMEDIATELY — no intervening operation may flush the poisoned
        transaction and mask the loss — the row must survive reconnect."""
        import subr.taskstore as TSmod
        import subr.execute as execmod
        write_file(self.checkout, "alpha.py", "alpha = 1\n")
        tid, _, _ = self.start()
        task = TS.get_task(self.db, tid)
        artifact = {"schema_version": 1, "task_id": tid, "phase": "validating",
                    "role": "checks", "status": "success",
                    "summary": "1/1 checks pass", "decisions": [],
                    "checks": [{"name": "x", "result": "pass"}],
                    "failures": [], "findings": []}
        self.assertFalse(self.db.in_transaction, "fixture precondition: no open transaction")
        execmod.persist_validation_attempt(self.db, task, artifact, self.tmp,
                                           checkout=self.checkout)
        self.assertFalse(self.db.in_transaction,
                         "persist_validation_attempt left an uncommitted implicit "
                         "transaction — every subsequent write_transaction degrades "
                         "to a non-committing savepoint")
        rows = self.db.execute(
            "SELECT id FROM attempts WHERE task_id=? AND role='checks'", (tid,)).fetchall()
        self.assertEqual(len(rows), 1)
        # durability proof: reopen the same database file in a fresh connection
        self.db.close()
        db2 = TSmod.connect()
        try:
            rows = db2.execute(
                "SELECT id FROM attempts WHERE task_id=? AND role='checks'", (tid,)).fetchall()
            self.assertEqual(len(rows), 1,
                             "validation row lost — implicit transaction never committed")
        finally:
            db2.close()
        self.db = TSmod.connect()

    def test_operator_config_disables_reduction(self):
        """F2: review_conservation policy under capacity must actually gate
        reduction — allow_lower_cost_independent=false forces full review."""
        self.pol["capacity"]["review_conservation"]["allow_lower_cost_independent"] = False
        write_file(self.checkout, "alpha.py", "alpha = 1\n")
        tid, _, _ = self.start()
        task = self.reach_reviewing(tid)
        task = self.correction_cycle(
            tid, {"tests/test_alpha.py": "def test_alpha(): assert True\n"},
            findings=[{"blocking": True, "summary": "test coverage insufficient",
                       "path": "tests/test_alpha.py"}])
        self.assertEqual(task["state"], "reviewing", task["next_action"])
        ev, model = self.review_attempt_evidence(tid)
        scope = ev["review_scope"]
        self.assertNotEqual(scope["scope"], "lower-cost-independent",
                            "operator-disabled reduction must not happen")
        self.assertIsNone(scope["target_override"])

    def test_production_finding_holds_matrix_tier(self):
        """F5: unresolved production findings keep the review at the matrix
        tier even when the correction only amends tests — resolution
        verification is production review work."""
        write_file(self.checkout, "alpha.py", "alpha = 1\n")
        tid, _, _ = self.start()
        task = self.reach_reviewing(tid)
        task = self.correction_cycle(
            tid, {"tests/test_alpha.py": "def test_alpha(): assert True\n"},
            findings=[{"blocking": True, "summary": "alpha error handling broken",
                       "path": "alpha.py"}])
        self.assertEqual(task["state"], "reviewing", task["next_action"])
        ev, model = self.review_attempt_evidence(tid)
        scope = ev["review_scope"]
        self.assertIsNone(scope["target_override"],
                          "production finding must hold the matrix tier")
        self.assertIn("alpha.py", scope["review_files"],
                      "the finding's file must re-enter scope for verification")
        self.assertNotIn("alpha.py", scope["chain_carried_files"],
                         "a file with unresolved findings is never do-not-re-review")

    def test_consecutive_cap_resets_after_valid_review(self):
        """F11: transient coverage glitches separated by valid progress never
        compound into a wedge — the count is consecutive, not lifetime."""
        write_file(self.checkout, "alpha.py", "alpha = 1\n")
        tid, _, _ = self.start()
        task = self.reach_reviewing(tid)

        def rubber_stamp(task):
            row = self.db.execute(
                "SELECT id, evidence FROM attempts WHERE task_id=? AND status='dispatched' "
                "ORDER BY started_ts DESC LIMIT 1", (tid,)).fetchone()
            evidence = json.loads(row["evidence"])
            data = {"schema_version": 1, "task_id": tid, "attempt_id": row["id"],
                    "phase": task["phase"], "role": "review", "status": "success",
                    "summary": "rubber stamp", "decisions": [], "checks": [],
                    "failures": [], "findings": [],
                    "coverage": {"files": [], "excluded": [], "limitations": ""}}
            with open(evidence["artifact"], "w") as f:
                json.dump(data, f)
            return supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)

        # round 1: one insufficient glitch, then a valid findings review that
        # routes to correcting — the glitch count must reset
        task = TS.get_task(self.db, tid)
        rubber_stamp(task)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "reviewing")
        # valid engaged review with findings -> correcting (resets the streak)
        self.close_review(task, findings=[{"blocking": True, "summary": "test coverage insufficient",
                                           "path": "tests/test_alpha.py"}])
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "correcting", task["next_action"])
        write_file(self.checkout, "tests/test_alpha.py", "def test_alpha(): assert True\n")
        self.artifact(task, "correct")
        supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "reviewing", task["next_action"])
        # one more glitch: must redispatch, not escalate — the streak restarted
        rubber_stamp(task)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "reviewing",
                         "transient glitch after valid progress must not wedge the task")

    def test_critical_tier_never_reduces(self):
        """Spec: below-frontier lower-cost review never satisfies high/critical
        tier requirements — even with exact coverage and a tests-only delta."""
        write_file(self.checkout, "alpha.py", "alpha = 1\n")
        tid, _, _ = self.start("production payment authorization migration")
        task = self.reach_reviewing(tid)
        self.assertEqual(task["state"], "reviewing")
        ev, model = self.review_attempt_evidence(tid)
        self.assertIsNone(ev["review_scope"]["target_override"])
        first_frontier_model = model
        task = self.correction_cycle(
            tid, {"tests/test_alpha.py": "def test_alpha(): assert True\n"},
            findings=[{"blocking": True, "summary": "test coverage insufficient",
                       "path": "tests/test_alpha.py"}])
        self.assertEqual(task["state"], "reviewing", task["next_action"])
        ev, model = self.review_attempt_evidence(tid)
        scope = ev["review_scope"]
        # the scope may shrink but the tier never does
        self.assertIsNone(scope["target_override"],
                          "critical review must never reduce below frontier")
        self.assertIsNotNone(model)
        self.assertFalse((model or "").startswith("swe"),
                         f"critical review launched non-frontier model {model}")


class TestRound1ResidualRegression(ReviewConservationCase):
    def test_amendment_after_validation_blocks_reduction(self):
        """F7: validation evidence binds the fingerprint it ran against. Once
        the checkout mutates posterior to validation, validation_evidence_ok
        must return False — stale cycles cannot satisfy the reduction gate."""
        import subr.execute as execmod
        write_file(self.checkout, "alpha.py", "alpha = 1\n")
        tid, _, _ = self.start()
        task = self.reach_reviewing(tid)
        # validation ran during the flow and binds the current fingerprint
        self.assertTrue(execmod.validation_evidence_ok(self.db, tid, checkout=self.checkout),
                        "fresh validation should satisfy the gate")
        # mutate the checkout posterior to validation — any byte change
        write_file(self.checkout, "alpha.py", "alpha = 2\n")
        self.assertFalse(execmod.validation_evidence_ok(self.db, tid, checkout=self.checkout),
                         "post-validation mutation must invalidate the execution-evidence gate")

    def test_mode_only_change_enters_delta(self):
        """F9: chmod +x on a production script is a production change — a
        mode-only mutation must produce a delta entry and prevent reduction."""
        write_file(self.checkout, "run.py", "print(1)\n")
        tid, _, _ = self.start()
        task = self.reach_reviewing(tid)
        # review round 1 carries findings so the chain seeds, then the
        # correction ONLY chmods the production file — no content change
        task = TS.get_task(self.db, tid)
        # a TEST-file finding keeps production_finding_paths empty, so the
        # scope outcome is driven by the delta alone — not masked by the
        # production-finding tier hold
        self.close_review(task, findings=[{"blocking": True, "summary": "test coverage insufficient",
                                           "path": "tests/test_run.py"}])
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "correcting",
                         "test premise: findings route to correcting, got " + task["state"])
        os.chmod(os.path.join(self.checkout, "run.py"), 0o755)
        self.artifact(task, "correct")
        supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "reviewing", task["next_action"])
        ev, _ = self.review_attempt_evidence(tid)
        scope = ev["review_scope"]
        self.assertIn("run.py", scope.get("delta_kinds") or {},
                      "the mode-only change must be detected as a delta entry")
        self.assertEqual(scope["scope"], "focused-delta",
                         "a small production delta reviews as focused-delta, not lower-cost")
        self.assertIn("run.py", scope["review_files"])
        self.assertIsNone(scope["target_override"],
                          "production deltas never reduce below the matrix tier")


class TestDegradationEvidence(ReviewConservationCase):
    def test_conservation_failure_visible_and_fails_full(self):
        """F6: a broken conservation path must degrade visibly — the attempt
        evidence carries review_conservation_error and the review dispatches
        full-scope rather than silently trusting nothing."""
        from unittest import mock
        import subr.execute as execmod
        import subr.reviewcons as reviewcons_mod
        write_file(self.checkout, "alpha.py", "alpha = 1\n")

        def broken_classify(*args, **kwargs):
            raise RuntimeError("simulated conservation breakage")

        with mock.patch.object(execmod.reviewcons, "classify_review_scope",
                               side_effect=broken_classify):
            tid, _, _ = self.start()
            task = self.reach_reviewing(tid)
        self.assertEqual(task["state"], "reviewing", task["next_action"])
        ev, _ = self.review_attempt_evidence(tid)
        self.assertIn("review_conservation_error", ev,
                      "conservation breakage must be visible in the attempt evidence")
        self.assertIn("simulated conservation breakage", ev["review_conservation_error"])
        self.assertNotIn("review_scope", ev,
                         "a broken classification must not produce partial scope evidence")

    def test_mid_dispatch_mutation_defers(self):
        """F8: the revision binding, scoped diff and dispatch fingerprint must
        describe one tree state. A mutation between the conservation decision
        and the dispatch fingerprint must defer the task for a consistent
        snapshot rather than bind a stale diff."""
        from unittest import mock
        import subr.execute as execmod
        from subr import contexts
        write_file(self.checkout, "alpha.py", "alpha = 1\n")
        tid, _, _ = self.start()
        task = self.reach_reviewing(tid)
        task = TS.get_task(self.db, tid)
        self.close_review(task, findings=[{"blocking": True, "summary": "fix alpha",
                                           "path": "alpha.py"}])
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "correcting")
        write_file(self.checkout, "alpha.py", "alpha = 2\n")
        self.artifact(task, "correct")
        real_diff = contexts.checkout_diff
        mutated = {"done": False}

        def mutating_diff(checkout, base_rev=None):
            # the conservation decision checkpoints the tree, then computes
            # the diff; mutating inside that window is exactly the production
            # race the single-snapshot binding exists to catch
            result = real_diff(checkout, base_rev=base_rev)
            if not mutated["done"]:
                mutated["done"] = True
                write_file(checkout, "alpha.py", "alpha = 3\n")
            return result

        with mock.patch.object(execmod.contexts, "checkout_diff", side_effect=mutating_diff):
            supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)
        task = TS.get_task(self.db, tid)
        self.assertTrue(mutated["done"], "test premise: the mutation hook fired")
        self.assertEqual(task["state"], "deferred",
                         "a mutated mid-dispatch tree must defer: " + task["next_action"])
        self.assertIn("consistent snapshot", task["next_action"])


class TestRound2RegressionFixes(ReviewConservationCase):
    def test_streak_ignores_prelaunch_terminal_rows(self):
        """R2-2: capacity-superseded rows never carried a reviewer — they must
        neither count nor reset the consecutive insufficient-coverage streak,
        or the cap wedges at 1 forever while burning frontier quota."""
        write_file(self.checkout, "alpha.py", "alpha = 1\n")
        tid, _, _ = self.start()
        task = self.reach_reviewing(tid)

        def rubber_stamp(task):
            row = self.db.execute(
                "SELECT id, evidence FROM attempts WHERE task_id=? AND status='dispatched' "
                "ORDER BY started_ts DESC LIMIT 1", (tid,)).fetchone()
            evidence = json.loads(row["evidence"])
            data = {"schema_version": 1, "task_id": tid, "attempt_id": row["id"],
                    "phase": task["phase"], "role": "review", "status": "success",
                    "summary": "rubber stamp", "decisions": [], "checks": [],
                    "failures": [], "findings": [],
                    "coverage": {"files": [], "excluded": [], "limitations": ""}}
            with open(evidence["artifact"], "w") as f:
                json.dump(data, f)
            return supervised_resume(self.db, task, self.checkout, self.inv, self.pol, self.launcher)

        # round 1: rubber stamp -> insufficient-coverage -> redispatch
        task = TS.get_task(self.db, tid)
        rubber_stamp(task)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "reviewing")
        # inject pre-launch non-evidence review rows between the two
        # insufficient closes — the wedge shapes from production: a superseded
        # row and a capacity-exhausted failover link (R3-4/R4-4)
        import time as _time
        for injected_id, injected_status in (("att-injected", "capacity-superseded"),
                                             ("att-injected2", "capacity-exhausted")):
            self.db.execute(
                "INSERT INTO attempts (id, task_id, phase, role, agent, model, started_ts, ended_ts, status) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (injected_id, tid, "review", "review", "antigravity", "claude-opus-5-5",
                 _time.time(), _time.time(), injected_status))
        self.db.commit()
        # round 2: rubber stamp again — the cap must engage despite the
        # injected superseded row sitting between the two insufficient closes
        rubber_stamp(task)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "waiting_user",
                         "pre-launch rows must not reset the streak: " + task["next_action"])
        self.assertIn("human review required", task["next_action"])

    def test_unbound_finding_holds_full_scope_end_to_end(self):
        """R2-3 end-to-end: a finding with path=None must keep round 2 at full
        scope — narrowing would carry production files exactly when the chain
        cannot prove them clean."""
        write_file(self.checkout, "alpha.py", "alpha = 1\n")
        tid, _, _ = self.start()
        task = self.reach_reviewing(tid)
        task = self.correction_cycle(
            tid, {"tests/test_alpha.py": "def test_alpha(): assert True\n"},
            findings=[{"blocking": True, "summary": "cross-module transaction boundary broken",
                       "path": None}])
        self.assertEqual(task["state"], "reviewing", task["next_action"])
        ev, model = self.review_attempt_evidence(tid)
        scope = ev["review_scope"]
        self.assertEqual(scope["scope"], "full",
                         "unbound findings must escalate to full: " + (scope.get("rationale") or ""))
        self.assertIn("alpha.py", scope["review_files"])
        self.assertEqual(scope["chain_carried_files"], [])


if __name__ == "__main__":
    unittest.main()
