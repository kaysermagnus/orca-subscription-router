"""Workstream 2: consolidation, promotion, retention, secret protection.

Spec scenarios under test: idempotent consolidation across retries, abandoned
task consolidation, cross-scope withdrawal with re-retention minting a new id,
rejection memory surviving id minting, fail-closed secret detection with
per-case exclusion, immutable expiry stamps against later policy changes, and
non-expiry of outcomes, decisions and evidence references.
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)

from subr import memory as MEM
from subr import taskstore as TS


class ConsolidationCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._old = os.environ.get("SUBR_HOME")
        os.environ["SUBR_HOME"] = self.tmp
        self._old_cfg = os.environ.get("SUBR_CONFIG_PATH")
        fixture = os.path.join(self.tmp, "test-config.json")
        with open(fixture, "w") as fh:
            json.dump({"subscriptions": {}}, fh)
        # hermeticity boundary: no test ever consults the operator's real
        # config — subprocess CLI tests inherit this env, in-process cli reads
        # it at call time. hindsight absent means no adapter, no live service
        os.environ["SUBR_CONFIG_PATH"] = fixture
        self.db = TS.connect()
        self.checkout = tempfile.mkdtemp()
        self.repo = TS.resolve_repo(self.db, self.checkout)
        self.now = time.time()

    def tearDown(self):
        self.db.close()
        if self._old is None:
            os.environ.pop("SUBR_HOME", None)
        else:
            os.environ["SUBR_HOME"] = self._old
        if self._old_cfg is None:
            os.environ.pop("SUBR_CONFIG_PATH", None)
        else:
            os.environ["SUBR_CONFIG_PATH"] = self._old_cfg

    def make_task(self, complete=True):
        tid = TS.create_task(self.db, self.repo, "test task")
        TS.record_attempt(self.db, tid, f"att-{tid}", "implement", "implementer",
                          "devin", "swe", evidence={"stream": "intermediate output"})
        if complete:
            task = TS.get_task(self.db, tid)
            TS.transition(self.db, tid, task["version"], "test", "task-complete",
                          {"summary": "x"}, state="complete")
        else:
            # the real abandonment path — synthetic kinds here are how the
            # 'task-abandoned' query defect hid from round-1 tests
            TS.abandon(self.db, tid, actor="test", reason="gave up")
        return tid


class TestCompletionTimeConsolidation(ConsolidationCase):
    def test_consolidates_terminal_task(self):
        tid = self.make_task()
        out = MEM.consolidate_task(self.db, tid, actor="test")
        self.assertTrue(out["changed"])
        # evidence artifact per attempt + transient artifact + outcome artifact
        types = [r[0] for r in self.db.execute(
            "SELECT artifact_type FROM artifacts WHERE task_id=?", (tid,)).fetchall()]
        self.assertIn("evidence", types)
        self.assertIn("transient", types)
        self.assertIn("outcome", types)

    def test_idempotent_retry_no_duplication(self):
        tid = self.make_task()
        # seed a verified lesson so the retry's promotion dedup is genuinely
        # exercised — comparing zero promotions to zero promotions is vacuous
        MEM.record_lesson(self.db, "task", tid, "fix",
                          "idempotency-probe content", repo_id=self.repo, task_id=tid,
                          evidence_ref="attempt:att-" + tid, actor="test")
        first = MEM.consolidate_task(self.db, tid, actor="test")
        count_after_first = self.db.execute(
            "SELECT COUNT(*) c FROM artifacts WHERE task_id=?", (tid,)).fetchone()["c"]
        lessons_after_first = self.db.execute(
            "SELECT COUNT(*) c FROM promotions").fetchone()["c"]
        self.assertGreater(lessons_after_first, 0,
                           "the seeded lesson must produce promotions — otherwise "
                           "the dedup comparison below measures nothing")
        second = MEM.consolidate_task(self.db, tid, actor="test")
        self.assertTrue(first["changed"])
        self.assertFalse(second["changed"], "retry is a clean no-op")
        self.assertEqual(first["consolidated_ts"], second["consolidated_ts"])
        count_after_second = self.db.execute(
            "SELECT COUNT(*) c FROM artifacts WHERE task_id=?", (tid,)).fetchone()["c"]
        lessons_after_second = self.db.execute(
            "SELECT COUNT(*) c FROM promotions").fetchone()["c"]
        self.assertEqual(count_after_first, count_after_second,
                         "the retry must not duplicate a single artifact row")
        self.assertEqual(lessons_after_first, lessons_after_second,
                         "the retry must not duplicate a single promotion row")
        # exactly one consolidation marker ever
        markers = self.db.execute(
            "SELECT COUNT(*) c FROM consolidations WHERE task_id=?", (tid,)).fetchone()["c"]
        self.assertEqual(markers, 1)

    def test_abandoned_task_consolidates(self):
        tid = self.make_task(complete=False)
        # prove the fixture really drives the production abandonment event kind —
        # the round-1 defect hid precisely because fixtures wrote a synthetic kind
        kinds = [r[0] for r in self.db.execute(
            "SELECT kind FROM events WHERE task_id=?", (tid,)).fetchall()]
        self.assertIn("abandoned", kinds)
        out = MEM.consolidate_task(self.db, tid, actor="test")
        self.assertTrue(out["changed"],
                        "abandoned tasks consolidate — partial history is still knowledge")
        outcome = self.db.execute(
            "SELECT 1 FROM artifacts WHERE task_id=? AND artifact_type='outcome'",
            (tid,)).fetchone()
        self.assertIsNotNone(outcome,
                             "an abandoned task's outcome artifact must archive — the "
                             "'task-abandoned' query defect passed this test vacuously")

    def test_plan_approval_archives_decision_artifact(self):
        tid = TS.create_task(self.db, self.repo, "approved work")
        TS.record_attempt(self.db, tid, f"att-{tid}", "implement", "implementer",
                          "devin", "swe", evidence={"stream": "x"})
        # drive the real approval path — decision artifacts come from real events
        task = TS.get_task(self.db, tid)
        TS.transition(self.db, tid, task["version"], "test", "implement-ready",
                      {}, state="waiting_user")
        TS.approve_plan(self.db, tid, actor="user")
        task = TS.get_task(self.db, tid)
        TS.transition(self.db, tid, task["version"], "test", "task-complete",
                      {"summary": "x"}, state="complete")
        MEM.consolidate_task(self.db, tid, actor="test")
        dec = self.db.execute(
            """SELECT ref, expires_at FROM artifacts
                WHERE task_id=? AND artifact_type='decision'""", (tid,)).fetchone()
        self.assertIsNotNone(dec, "recorded approval decisions archive as decision artifacts")
        self.assertIn("plan-approved", dec["ref"])
        self.assertIsNone(dec["expires_at"], "decisions never expire")
        # and the schema itself refuses expiry on non-transient artifacts
        import sqlite3 as _sq
        with self.assertRaisesRegex(_sq.IntegrityError, "CHECK constraint failed"):
            self.db.execute(
                """INSERT INTO artifacts
                    (id, task_id, repo_id, artifact_type, ref, scope, expires_at, archived_ts, created_ts)
                    VALUES ('art-bad', ?, ?, 'decision', 'x', 'repository', 1.0, 1.0, 1.0)""",
                (tid, self.repo))
        self.db.rollback()

    def test_live_task_refused(self):
        tid = TS.create_task(self.db, self.repo, "live")
        with self.assertRaisesRegex(MEM.MemoryError, "not terminal"):
            MEM.consolidate_task(self.db, tid, actor="test")

    def test_verified_lesson_promoted_with_provenance(self):
        tid = self.make_task()
        les = MEM.record_lesson(self.db, "task", tid, "fix",
                                "verified fix content", repo_id=self.repo, task_id=tid,
                                evidence_ref="attempt:att-" + tid, actor="test")
        MEM.consolidate_task(self.db, tid, actor="test")
        row = self.db.execute("SELECT * FROM lessons WHERE id=?", (les,)).fetchone()
        self.assertEqual(row["scope"], "repository")
        self.assertEqual(row["scope_key"], self.repo)
        self.assertEqual(row["status"], "active")
        pro = self.db.execute("SELECT * FROM promotions WHERE lesson_id=?", (les,)).fetchone()
        self.assertEqual(pro["status"], "approved")
        self.assertEqual(pro["from_scope"], "task")
        self.assertEqual(pro["to_scope"], "repository")
        self.assertIsNotNone(pro["decided_ts"], "provenance: the decision is timestamped")

    def test_unverified_lesson_not_promoted(self):
        tid = self.make_task()
        les = MEM.record_lesson(self.db, "task", tid, "speculation",
                                "unconfirmed guess", repo_id=self.repo, task_id=tid, actor="test")
        out = MEM.consolidate_task(self.db, tid, actor="test")
        self.assertIn(les, [s["lesson"] for s in out["skipped"]])
        row = self.db.execute("SELECT * FROM lessons WHERE id=?", (les,)).fetchone()
        self.assertEqual(row["scope"], "task", "speculation stays narrow — never promoted")


class TestImmutableExpiry(ConsolidationCase):
    def test_transient_stamp_uses_configured_retention(self):
        MEM.retention_for(self.db, "task", "transient", 10, actor="test")
        tid = self.make_task()
        before = time.time()
        MEM.consolidate_task(self.db, tid, actor="test")
        row = self.db.execute(
            "SELECT * FROM artifacts WHERE task_id=? AND artifact_type='transient'",
            (tid,)).fetchone()
        self.assertIsNotNone(row["expires_at"])
        self.assertAlmostEqual(row["expires_at"], before + 10 * 86400, delta=60)

    def test_policy_change_affects_only_new_archives(self):
        """Spec scenario: retention tightened later — existing records keep
        their stamped expiry, the new period applies only afterwards."""
        MEM.retention_for(self.db, "task", "transient", 30, actor="test")
        tid1 = self.make_task()
        MEM.consolidate_task(self.db, tid1, actor="test")
        stamp1 = self.db.execute(
            "SELECT expires_at FROM artifacts WHERE task_id=? AND artifact_type='transient'",
            (tid1,)).fetchone()["expires_at"]
        # tighten policy — existing stamps must not move
        MEM.retention_for(self.db, "task", "transient", 1, actor="test")
        stamp1_after = self.db.execute(
            "SELECT expires_at FROM artifacts WHERE task_id=? AND artifact_type='transient'",
            (tid1,)).fetchone()["expires_at"]
        self.assertEqual(stamp1, stamp1_after, "immutable: existing stamps never rewrite")
        tid2 = self.make_task()
        MEM.consolidate_task(self.db, tid2, actor="test")
        stamp2 = self.db.execute(
            "SELECT expires_at FROM artifacts WHERE task_id=? AND artifact_type='transient'",
            (tid2,)).fetchone()["expires_at"]
        self.assertLess(stamp2, stamp1,
                        "new archives stamp the tightened period — both directions verified")

    def test_outcomes_decisions_evidence_never_expire(self):
        tid = self.make_task()
        MEM.consolidate_task(self.db, tid, actor="test")
        rows = self.db.execute(
            "SELECT artifact_type, expires_at FROM artifacts WHERE task_id=?", (tid,)).fetchall()
        for rtype, expiry in rows:
            if rtype in ("outcome", "decision", "evidence"):
                self.assertIsNone(expiry, f"{rtype} artifacts never carry expiry")


class TestRetentionSweep(ConsolidationCase):
    def test_sweep_removes_only_expired_transient(self):
        tid = self.make_task()
        MEM.consolidate_task(self.db, tid, actor="test")
        # force expiry into the past
        self.db.execute("UPDATE artifacts SET expires_at=? WHERE artifact_type='transient'",
                        (time.time() - 1,))
        self.db.commit()
        before = self.db.execute(
            "SELECT COUNT(*) c FROM artifacts WHERE artifact_type IN ('outcome','evidence')").fetchone()["c"]
        out = MEM.sweep_expired(self.db, actor="test")
        self.assertGreaterEqual(out["expired"], 1)
        remaining_transient = self.db.execute(
            "SELECT COUNT(*) c FROM artifacts WHERE artifact_type='transient'").fetchone()["c"]
        self.assertEqual(remaining_transient, 0)
        after = self.db.execute(
            "SELECT COUNT(*) c FROM artifacts WHERE artifact_type IN ('outcome','evidence')").fetchone()["c"]
        self.assertEqual(before, after, "outcomes and evidence references survive cleanup")

    def test_unexpired_transient_survives(self):
        tid = self.make_task()
        MEM.consolidate_task(self.db, tid, actor="test")
        out = MEM.sweep_expired(self.db, actor="test")
        self.assertEqual(out["expired"], 0, "nothing is expired yet — default 30 days")

    def test_dry_run_reports_without_deleting(self):
        tid = self.make_task()
        MEM.consolidate_task(self.db, tid, actor="test")
        self.db.execute("UPDATE artifacts SET expires_at=? WHERE artifact_type='transient'",
                        (time.time() - 1,))
        self.db.commit()
        out = MEM.sweep_expired(self.db, actor="test", dry_run=True)
        self.assertGreaterEqual(out["expired"], 1)
        remaining = self.db.execute(
            "SELECT COUNT(*) c FROM artifacts WHERE artifact_type='transient'").fetchone()["c"]
        self.assertGreater(remaining, 0, "dry run deletes nothing")



class TestRetentionValidation(ConsolidationCase):
    """F8: retention policy inputs are validated — non-expiring types refuse
    finite retention, unknown types refuse outright, non-finite numbers refuse."""

    def test_finite_retention_on_outcome_refused(self):
        with self.assertRaisesRegex(MEM.MemoryError, "never expire"):
            MEM.retention_for(self.db, "repository", "outcome", 30, actor="test")

    def test_finite_retention_on_decision_and_evidence_refused(self):
        for t in ("decision", "evidence"):
            with self.assertRaisesRegex(MEM.MemoryError, "never expire"):
                MEM.retention_for(self.db, "repository", t, 30, actor="test")

    def test_unknown_artifact_type_refused(self):
        with self.assertRaisesRegex(MEM.MemoryError, "unknown artifact type"):
            MEM.retention_for(self.db, "repository", "screenshots", 30, actor="test")

    def test_non_finite_retention_refused(self):
        for bad in (float("nan"), float("inf"), float("-inf")):
            with self.assertRaisesRegex(MEM.MemoryError, "finite"):
                MEM.retention_for(self.db, "repository", "transient", bad, actor="test")

    def test_bool_is_not_a_retention(self):
        with self.assertRaisesRegex(MEM.MemoryError, "numeric"):
            MEM.retention_for(self.db, "repository", "transient", True, actor="test")

    def test_valid_policy_accepted_positive_control(self):
        """The positive control: validation must not strangle legitimate policy —
        finite transient retention and never-expire both land in the table."""
        MEM.retention_for(self.db, "repository", "transient", 30, actor="test")
        row = self.db.execute(
            "SELECT retention_days FROM retention_config WHERE scope='repository' AND artifact_type='transient'"
        ).fetchone()
        self.assertEqual(row["retention_days"], 30)
        MEM.retention_for(self.db, "repository", "transient", None, actor="test")
        row = self.db.execute(
            "SELECT retention_days FROM retention_config WHERE scope='repository' AND artifact_type='transient'"
        ).fetchone()
        self.assertIsNone(row["retention_days"])


class TestPromotionWorkflow(ConsolidationCase):
    def _verified_repo_lesson(self):
        """A lesson consolidated to repository scope — the starting point for
        upward promotion."""
        tid = self.make_task()
        les = MEM.record_lesson(self.db, "task", tid, "fix",
                                "reusable cross-project content", repo_id=self.repo,
                                task_id=tid, evidence_ref="attempt:att-" + tid, actor="test")
        MEM.consolidate_task(self.db, tid, actor="test")
        return les

    def test_workspace_promotion_requires_explicit_approval(self):
        """Spec scenario: consolidation identifies a reusable lesson — it stays
        in repository scope as a candidate until the user approves."""
        les = self._verified_repo_lesson()
        MEM.associate_workspace(self.db, self.repo, "ws", actor="test", rationale="test fixture association")
        row = self.db.execute("SELECT scope FROM lessons WHERE id=?", (les,)).fetchone()
        self.assertEqual(row["scope"], "repository",
                         "no automatic upward movement beyond repository")
        prop = MEM.propose_promotion(self.db, les, "workspace", actor="test")
        self.assertTrue(prop["changed"])
        out = MEM.decide_promotion(self.db, prop["promotion_id"], True,
                                   actor="user", rationale="verified reusable")
        self.assertEqual(out["status"], "approved")
        row = self.db.execute("SELECT scope, status FROM lessons WHERE id=?", (les,)).fetchone()
        self.assertEqual(row["scope"], "workspace")
        self.assertEqual(row["status"], "active", "approval is the verification decision")

    def test_promotion_decision_requires_rationale(self):
        les = self._verified_repo_lesson()
        MEM.associate_workspace(self.db, self.repo, "ws", actor="test", rationale="test fixture association")
        prop = MEM.propose_promotion(self.db, les, "workspace", actor="test")
        with self.assertRaisesRegex(MEM.MemoryError, "rationale"):
            MEM.decide_promotion(self.db, prop["promotion_id"], True, actor="user", rationale=None)

    def test_rejection_memory_survives_id_minting(self):
        """Rejection is recorded and consolidation does not propose the same
        lesson again — even when re-retention minted a new row id, because
        the memory keys on content."""
        les = self._verified_repo_lesson()
        MEM.associate_workspace(self.db, self.repo, "ws", actor="test", rationale="test fixture association")
        prop = MEM.propose_promotion(self.db, les, "workspace", actor="test")
        MEM.decide_promotion(self.db, prop["promotion_id"], False,
                             actor="user", rationale="project-specific")
        again = MEM.propose_promotion(self.db, les, "workspace", actor="test")
        self.assertFalse(again["changed"], "rejected content is not re-proposed")
        # withdraw, re-retain the same content as a NEW row, retry — the
        # rejection memory still blocks because it keys on content hash
        MEM.withdraw_lesson(self.db, les, actor="user", rationale="cleanup")
        tid2 = self.make_task()
        les2 = MEM.record_lesson(self.db, "task", tid2, "fix",
                                 "reusable cross-project content", repo_id=self.repo,
                                 task_id=tid2, evidence_ref="attempt:att-" + tid2, actor="test")
        self.assertNotEqual(les, les2, "re-retention mints a new id")
        MEM.consolidate_task(self.db, tid2, actor="test")
        third = MEM.propose_promotion(self.db, les2, "workspace", actor="test")
        self.assertFalse(third["changed"],
                         "rejection memory survives re-retention id minting")
        self.assertIn("rejection memory", third["detail"])

    def test_cross_scope_withdrawal_excludes_everywhere(self):
        """Spec scenario: a promoted lesson proves wrong — withdrawal excludes
        it in every scope it reached, and the propagation is recorded."""
        les = self._verified_repo_lesson()
        MEM.associate_workspace(self.db, self.repo, "ws", actor="test", rationale="test fixture association")
        prop = MEM.propose_promotion(self.db, les, "workspace", actor="test")
        MEM.decide_promotion(self.db, prop["promotion_id"], True,
                             actor="user", rationale="reusable")
        self.assertEqual(self.db.execute(
            "SELECT scope FROM lessons WHERE id=?", (les,)).fetchone()["scope"], "workspace")
        out = MEM.withdraw_lesson(self.db, les, actor="user", rationale="proved wrong")
        self.assertTrue(out["changed"])
        row = self.db.execute("SELECT * FROM lessons WHERE id=?", (les,)).fetchone()
        self.assertEqual(row["status"], "withdrawn")
        self.assertIsNotNone(row["withdrawn_ts"])
        # decision rows are immutable history: the approval stands as what the
        # decider knew then; the withdrawal is a NEW row carrying its own audit
        rows = self.db.execute(
            """SELECT status, actor, rationale FROM promotions
                WHERE lesson_id=? AND to_scope='workspace' ORDER BY created_ts""",
            (les,)).fetchall()
        statuses = [r["status"] for r in rows]
        self.assertIn("approved", statuses,
                      "the original approval is immutable history, never rewritten in place")
        self.assertIn("withdrawn", statuses,
                      "the propagation record appends a withdrawal row per reached scope")
        wdr = [r for r in rows if r["status"] == "withdrawn"][0]
        self.assertEqual(wdr["actor"], "user")
        self.assertEqual(wdr["rationale"], "proved wrong")
        # the withdrawal decision is persisted on the lesson row — actor and
        # rationale are validated inputs and must not be discarded
        self.assertEqual(row["withdrawn_actor"], "user")
        self.assertEqual(row["withdrawn_rationale"], "proved wrong")

    def test_candidate_lessons_cannot_be_proposed(self):
        """F4: promotion spreads verified knowledge — an evidenceless candidate
        must not bypass verification. the discriminating setup is repository
        scope: from task scope the scope-progression check fires first and the
        status mechanism would go untested."""
        les = MEM.record_lesson(self.db, "repository", self.repo, "fix",
                                "unevidenced claim", actor="test")  # no evidence — a candidate
        row = self.db.execute("SELECT status FROM lessons WHERE id=?", (les,)).fetchone()
        self.assertEqual(row["status"], "candidate",
                         "evidenceless lessons are born candidates — the fixture premise")
        MEM.associate_workspace(self.db, self.repo, "ws", actor="test", rationale="test fixture association")
        with self.assertRaisesRegex(MEM.MemoryError, "not active"):
            MEM.propose_promotion(self.db, les, "workspace", actor="test")
        # positive control: the same content WITH evidence is born active and proposes
        les2 = MEM.record_lesson(self.db, "repository", self.repo, "fix",
                                 "evidenced claim", evidence_ref="operator-review:1", actor="test")
        row = self.db.execute("SELECT status FROM lessons WHERE id=?", (les2,)).fetchone()
        self.assertEqual(row["status"], "active")
        out = MEM.propose_promotion(self.db, les2, "workspace", actor="test")
        self.assertTrue(out["changed"])

    def test_withdrawn_lesson_promotion_refused(self):
        les = self._verified_repo_lesson()
        MEM.associate_workspace(self.db, self.repo, "ws", actor="test", rationale="test fixture association")
        MEM.withdraw_lesson(self.db, les, actor="user", rationale="wrong")
        with self.assertRaisesRegex(MEM.MemoryError, "withdrawn"):
            MEM.propose_promotion(self.db, les, "workspace", actor="test")

    def test_decision_dies_with_the_lesson(self):
        """F4: approving the proposal of a since-withdrawn lesson must not
        resurrect it — the decision refuses, it does not replay stale state."""
        les = self._verified_repo_lesson()
        MEM.associate_workspace(self.db, self.repo, "ws", actor="test", rationale="test fixture association")
        prop = MEM.propose_promotion(self.db, les, "workspace", actor="test")
        MEM.withdraw_lesson(self.db, les, actor="user", rationale="proved wrong")
        with self.assertRaisesRegex(MEM.MemoryError, "withdrawn"):
            MEM.decide_promotion(self.db, prop["promotion_id"], True,
                                 actor="user", rationale="stale approval")
        row = self.db.execute("SELECT scope, status FROM lessons WHERE id=?", (les,)).fetchone()
        self.assertEqual(row["status"], "withdrawn", "no resurrection through stale decisions")
        self.assertEqual(row["scope"], "repository")

    def test_secret_bearing_content_blocked_at_approve(self):
        """F4: content is re-scanned at approval — a lesson recorded before a
        pattern class existed is not safe by seniority."""
        les = self._verified_repo_lesson()
        # simulate a pre-scanning-era row: secret-bearing content that predates
        # the pattern — written directly, as a legacy row would exist
        self.db.execute(
            "UPDATE lessons SET content=? WHERE id=?",
            ("use password=hunter2hunter2hunter2 in the config", les))
        self.db.commit()
        MEM.associate_workspace(self.db, self.repo, "ws", actor="test", rationale="test fixture association")
        prop = MEM.propose_promotion(self.db, les, "workspace", actor="test")
        with self.assertRaises(MEM.SecretDetectionError):
            MEM.decide_promotion(self.db, prop["promotion_id"], True,
                                 actor="user", rationale="looks fine")
        row = self.db.execute("SELECT scope FROM lessons WHERE id=?", (les,)).fetchone()
        self.assertEqual(row["scope"], "repository",
                         "blocked approval must not half-promote")

    def test_withdrawal_propagation_carries_per_hop_provenance(self):
        """round-2: the propagation record must carry each hop's own from_scope
        and target — the lesson's current scope is the wrong answer for every
        earlier hop, and unkeyed rows forget which workspace they close."""
        les = self._verified_repo_lesson()
        MEM.associate_workspace(self.db, self.repo, "ws", actor="test", rationale="test fixture association")
        p1 = MEM.propose_promotion(self.db, les, "workspace", actor="test")
        MEM.decide_promotion(self.db, p1["promotion_id"], True, actor="user", rationale="reusable")
        p2 = MEM.propose_promotion(self.db, les, "global", actor="test")
        MEM.decide_promotion(self.db, p2["promotion_id"], True, actor="user", rationale="universal")
        MEM.withdraw_lesson(self.db, les, actor="user", rationale="wrong")
        rows = self.db.execute(
            """SELECT from_scope, to_scope, target_key FROM promotions
                WHERE lesson_id=? AND status='withdrawn' ORDER BY rowid""",
            (les,)).fetchall()
        triples = {(r["from_scope"], r["to_scope"], r["target_key"]) for r in rows}
        ws_id = MEM.resolve_workspace(self.db, self.repo)["id"]
        self.assertIn(("task", "repository", self.repo), triples,
                      "the consolidation hop is closed with its own provenance")
        self.assertIn(("repository", "workspace", ws_id), triples,
                      "the workspace hop closes with the workspace it reached")
        self.assertIn(("workspace", "global", "global"), triples,
                      "the global hop closes with the global target")
        bad = [r for r in rows if r["from_scope"] == "global" and r["to_scope"] != "global"]
        self.assertEqual(bad, [], "no hop may borrow the lesson's current scope as its origin")

    def test_approve_refuses_candidate_status(self):
        """round-2: approve re-verifies active status — a candidate decision
        refuses even when the proposal somehow exists."""
        les = self._verified_repo_lesson()
        MEM.associate_workspace(self.db, self.repo, "ws", actor="test", rationale="test fixture association")
        prop = MEM.propose_promotion(self.db, les, "workspace", actor="test")
        # demote directly — no public path does this; the guard is defense in depth
        self.db.execute("UPDATE lessons SET status='candidate' WHERE id=?", (les,))
        self.db.commit()
        with self.assertRaisesRegex(MEM.MemoryError, "not active"):
            MEM.decide_promotion(self.db, prop["promotion_id"], True,
                                 actor="user", rationale="stale")
        # positive control: rejection of the same proposal is still legitimate —
        # the guard binds approvals, not decisions generally
        out = MEM.decide_promotion(self.db, prop["promotion_id"], False,
                                   actor="user", rationale="not for this workspace")
        self.assertTrue(out["changed"])

    def test_approve_refuses_evidenceless_lesson(self):
        les = self._verified_repo_lesson()
        MEM.associate_workspace(self.db, self.repo, "ws", actor="test", rationale="test fixture association")
        prop = MEM.propose_promotion(self.db, les, "workspace", actor="test")
        self.db.execute("UPDATE lessons SET evidence_ref=NULL WHERE id=?", (les,))
        self.db.commit()
        with self.assertRaisesRegex(MEM.MemoryError, "evidence"):
            MEM.decide_promotion(self.db, prop["promotion_id"], True,
                                 actor="user", rationale="stale")

    def test_rejection_persists_resolved_target_key(self):
        """OCR-closing: rejection memory keys on (to_scope, target_key, content) —
        a rejection recorded without its target forgets the user's decision.
        the decision row must carry the target even for rows proposed before
        the column existed."""
        les = self._verified_repo_lesson()
        MEM.associate_workspace(self.db, self.repo, "ws", actor="test", rationale="test fixture association")
        prop = MEM.propose_promotion(self.db, les, "workspace", actor="test")
        # simulate the legacy row state: target_key stripped post-proposal
        self.db.execute("UPDATE promotions SET target_key=NULL WHERE id=?", (prop["promotion_id"],))
        self.db.commit()
        MEM.decide_promotion(self.db, prop["promotion_id"], False,
                             actor="user", rationale="not for this workspace")
        row = self.db.execute("SELECT target_key FROM promotions WHERE id=?",
                              (prop["promotion_id"],)).fetchone()
        ws_id = MEM.resolve_workspace(self.db, self.repo)["id"]
        self.assertEqual(row["target_key"], ws_id,
                         "the rejected decision carries its target — memory never keys on NULL")

    def test_record_lesson_persists_actor_and_rationale(self):
        tid = self.make_task()
        les = MEM.record_lesson(self.db, "repository", self.repo, "fix",
                                "audited content", evidence_ref="x",
                                actor="operator-1", rationale="post-incident review")
        row = self.db.execute("SELECT actor, rationale FROM lessons WHERE id=?", (les,)).fetchone()
        self.assertEqual(row["actor"], "operator-1")
        self.assertEqual(row["rationale"], "post-incident review")

    def test_scope_drift_between_propose_and_decide_refused(self):
        """F4: if the lesson's scope moved since the proposal, the decision must
        not replay stale state — re-proposal against current state is the only
        honest path. currently unreachable through the public surface (nothing
        else moves scope post-proposal), so the test drives the drift directly."""
        les = self._verified_repo_lesson()
        MEM.associate_workspace(self.db, self.repo, "ws", actor="test", rationale="test fixture association")
        prop = MEM.propose_promotion(self.db, les, "workspace", actor="test")
        # drift: the lesson is no longer at the scope the proposal assumed
        self.db.execute("UPDATE lessons SET scope='workspace', scope_key='ws' WHERE id=?", (les,))
        self.db.commit()
        with self.assertRaisesRegex(MEM.MemoryError, "moved"):
            MEM.decide_promotion(self.db, prop["promotion_id"], True,
                                 actor="user", rationale="stale decision")
        pro = self.db.execute("SELECT status FROM promotions WHERE id=?",
                              (prop["promotion_id"],)).fetchone()
        self.assertEqual(pro["status"], "proposed", "a refused decision changes nothing")

    def test_rejection_isolated_across_workspaces(self):
        """F7: one workspace's rejection binds only that workspace. the test
        needs two genuinely unrelated workspaces — single-workspace rejection
        memory working says nothing about cross-workspace leakage."""
        # ws-alpha: the same content is rejected
        les_a = self._verified_repo_lesson()
        MEM.associate_workspace(self.db, self.repo, "ws-alpha", actor="test", rationale="test fixture association")
        prop = MEM.propose_promotion(self.db, les_a, "workspace", actor="test")
        MEM.decide_promotion(self.db, prop["promotion_id"], False,
                             actor="user", rationale="not for this workspace")
        again = MEM.propose_promotion(self.db, les_a, "workspace", actor="test")
        self.assertFalse(again["changed"], "the rejecting workspace remembers")
        self.assertIn("rejection memory", again["detail"])
        # ws-beta: an unrelated repo in an unrelated workspace records the SAME
        # content — alpha's decision must not bind beta's independent judgment
        checkout_b = tempfile.mkdtemp()
        repo_b = TS.resolve_repo(self.db, checkout_b)
        MEM.associate_workspace(self.db, repo_b, "ws-beta", actor="test", rationale="test fixture association")
        tid_b = TS.create_task(self.db, repo_b, "beta task")
        TS.record_attempt(self.db, tid_b, f"att-{tid_b}", "implement", "implementer",
                          "devin", "swe", evidence={"stream": "x"})
        task_b = TS.get_task(self.db, tid_b)
        TS.transition(self.db, tid_b, task_b["version"], "test", "task-complete",
                      {"summary": "x"}, state="complete")
        les_b = MEM.record_lesson(self.db, "task", tid_b, "fix",
                                  "reusable cross-project content", repo_id=repo_b,
                                  task_id=tid_b, evidence_ref="attempt:att-" + tid_b, actor="test")
        MEM.consolidate_task(self.db, tid_b, actor="test")
        out_b = MEM.propose_promotion(self.db, les_b, "workspace", actor="test")
        self.assertTrue(out_b["changed"],
                        "unrelated workspaces stay isolated — alpha's rejection "
                        "must never bind beta's judgment of the same content")

    def test_withdrawal_requires_rationale(self):
        les = self._verified_repo_lesson()
        with self.assertRaisesRegex(MEM.MemoryError, "rationale"):
            MEM.withdraw_lesson(self.db, les, actor="user", rationale="")

    def test_re_retention_mints_new_id_never_resurrects(self):
        les = self._verified_repo_lesson()
        MEM.withdraw_lesson(self.db, les, actor="user", rationale="wrong")
        tid2 = self.make_task()
        les2 = MEM.record_lesson(self.db, "task", tid2, "fix",
                                 "reusable cross-project content", repo_id=self.repo,
                                 task_id=tid2, evidence_ref="x", actor="test")
        self.assertNotEqual(les, les2)
        old = self.db.execute("SELECT status FROM lessons WHERE id=?", (les,)).fetchone()
        self.assertEqual(old["status"], "withdrawn",
                         "the withdrawn row stays withdrawn — history never rewrites")
        # proposing a withdrawn lesson is refused outright
        MEM.associate_workspace(self.db, self.repo, "ws", actor="test", rationale="test fixture association")
        with self.assertRaisesRegex(MEM.MemoryError, "withdrawn"):
            MEM.propose_promotion(self.db, les, "workspace", actor="test")

    def test_one_scope_upward_only(self):
        les = self._verified_repo_lesson()
        MEM.associate_workspace(self.db, self.repo, "ws", actor="test", rationale="test fixture association")
        with self.assertRaisesRegex(MEM.MemoryError, "one scope upward"):
            MEM.propose_promotion(self.db, les, "global", actor="test")


FAKE_AWS_KEY = "AKIA" + "IOSFODNN7EXAMPLE"  # canonical documentation example — never real


class TestSecretProtection(ConsolidationCase):
    def test_detection_refuses_retention_with_report(self):
        with self.assertRaises(MEM.SecretDetectionError) as ctx:
            MEM.record_lesson(self.db, "repository", self.repo, "fix",
                              "the key was " + FAKE_AWS_KEY + " all along",
                              repo_id=self.repo, actor="test")
        self.assertIn("aws-access-key", str(ctx.exception))
        count = self.db.execute("SELECT COUNT(*) c FROM lessons").fetchone()["c"]
        self.assertEqual(count, 0, "refusal is total — nothing persists, no partial retention")

    def test_report_never_carries_the_secret(self):
        try:
            MEM.record_lesson(self.db, "repository", self.repo, "fix",
                              "ghp_" + "z" * 36, repo_id=self.repo, actor="test")
            self.fail("should have refused")
        except MEM.SecretDetectionError as exc:
            self.assertNotIn("z" * 36, str(exc),
                             "the report must not become a second copy of the secret")

    def test_no_silent_redaction_path_exists(self):
        """There is no scan-and-strip variant in the module surface: detection
        can only refuse, never mutate content into a partially-retained form."""
        self.assertFalse(hasattr(MEM, "redact_secrets"))
        self.assertFalse(hasattr(MEM, "scan_and_redact"))

    def test_false_positive_exclusion_per_case(self):
        content = "the example key " + FAKE_AWS_KEY + " is documentation-only, not real"
        with self.assertRaises(MEM.SecretDetectionError):
            MEM.record_lesson(self.db, "repository", self.repo, "fix", content,
                              repo_id=self.repo, actor="test")
        MEM.record_secret_exclusion(self.db, content, "aws-access-key",
                                    actor="user", rationale="reviewed: documentation example")
        lid = MEM.record_lesson(self.db, "repository", self.repo, "fix", content,
                                repo_id=self.repo, actor="test")
        row = self.db.execute("SELECT * FROM lessons WHERE id=?", (lid,)).fetchone()
        self.assertIsNotNone(row, "excluded false positive retains after explicit review")

    def test_exclusion_is_exact_case_not_blanket(self):
        content_a = "doc example " + FAKE_AWS_KEY + " here"
        content_b = "different content " + FAKE_AWS_KEY + " entirely"
        MEM.record_secret_exclusion(self.db, content_a, "aws-access-key",
                                    actor="user", rationale="reviewed a")
        # same pattern class fires on different content — no suppression
        with self.assertRaises(MEM.SecretDetectionError):
            MEM.record_lesson(self.db, "repository", self.repo, "fix", content_b,
                              repo_id=self.repo, actor="test")

    def test_exclusion_requires_real_finding_and_rationale(self):
        benign = "completely ordinary lesson content"
        with self.assertRaisesRegex(MEM.MemoryError, "does not fire"):
            MEM.record_secret_exclusion(self.db, benign, "aws-access-key",
                                        actor="user", rationale="nothing there")
        with self.assertRaisesRegex(MEM.MemoryError, "rationale"):
            MEM.record_secret_exclusion(self.db, "has " + FAKE_AWS_KEY + " in it",
                                        "aws-access-key", actor="user", rationale="")

    def test_secret_bearing_lesson_skipped_in_consolidation(self):
        """Detection during consolidation refuses THAT lesson's promotion but
        never blocks the rest of the archival."""
        tid = self.make_task()
        # seed a lesson bypassing record_lesson's scan — models content written
        # before a pattern class existed, which is exactly why consolidation
        # re-scans as defense in depth
        evil_content = "key " + FAKE_AWS_KEY + " inside"
        self.db.execute(
            """INSERT INTO lessons
                (id, scope, scope_key, repo_id, task_id, kind, content, evidence_ref,
                 status, created_ts, content_hash)
                VALUES ('les-evil', 'task', ?, ?, ?, 'fix', ?,
                        'attempt:x', 'candidate', ?, 'hash')""",
            (tid, self.repo, tid, evil_content, time.time()))
        self.db.commit()
        out = MEM.consolidate_task(self.db, tid, actor="test")
        self.assertTrue(out["changed"], "consolidation completes despite the evil lesson")
        skipped = [s["lesson"] for s in out["skipped"]]
        self.assertIn("les-evil", skipped)
        row = self.db.execute("SELECT scope FROM lessons WHERE id='les-evil'").fetchone()
        self.assertEqual(row["scope"], "task", "detection refused the promotion")



class TestRecordCoherence(ConsolidationCase):
    """F5: scope identity binding must be coherent — a row whose key and
    linkage disagree is corruption recall cannot repair."""

    def test_repo_scope_derives_repo_id(self):
        tid = self.make_task()
        les = MEM.record_lesson(self.db, "repository", self.repo, "fix",
                                "repo-level content", evidence_ref="x", actor="test")
        row = self.db.execute("SELECT repo_id FROM lessons WHERE id=?", (les,)).fetchone()
        self.assertEqual(row["repo_id"], self.repo,
                         "repository lessons key ON the repository — linkage derived, "
                         "never left NULL for recall to misinterpret")

    def test_mismatched_repo_id_refused(self):
        other = TS.resolve_repo(self.db, tempfile.mkdtemp())
        with self.assertRaisesRegex(MEM.MemoryError, "contradicts"):
            MEM.record_lesson(self.db, "repository", self.repo, "fix",
                              "content", repo_id=other, evidence_ref="x", actor="test")

    def test_task_scope_derives_repo_and_task_binding(self):
        tid = self.make_task()
        les = MEM.record_lesson(self.db, "task", tid, "fix",
                                "task content", evidence_ref="x", actor="test")
        row = self.db.execute("SELECT repo_id, task_id FROM lessons WHERE id=?", (les,)).fetchone()
        self.assertEqual(row["task_id"], tid)
        self.assertEqual(row["repo_id"], self.repo,
                         "task lessons inherit their task's repository — provenance "
                         "promotion and workspace resolution depend on it")

    def test_mismatched_task_id_refused(self):
        tid = self.make_task()
        other_tid = TS.create_task(self.db, self.repo, "other")
        with self.assertRaisesRegex(MEM.MemoryError, "contradicts"):
            MEM.record_lesson(self.db, "task", tid, "fix",
                              "content", task_id=other_tid, evidence_ref="x", actor="test")

    def test_cross_repo_task_binding_refused(self):
        """A task-scope lesson whose repo_id belongs to a DIFFERENT repository
        than the task's own is corruption even when neither key mismatches."""
        other_repo = TS.resolve_repo(self.db, tempfile.mkdtemp())
        tid = self.make_task()
        with self.assertRaisesRegex(MEM.MemoryError, "contradicts"):
            MEM.record_lesson(self.db, "task", tid, "fix",
                              "content", repo_id=other_repo, evidence_ref="x", actor="test")


