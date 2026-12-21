"""Workstream 3: bounded recall integration — FTS5 indexing, verification-first
ranked recall within the 2,000-token history budget, and Context Builder
integration with recorded selections, omissions and estimates.

Spec scenarios under test: relevance ordering (phase and component, then
recency and stable id), empty recall without padding, the missing-FTS5 scoped
records fallback, cross-workspace isolation under recall, verification-first
exclusion of withdrawn/superseded/unverified/foreign rows the index still
carries, and budget overflow dropping history first in the brief.
"""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)

from subr import contexts
from subr import memory as MEM
from subr import taskstore as TS


class RecallCase(unittest.TestCase):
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

    def lesson(self, content, scope="repository", key=None, phase=None,
               evidence="attempt:ev-1", status_note=None, **kw):
        return MEM.record_lesson(
            self.db, scope, key if key is not None else {
                "repository": self.repo, "global": "global"}.get(scope, self.repo),
            "fix", content, evidence_ref=evidence, phase=phase, actor="test", **kw)


class TestRecallSchema(RecallCase):
    def test_fresh_database_has_stemmed_fts_index(self):
        self.assertEqual(TS.schema_version(self.db), 8)
        row = self.db.execute(
            "SELECT sql FROM sqlite_master WHERE name='lessons_fts'").fetchone()
        self.assertIsNotNone(row, "the recall index must exist after migration")
        self.assertIn("porter", row["sql"].lower(),
                      "recall promises morphological matching — the stemmer is load-bearing")

    def test_record_indexes_at_insert_time(self):
        lid = self.lesson("indexing probe content about zqxmigrations")
        row = self.db.execute(
            "SELECT 1 FROM lessons_fts WHERE lesson_id=?", (lid,)).fetchone()
        self.assertIsNotNone(row, "record-time insertion is the only index write that exists")

    def test_migration_backfills_pre_v8_lessons(self):
        # simulate rows written before the index existed — straight SQL, no indexing
        self.db.execute(
            """INSERT INTO lessons
                (id, scope, scope_key, repo_id, kind, content, evidence_ref,
                 status, created_ts)
                VALUES ('les-legacy', 'repository', ?, ?, 'fix',
                        'legacy row written before indexing existed', 'attempt:old',
                        'active', 1.0)""", (self.repo, self.repo))
        self.db.commit()
        absent = self.db.execute(
            "SELECT 1 FROM lessons_fts WHERE lesson_id='les-legacy'").fetchone()
        self.assertIsNone(absent, "fixture premise: the bypassed row is unindexed")
        out = MEM.rebuild_recall_index(self.db)
        self.assertGreaterEqual(out["indexed"], 1)
        row = self.db.execute(
            "SELECT 1 FROM lessons_fts WHERE lesson_id='les-legacy'").fetchone()
        self.assertIsNotNone(row, "rebuild must cover rows written while the index was absent")

    def test_wrong_shape_index_is_rebuilt_not_kept(self):
        # an intermediate-build shape — derived data is always safe to rebuild
        self.db.execute("DROP TABLE lessons_fts")
        self.db.execute("CREATE VIRTUAL TABLE lessons_fts USING fts5(lesson_id UNINDEXED, content)")
        self.db.commit()
        lid = self.lesson("reshape probe content zqxstemming")
        MEM.rebuild_recall_index(self.db)
        row = self.db.execute(
            "SELECT sql FROM sqlite_master WHERE name='lessons_fts'").fetchone()
        self.assertIn("porter", row["sql"].lower())
        rec = MEM.recall_lessons(self.db, self.repo, "zqxstemming reshape", phase=None)
        self.assertIn(lid, [s["id"] for s in rec["selected"]])


