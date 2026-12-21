"""Workstream 2: consolidation, promotion, retention, secret protection.

Spec scenarios under test: idempotent consolidation across retries, abandoned
task consolidation, cross-scope withdrawal with re-retention minting a new id,
rejection memory surviving id minting, fail-closed secret detection with
per-case exclusion, immutable expiry stamps against later policy changes, and
non-expiry of outcomes, decisions and evidence references.
"""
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

    def make_task(self, complete=True):
        tid = TS.create_task(self.db, self.repo, "test task")
        TS.record_attempt(self.db, tid, f"att-{tid}", "implement", "implementer",
                          "devin", "swe", evidence={"stream": "intermediate output"})
        task = TS.get_task(self.db, tid)
        kind = "task-complete" if complete else "task-abandoned"
        state = "complete" if complete else "abandoned"
        TS.transition(self.db, tid, task["version"], "test", kind, {"summary": "x"}, state=state)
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
        first = MEM.consolidate_task(self.db, tid, actor="test")
        count_after_first = self.db.execute(
            "SELECT COUNT(*) c FROM artifacts WHERE task_id=?", (tid,)).fetchone()["c"]
        lessons_after_first = self.db.execute(
            "SELECT COUNT(*) c FROM promotions").fetchone()["c"]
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
        out = MEM.consolidate_task(self.db, tid, actor="test")
        self.assertTrue(out["changed"],
                        "abandoned tasks consolidate — partial history is still knowledge")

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
        MEM.associate_workspace(self.db, self.repo, "ws", actor="test")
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
        MEM.associate_workspace(self.db, self.repo, "ws", actor="test")
        prop = MEM.propose_promotion(self.db, les, "workspace", actor="test")
        with self.assertRaisesRegex(MEM.MemoryError, "rationale"):
            MEM.decide_promotion(self.db, prop["promotion_id"], True, actor="user", rationale=None)

    def test_rejection_memory_survives_id_minting(self):
        """Rejection is recorded and consolidation does not propose the same
        lesson again — even when re-retention minted a new row id, because
        the memory keys on content."""
        les = self._verified_repo_lesson()
        MEM.associate_workspace(self.db, self.repo, "ws", actor="test")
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

    def test_cross_scope_withdrawal_excludes_everywhere(self):
        """Spec scenario: a promoted lesson proves wrong — withdrawal excludes
        it in every scope it reached, and the propagation is recorded."""
        les = self._verified_repo_lesson()
        MEM.associate_workspace(self.db, self.repo, "ws", actor="test")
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
        pro = self.db.execute(
            "SELECT status FROM promotions WHERE lesson_id=? AND to_scope='workspace'",
            (les,)).fetchone()
        self.assertEqual(pro["status"], "withdrawn",
                         "the propagation record closes every reached scope")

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
        MEM.associate_workspace(self.db, self.repo, "ws", actor="test")
        with self.assertRaisesRegex(MEM.MemoryError, "withdrawn"):
            MEM.propose_promotion(self.db, les, "workspace", actor="test")

    def test_one_scope_upward_only(self):
        les = self._verified_repo_lesson()
        MEM.associate_workspace(self.db, self.repo, "ws", actor="test")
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

    def test_cli_retention_policy(self):
        r = self._cli(["retention", "task", "transient", "14"])
        self.assertEqual(r.returncode, 0, r.stderr)
        row = self.db.execute(
            "SELECT retention_days FROM retention_config WHERE scope='task' AND artifact_type='transient'"
        ).fetchone()
        self.assertEqual(row["retention_days"], 14.0)


if __name__ == "__main__":
    unittest.main()