class TestScannerEvasionResistance(ConsolidationCase):
    """F6: the round-1 evasion vectors stay closed — env-var prefixes, bearer
    headers, JSON shapes, case-varied key armor."""

    def _fires(self, content):
        return bool(MEM.scan_for_secrets(content))

    def test_underscore_prefixed_env_vars(self):
        for content in ("FOO_TOKEN=Abcd1234Abcd1234xy",
                        "DB_PASSWORD=hunter2hunter2hunter",
                        "MY_API_KEY=Abcd1234Abcd1234zz"):
            self.assertTrue(self._fires(content),
                            f"env-var secret must fire: {content.split('=')[0]}")

    def test_authorization_bearer_header(self):
        self.assertTrue(self._fires("Authorization: Bearer eyJhbGciOiJIUzI1NiJ9abcdef"),
                        "HTTP bearer headers are space-separated — no assignment operator")

    def test_json_key_value_shape(self):
        self.assertTrue(self._fires('"api_key": "Abcd1234Abcd1234xy"'),
                        "JSON keys carry closing quotes before the colon")

    def test_go_style_assignment(self):
        self.assertTrue(self._fires("token:=Abcd1234Abcd1234xy"))

    def test_case_varied_key_armor(self):
        # constructed programmatically — the repo's own pre-commit scanner
        # blocks literal key armor even in test fixtures, by design
        armor = "-----BEGIN " + "DSA" + " PRIVATE KEY-----"
        self.assertTrue(self._fires("-----begin private key-----"))
        self.assertTrue(self._fires(armor))

    def test_prose_stays_quiet(self):
        for prose in ("the token field expects a long value here",
                      "remember to rotate your passwords regularly",
                      'token="short"'):
            self.assertFalse(self._fires(prose),
                             f"prose must not false-positive: {prose!r}")