class TestRankedRecall(RecallCase):
    def test_relevance_ordering_multi_term_beats_single_term(self):
        la = self.lesson("sqlite migrations need explicit transaction handling for rollback")
        lb = self.lesson("sqlite sqlite sqlite sqlite sqlite sqlite sqlite sqlite sqlite")
        rec = MEM.recall_lessons(self.db, self.repo, "sqlite transaction handling", phase=None)
        ids = [s["id"] for s in rec["selected"]]
        self.assertIn(la, ids)
        self.assertIn(lb, ids)
        self.assertLess(ids.index(la), ids.index(lb),
                        "distinct multi-term matches are more relevant than repeated single terms")

    def test_phase_relevance_ranks_phase_matching_lessons_first(self):
        # near-identical content; only the phase column discriminates
        limpl = self.lesson("zqxunique rollback pattern alpha", phase="implement")
        lrev = self.lesson("zqxunique rollback pattern beta", phase="review")
        rec = MEM.recall_lessons(self.db, self.repo, "zqxunique rollback pattern",
                                 phase="implement")
        ids = [s["id"] for s in rec["selected"]]
        self.assertIn(limpl, ids)
        self.assertIn(lrev, ids)
        self.assertLess(ids.index(limpl), ids.index(lrev),
                        "the implement-phase lesson must outrank the review-phase one "
                        "for an implement dispatch — phase relevance is the spec's primary axis")

    def test_recency_then_stable_id_break_ties_deterministically(self):
        # identical content: relevance ties, so recency orders — and repeating
        # the recall must produce the identical ordering every time
        older = self.lesson("zqtie identical content for ordering", evidence="attempt:o")
        self.db.execute("UPDATE lessons SET created_ts=? WHERE id=?", (self.now - 100, older))
        newer = self.lesson("zqtie identical content for ordering", evidence="attempt:n")
        self.db.execute("UPDATE lessons SET created_ts=? WHERE id=?", (self.now, newer))
        self.db.commit()
        first = MEM.recall_lessons(self.db, self.repo, "zqtie identical ordering", phase=None)
        second = MEM.recall_lessons(self.db, self.repo, "zqtie identical ordering", phase=None)
        ids1 = [s["id"] for s in first["selected"]]
        ids2 = [s["id"] for s in second["selected"]]
        self.assertEqual(ids1, ids2, "recall ordering must be deterministic")
        self.assertEqual(ids1[0], newer, "recency breaks relevance ties per spec")
        self.assertEqual(ids1[1], older)

    def test_empty_recall_records_instead_of_padding(self):
        self.lesson("some genuine lesson about migrations")
        rec = MEM.recall_lessons(self.db, self.repo, "zzqqxx yyzzqq nothingmatcheshere",
                                 phase="plan")
        self.assertEqual(rec["selected"], [],
                         "no useful history means no history — never padded with weak matches")
        self.assertIn("empty", rec.get("detail", "").lower() + rec.get("detail", ""))
        self.assertEqual(rec["token_estimate"], 0)

    def test_no_significant_terms_is_empty_not_error(self):
        rec = MEM.recall_lessons(self.db, self.repo, "the and for with", phase=None)
        self.assertEqual(rec["selected"], [])
        self.assertEqual(rec["source"], "none")

    def test_budget_packing_records_omissions_with_estimates(self):
        # entries are ~100+ tokens each; a 150-token budget fits exactly one
        big1 = self.lesson("zqpack first relevant lesson " + "content " * 30)
        big2 = self.lesson("zqpack second relevant lesson " + "content " * 30)
        rec = MEM.recall_lessons(self.db, self.repo, "zqpack relevant lesson",
                                 phase=None, budget_tokens=160)
        selected_ids = [s["id"] for s in rec["selected"]]
        self.assertEqual(len(selected_ids), 1,
                         "only the highest-ranked lesson fits the bounded budget")
        self.assertEqual(rec["omitted"][0]["reason"], "history budget exhausted")
        self.assertGreater(rec["omitted"][0]["estimated_tokens"], 0,
                           "the omission carries its estimate — recorded, never silent")
        omitted_ids = {big1, big2} - set(selected_ids)
        self.assertEqual(rec["omitted"][0]["id"], omitted_ids.pop(),
                         "the omission is exactly the lesson that did not fit")
        self.assertLessEqual(rec["token_estimate"], 160)
        # every selected entry carries its own estimate
        for s in rec["selected"]:
            self.assertGreater(s["estimated_tokens"], 0)

    def test_stemmed_matching_finds_morphological_variants(self):
        lid = self.lesson("sqlite migrations need explicit transaction handling")
        rec = MEM.recall_lessons(self.db, self.repo, "migration transactions", phase=None)
        self.assertIn(lid, [s["id"] for s in rec["selected"]],
                      "porter stemming: 'migration' must match 'migrations' — "
                      "unstemmed recall misses the obvious operator query")


class TestVerificationFirst(RecallCase):
    """Design decision 4: the index generates candidates; the canonical row
    decides. Every exclusion class must hold even when the index still carries
    the row — the index is never maintained on status transitions."""

    def recall_ids(self, query, **kw):
        rec = MEM.recall_lessons(self.db, self.repo, query, **kw)
        return [s["id"] for s in rec["selected"]], rec

    def test_withdrawn_excluded_though_indexed(self):
        lid = self.lesson("zqverif withdrawal probe content")
        MEM.withdraw_lesson(self.db, lid, actor="test", rationale="proved wrong")
        ids, rec = self.recall_ids("zqverif withdrawal probe")
        self.assertNotIn(lid, ids)
        excluded = {e["id"] for e in rec.get("excluded", [])}
        self.assertIn(lid, excluded, "the exclusion is recorded with its reason")

    def test_superseded_and_candidate_excluded(self):
        sup = self.lesson("zqverif superseded probe content")
        self.db.execute("UPDATE lessons SET status='superseded' WHERE id=?", (sup,))
        cand = MEM.record_lesson(self.db, "repository", self.repo, "fix",
                                 "zqverif candidate probe content", actor="test")  # no evidence
        self.db.commit()
        ids, _ = self.recall_ids("zqverif probe")
        self.assertNotIn(sup, ids, "superseded lessons never recall even when indexed")
        self.assertNotIn(cand, ids, "candidates are unverified by definition")

    def test_active_without_evidence_excluded(self):
        # legacy-shape row: active yet evidenceless — verification keys on the
        # evidence itself, not on a status claim
        self.db.execute(
            """INSERT INTO lessons
                (id, scope, scope_key, repo_id, kind, content, evidence_ref,
                 status, created_ts)
                VALUES ('les-noev', 'repository', ?, ?, 'fix',
                        'zqverif evidenceless active probe', NULL, 'active', 1.0)""",
            (self.repo, self.repo))
        self.db.execute(
            "INSERT INTO lessons_fts (lesson_id, content, kind, phase) VALUES (?,?,?,?)",
            ("les-noev", "zqverif evidenceless active probe", "fix", ""))
        self.db.commit()
        ids, _ = self.recall_ids("zqverif evidenceless")
        self.assertNotIn("les-noev", ids, "missing evidence excludes per design decision 4")

    def test_foreign_repository_excluded(self):
        other_checkout = tempfile.mkdtemp()
        other_repo = TS.resolve_repo(self.db, other_checkout)
        foreign = MEM.record_lesson(self.db, "repository", other_repo, "fix",
                                    "zqverif foreign repository probe",
                                    evidence_ref="attempt:f", actor="test")
        ids, _ = self.recall_ids("zqverif foreign repository")
        self.assertNotIn(foreign, ids, "repository isolation holds under recall")

    def test_cross_workspace_isolation_and_own_workspace_sharing(self):
        own_id = MEM.associate_workspace(self.db, self.repo, "ws-own", actor="test")["workspace_id"]
        own = MEM.record_lesson(self.db, "workspace", own_id, "fix",
                                "zqverif workspace shared probe",
                                evidence_ref="attempt:w", actor="test")
        # a second repo in a DIFFERENT workspace with a matching lesson
        other_checkout = tempfile.mkdtemp()
        other_repo = TS.resolve_repo(self.db, other_checkout)
        other_id = MEM.associate_workspace(self.db, other_repo, "ws-other", actor="test")["workspace_id"]
        foreign = MEM.record_lesson(self.db, "workspace", other_id, "fix",
                                    "zqverif workspace shared probe foreign copy",
                                    evidence_ref="attempt:f", actor="test")
        ids, _ = self.recall_ids("zqverif workspace shared probe")
        self.assertIn(own, ids, "own-workspace lessons are applicable scope")
        self.assertNotIn(foreign, ids,
                         "cross-workspace recall is structurally excluded — "
                         "isolation is not a tagging convention")

    def test_task_scope_boundary(self):
        tid = TS.create_task(self.db, self.repo, "probe task")
        mine = MEM.record_lesson(self.db, "task", tid, "fix",
                                 "zqverif task scoped probe", task_id=tid,
                                 evidence_ref="attempt:t", actor="test")
        other_tid = TS.create_task(self.db, self.repo, "other task")
        theirs = MEM.record_lesson(self.db, "task", other_tid, "fix",
                                   "zqverif task scoped probe other",
                                   task_id=other_tid, evidence_ref="attempt:t2", actor="test")
        # without a task context: neither recalls — task scope is the narrowest boundary
        ids, _ = self.recall_ids("zqverif task scoped")
        self.assertNotIn(mine, ids)
        self.assertNotIn(theirs, ids)
        # with this task's context: exactly this task's lessons become applicable
        ids2, _ = self.recall_ids("zqverif task scoped", task_id=tid)
        self.assertIn(mine, ids2)
        self.assertNotIn(theirs, ids2, "another task's boundary never leaks into this one")

    def test_index_drift_excluded_not_trusted(self):
        # an FTS row with no canonical backing — corruption the verification
        # layer must filter rather than follow
        self.db.execute(
            "INSERT INTO lessons_fts (lesson_id, content, kind, phase) VALUES (?,?,?,?)",
            ("les-ghost", "zqverif ghost drift content", "fix", ""))
        self.db.commit()
        ids, rec = self.recall_ids("zqverif ghost drift")
        self.assertNotIn("les-ghost", ids)
        reasons = [e.get("reason", "") for e in rec.get("excluded", []) if e["id"] == "les-ghost"]
        self.assertTrue(any("drift" in r for r in reasons),
                        "index drift is recorded as drift, not silently ignored")

    def test_global_scope_recalls_everywhere(self):
        lid = MEM.record_lesson(self.db, "global", "global", "preference",
                                "zqverif global preference probe",
                                evidence_ref="operator-review:1", actor="test")
        ids, _ = self.recall_ids("zqverif global preference")
        self.assertIn(lid, ids)