class TestCliSurface(ConsolidationCase):
    def _cli(self, args, cwd=None):
        env = dict(os.environ)
        env["PYTHONPATH"] = REPO_ROOT + os.pathsep + env.get("PYTHONPATH", "")
        return subprocess.run(["python3", "-m", "subr.cli", "memory"] + args,
                              cwd=cwd or self.checkout, env=env,
                              capture_output=True, text=True)

    def test_record_consolidate_decide_withdraw_cycle(self):
        # record needs a task-scoped key — use repository scope for operator lessons
        r = self._cli(["record", "repository", self.repo, "convention",
                       "always invalidate the manifest before re-reading"])
        self.assertEqual(r.returncode, 0, r.stderr)
        lid = r.stdout.split()[1]
        # consolidate a task through the CLI
        tid = self.make_task()
        r = self._cli(["consolidate", tid])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("consolidated", r.stdout)
        # idempotent retry through the CLI
        r = self._cli(["consolidate", tid])
        self.assertIn("idempotent", r.stdout)
        # withdraw the operator lesson with rationale
        r = self._cli(["withdraw", lid, "--note", "superseded by practice"])
        self.assertEqual(r.returncode, 0, r.stderr)
        row = self.db.execute("SELECT status FROM lessons WHERE id=?", (lid,)).fetchone()
        self.assertEqual(row["status"], "withdrawn")

    def test_cli_refusal_paths(self):
        # secret-bearing content refuses through the CLI with the report
        r = self._cli(["record", "repository", self.repo, "fix",
                       "key " + FAKE_AWS_KEY + " embedded"])
        self.assertEqual(r.returncode, 2)
        self.assertIn("aws-access-key", r.stderr)
        # missing rationale on withdraw refuses
        r = self._cli(["record", "repository", self.repo, "fix", "benign content"])
        lid = r.stdout.split()[1]
        r = self._cli(["withdraw", lid])
        self.assertEqual(r.returncode, 2, "withdrawal without rationale must refuse")
        # sweep dry-run is read-only
        r = self._cli(["sweep", "--dry-run"])
        self.assertEqual(r.returncode, 0)

    def test_decide_requires_explicit_choice(self):
        """F3: a decision defaulting to reject silently poisons rejection memory
        when the user forgets the flag — the CLI must refuse flagless decides."""
        r = self._cli(["record", "repository", self.repo, "convention", "decidable content",
                       "--evidence", "operator-review:1"])
        lid = r.stdout.split()[1]
        MEM.associate_workspace(self.db, self.repo, "ws", actor="test", rationale="test fixture association")
        prop = MEM.propose_promotion(self.db, lid, "workspace", actor="test")
        pid = prop["promotion_id"]
        # no flag at all: refuse, and nothing is decided
        r = self._cli(["decide", pid, "--note", "x"])
        self.assertNotEqual(r.returncode, 0,
                            "flagless decide must refuse — never silently reject")
        row = self.db.execute("SELECT status FROM promotions WHERE id=?", (pid,)).fetchone()
        self.assertEqual(row["status"], "proposed", "a refused decide changes nothing")
        # conflicting flags: refuse
        r = self._cli(["decide", pid, "--approve", "--reject", "--note", "x"])
        self.assertNotEqual(r.returncode, 0, "mutually exclusive flags must conflict")
        # explicit approve works
        r = self._cli(["decide", pid, "--approve", "--note", "approved deliberately"])
        self.assertEqual(r.returncode, 0, r.stderr)
        row = self.db.execute("SELECT status FROM promotions WHERE id=?", (pid,)).fetchone()
        self.assertEqual(row["status"], "approved")
        # explicit --reject alone works — the flag pair is declaration-order
        # independent, and reject must never be the silent fallback
        les2 = self._cli(["record", "repository", self.repo, "convention", "second decidable",
                          "--evidence", "operator-review:2"])
        lid2 = les2.stdout.split()[1]
        prop2 = MEM.propose_promotion(self.db, lid2, "workspace", actor="test")
        r = self._cli(["decide", prop2["promotion_id"], "--reject", "--note", "rejected deliberately"])
        self.assertEqual(r.returncode, 0, r.stderr)
        row = self.db.execute("SELECT status FROM promotions WHERE id=?",
                              (prop2["promotion_id"],)).fetchone()
        self.assertEqual(row["status"], "rejected")

    def test_cli_retention_policy(self):
        r = self._cli(["retention", "task", "transient", "14"])
        self.assertEqual(r.returncode, 0, r.stderr)
        row = self.db.execute(
            "SELECT retention_days FROM retention_config WHERE scope='task' AND artifact_type='transient'"
        ).fetchone()
        self.assertEqual(row["retention_days"], 14.0)
        # non-numeric days fail clean — error message, no traceback
        r = self._cli(["retention", "task", "transient", "two-weeks"])
        self.assertEqual(r.returncode, 2)
        self.assertIn("must be numeric", r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        # finite retention on a non-expiring type refuses through the CLI too
        r = self._cli(["retention", "task", "outcome", "30"])
        self.assertEqual(r.returncode, 2)
        self.assertIn("never expire", r.stderr)


if __name__ == "__main__":
    unittest.main()