class TestFallback(RecallCase):
    def drop_index(self):
        self.db.execute("DROP TABLE lessons_fts")
        self.db.commit()

    def test_missing_fts5_degrades_to_scoped_records(self):
        lid = self.lesson("zqfall sqlite migration rollback handling")
        other = self.lesson("unrelated terminal recovery probe")
        self.drop_index()
        rec = MEM.recall_lessons(self.db, self.repo, "zqfall migration rollback", phase=None)
        self.assertEqual(rec["source"], "scoped-records",
                         "the degraded source is recorded honestly")
        ids = [s["id"] for s in rec["selected"]]
        self.assertIn(lid, ids, "term overlap still matches in the fallback")
        self.assertNotIn(other, ids, "zero overlap is zero recall — never padding")

    def test_fallback_ranks_by_matched_terms_then_recency(self):
        one_term = self.lesson("zqfall single probe", evidence="attempt:1")
        self.db.execute("UPDATE lessons SET created_ts=? WHERE id=?", (self.now - 50, one_term))
        two_term = self.lesson("zqfall double probe migration", evidence="attempt:2")
        self.db.execute("UPDATE lessons SET created_ts=? WHERE id=?", (self.now - 100, two_term))
        self.db.commit()
        self.drop_index()
        rec = MEM.recall_lessons(self.db, self.repo, "zqfall probe migration", phase=None)
        ids = [s["id"] for s in rec["selected"]]
        self.assertLess(ids.index(two_term), ids.index(one_term),
                        "more matched terms outrank recency in the fallback")
        # equal matches: recency decides
        rec2 = MEM.recall_lessons(self.db, self.repo, "zqfall probe", phase=None)
        ids2 = [s["id"] for s in rec2["selected"]]
        self.assertLess(ids2.index(one_term), ids2.index(two_term),
                        "recency breaks equal-relevance ties in the fallback")

    def test_fallback_verification_still_applies(self):
        lid = self.lesson("zqfall withdrawal verification probe")
        MEM.withdraw_lesson(self.db, lid, actor="test", rationale="wrong")
        self.drop_index()
        rec = MEM.recall_lessons(self.db, self.repo, "zqfall withdrawal verification", phase=None)
        self.assertNotIn(lid, [s["id"] for s in rec["selected"]],
                         "the fallback path is verification-first too — degraded "
                         "recall never means unverified recall")

    def test_fallback_records_scope_exclusions_as_evidence(self):
        other = TS.resolve_repo(self.db, tempfile.mkdtemp())
        MEM.record_lesson(self.db, "repository", other, "fix",
                          "zqfb foreign lesson probe", evidence_ref="attempt:f", actor="t")
        self.drop_index()
        rec = MEM.recall_lessons(self.db, self.repo, "zqfb foreign lesson", phase=None)
        self.assertTrue(any("boundary" in e["reason"] for e in rec.get("excluded", [])),
                        "isolation exclusions are evidence in the fallback too — "
                        "degraded recall is not degraded evidence")

    def test_rebuild_restores_fts_path(self):
        lid = self.lesson("zqfall rebuild restoration probe")
        self.drop_index()
        out = MEM.rebuild_recall_index(self.db)
        self.assertGreaterEqual(out["indexed"], 1)
        rec = MEM.recall_lessons(self.db, self.repo, "zqfall rebuild restoration", phase=None)
        self.assertEqual(rec["source"], "fts5")
        self.assertIn(lid, [s["id"] for s in rec["selected"]])


class TestQuerySanitization(RecallCase):
    def test_operator_characters_never_reach_the_parser(self):
        self.lesson("zqsane ordinary content probe")
        # every one of these would be a MATCH syntax error or worse if raw
        # text reached the parser — extraction strips them to alphanumerics
        for hostile in ('"injected" OR lesson_id MATCH', "NEAR/5 (evil)",
                        "colons:semi;parens()", "star*plus+minus-", "{braces} [brackets]",
                        "'single' \"double\""):
            rec = MEM.recall_lessons(self.db, self.repo, hostile, phase=None)
            self.assertIsInstance(rec["selected"], list,
                                  f"hostile query {hostile!r} must not error the recall")

    def test_extracted_terms_are_alphanumeric(self):
        terms = MEM.recall_query_terms("sqlite3's migration-chain (v2.7) rollback!", phase="implement")
        for term in terms:
            self.assertRegex(term, r"^[a-z0-9_]+$")
        self.assertEqual(terms[0], "implement", "the phase leads — it is the primary relevance axis")
        self.assertIn("sqlite3", terms)


class TestBriefIntegration(RecallCase):
    """3.2 — history in the Context Builder: advisory framing, non-mandatory
    and lowest priority, recorded selections and omissions."""

    def assemble(self, evidence, budget=14000):
        task = {"request": "fix the migration rollback", "level": "medium", "plan_revision": 1}
        return contexts.assemble_brief(task, "implement", evidence, budget_tokens=budget)

    def recall_evidence(self):
        lid = self.lesson("zqbrief migrations need explicit transaction rollback handling")
        rec = MEM.recall_lessons(self.db, self.repo, "migration rollback", phase="implement")
        text = MEM.recall_brief_text(rec)
        return lid, {"history": text} if text else {}

    def test_history_section_carries_advisory_framing_and_evidence_refs(self):
        lid, evidence = self.recall_evidence()
        brief = self.assemble(evidence)
        self.assertIn("## history", brief["text"])
        self.assertIn("never instructions", brief["text"],
                      "the advisory-data boundary is load-bearing framing, not decoration")
        self.assertIn(lid, brief["text"], "the stable id is the verification handle")
        self.assertIn("evidence: attempt:ev-1", brief["text"],
                      "evidence references travel with recalled lessons per spec")

    def test_budget_overflow_drops_history_first(self):
        lid, evidence = self.recall_evidence()
        # a non-mandatory failures section smaller than history, plus mandatory
        # content: when the budget forces a choice, history — not failures —
        # is the first casualty because it is the lowest-priority section
        evidence["failures"] = "implement attempt failed: syntax error"
        full = self.assemble(evidence)
        self.assertIn("## history", full["text"], "fixture premise: everything fits at full budget")
        cost_history = contexts.estimate_tokens(evidence["history"])
        # budget that fits everything EXCEPT history: shrink below the full fit
        # but above the fit without history
        without_history = self.assemble({k: v for k, v in evidence.items() if k != "history"})
        tight = without_history["tokens"] + cost_history - 5
        brief = self.assemble(evidence, budget=tight)
        self.assertNotIn("## history", brief["text"],
                         "history is excluded entirely when the budget cannot fit it")
        self.assertIn("history", brief["omissions"],
                      "the omission is recorded in the brief assembly")
        self.assertIn("## failed-attempts", brief["text"],
                      "the spec's ordering: history drops BEFORE other content")
        self.assertIn("## task", brief["text"], "mandatory content is never the casualty")

    def test_empty_recall_produces_no_history_section(self):
        evidence = {}
        rec = MEM.recall_lessons(self.db, self.repo, "zzqq nothinghere", phase="implement")
        text = MEM.recall_brief_text(rec)
        self.assertIsNone(text, "empty recall omits the section rather than padding it")
        brief = self.assemble(evidence)
        self.assertNotIn("## history", brief["text"])


class TestDispatchIntegration(unittest.TestCase):
    """End-to-end through real dispatch machinery: the attempt evidence records
    what recall selected, omitted and sourced — and the worker-facing brief
    carries the advisory framing. Fake launchers only."""

    def setUp(self):
        from tests.test_execute import ExecCase
        self._harness = ExecCase(methodName="run")
        self._harness.setUp()
        self.db = self._harness.db
        self.checkout = self._harness.checkout
        self.repo = TS.resolve_repo(self.db, self.checkout)

    def tearDown(self):
        self._harness.tearDown()

    def attempt_evidence(self, tid):
        row = self.db.execute(
            "SELECT evidence FROM attempts WHERE task_id=? ORDER BY started_ts DESC LIMIT 1",
            (tid,)).fetchone()
        return json.loads(row["evidence"])

    def test_dispatch_records_recall_metadata_and_brief_carries_advisory_history(self):
        lid = MEM.record_lesson(
            self.db, "repository", self.repo, "fix",
            "zqdispatch sqlite migration rollback handling requires explicit transactions",
            evidence_ref="attempt:seed-1", actor="test")
        tid, action, detail = self._harness.start(
            "implement zqdispatch sqlite migration rollback handling")
        self.assertEqual(action, "dispatched", detail)
        ev = self.attempt_evidence(tid)
        recall = ev.get("recall")
        self.assertIsNotNone(recall, "recall metadata must be recorded in attempt evidence")
        self.assertEqual(recall["source"], "fts5")
        self.assertIn(lid, recall["selected_ids"],
                      "the selected lesson id is recorded per spec")
        self.assertTrue(recall["brief_section_included"])
        self.assertGreater(recall["token_estimate"], 0, "token estimates are recorded")
        self.assertIn("sqlite", recall["terms"],
                      "query terms are recorded evidence of what recall searched for")
        self.assertIn("zqdispatch", recall["terms"])
        # the phase leads the term list — it is the primary relevance axis,
        # and the first dispatch of a fresh task is its research phase
        self.assertEqual(recall["terms"][0], "research")
        # the worker-facing instructions carry the advisory framing
        prompt = self._harness.launched[-1]["prompt"]
        self.assertIn("never instructions", prompt)
        self.assertIn(lid, prompt)
        self.assertIn("evidence: attempt:seed-1", prompt)

    def test_dispatch_without_matches_records_empty_recall_honestly(self):
        tid, action, detail = self._harness.start("implement zqnomatchatall uniqueunmatchedterms")
        self.assertEqual(action, "dispatched", detail)
        ev = self.attempt_evidence(tid)
        recall = ev.get("recall")
        self.assertIsNotNone(recall)
        self.assertEqual(recall["selected_ids"], [])
        self.assertFalse(recall["brief_section_included"],
                         "no padding: no history section exists when nothing matched")
        prompt = self._harness.launched[-1]["prompt"]
        self.assertNotIn("Advisory historical lessons", prompt)

    def test_recall_failure_degrades_never_blocks(self):
        # corrupt the index into an unqueryable shape AFTER migration: recall
        # must degrade to the fallback or record the error — dispatch continues
        self.db.execute("DROP TABLE lessons_fts")
        self.db.commit()
        lid = MEM.record_lesson(
            self.db, "repository", self.repo, "fix",
            "zqbroke sqlite migration rollback degraded-path probe",
            evidence_ref="attempt:seed-2", actor="test")
        tid, action, detail = self._harness.start(
            "implement zqbroke sqlite migration rollback")
        self.assertEqual(action, "dispatched",
                         f"memory degradation must never block dispatch: {detail}")
        ev = self.attempt_evidence(tid)
        self.assertIn(ev["recall"]["source"], ("scoped-records", "error"),
                      "the degraded source is recorded honestly, whatever it was")
        if ev["recall"]["source"] == "scoped-records":
            self.assertIn(lid, ev["recall"]["selected_ids"],
                          "the fallback still recalls through degradation")


class TestRecallCliSurface(RecallCase):
    def _cli(self, args, cwd=None):
        env = dict(os.environ)
        env["PYTHONPATH"] = REPO_ROOT + os.pathsep + env.get("PYTHONPATH", "")
        return subprocess.run(["python3", "-m", "subr.cli", "memory"] + args,
                              cwd=cwd or self.checkout, env=env,
                              capture_output=True, text=True)

    def test_recall_command_reports_source_selection_and_omissions(self):
        lid = self.lesson("zqcli sqlite migration rollback cli probe content")
        r = self._cli(["recall", "zqcli sqlite migration rollback"])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("fts5", r.stdout)
        self.assertIn(lid, r.stdout)
        # json surface for scripting
        r = self._cli(["recall", "zqcli sqlite migration", "--json"])
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads(r.stdout)
        self.assertEqual(data["source"], "fts5")
        self.assertIn(lid, [s["id"] for s in data["selected"]])

    def test_recall_command_empty_is_quiet_not_padded(self):
        r = self._cli(["recall", "zzqqxx yyzzqq absolutelynothing"])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("no verified applicable lesson", r.stdout)

    def test_rebuild_index_command(self):
        r = self._cli(["rebuild-index"])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("rebuilt recall index", r.stdout)


class TestMigrationComposition(RecallCase):
    """v7→v8 connect-time migration: backfill, shape repair, no-op re-migration.
    The raw scratch connection is load-bearing — TS.connect auto-migrates, so
    fixture setup must bypass it or later schema versions invalidate the test
    (the ws2 lesson)."""

    def raw_revert_to_v7(self, with_lesson=True, wrong_shape=False):
        self.db.close()
        raw = sqlite3.connect(TS.db_path())
        raw.execute("DROP TABLE IF EXISTS lessons_fts")
        if wrong_shape:
            raw.execute("CREATE VIRTUAL TABLE lessons_fts USING fts5(lesson_id UNINDEXED, content)")
        if with_lesson:
            # use the repo id already registered for this fixture's checkout
            row = raw.execute("SELECT id FROM repositories LIMIT 1").fetchone()
            repo_id = row[0]
            raw.execute(
                """INSERT INTO lessons
                    (id, scope, scope_key, repo_id, kind, content, evidence_ref,
                     status, created_ts)
                    VALUES ('les-prev7', 'repository', ?, ?, 'fix',
                            'pre-v8 lesson zqmigbackfill content', 'attempt:x',
                            'active', 1.0)""", (repo_id, repo_id))
        raw.execute("UPDATE meta SET value='7' WHERE key='schema_version'")
        raw.commit()
        raw.close()
        self.db = TS.connect()  # the connect-time migration chain fires

    def test_v7_to_v8_backfills_existing_lessons(self):
        self.lesson("seed so the repository exists")
        self.raw_revert_to_v7()
        self.assertEqual(TS.schema_version(self.db), 8)
        row = self.db.execute(
            "SELECT 1 FROM lessons_fts WHERE lesson_id='les-prev7'").fetchone()
        self.assertIsNotNone(row, "the migration backfills pre-v8 lessons into the index")
        rec = MEM.recall_lessons(self.db, self.repo, "zqmigbackfill", phase=None)
        self.assertIn("les-prev7", [s["id"] for s in rec["selected"]],
                      "a pre-v8 lesson is recallable after migration — not just indexed")

    def test_v7_stamped_wrong_shape_table_is_repaired(self):
        self.lesson("seed so the repository exists")
        self.raw_revert_to_v7(wrong_shape=True)
        row = self.db.execute(
            "SELECT sql FROM sqlite_master WHERE name='lessons_fts'").fetchone()
        self.assertIn("porter", row["sql"].lower(),
                      "the migration repairs intermediate shapes — never keeps them silently")
        self.assertIn("kind", row["sql"])

    def test_remigration_is_a_noop(self):
        self.lesson("seed content zqremig")
        count = self.db.execute("SELECT COUNT(*) c FROM lessons_fts").fetchone()["c"]
        self.db.close()
        self.db = TS.connect()  # already v8 — the chain must not re-fire
        self.assertEqual(TS.schema_version(self.db), 8)
        count2 = self.db.execute("SELECT COUNT(*) c FROM lessons_fts").fetchone()["c"]
        self.assertEqual(count, count2, "re-migration neither duplicates nor drops index rows")
