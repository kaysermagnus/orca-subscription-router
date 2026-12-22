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

    def lesson(self, content, scope="repository", key=None, phase=None,
               evidence="attempt:ev-1", status_note=None, **kw):
        return MEM.record_lesson(
            self.db, scope, key if key is not None else {
                "repository": self.repo, "global": "global"}.get(scope, self.repo),
            "fix", content, evidence_ref=evidence, phase=phase, actor="test", **kw)


class TestRecallSchema(RecallCase):
    def test_fresh_database_has_stemmed_fts_index(self):
        self.assertEqual(TS.schema_version(self.db), TS.SCHEMA_VERSION)
        self.assertGreaterEqual(TS.schema_version(self.db), 8)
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

    def test_withdrawn_never_recalls_and_never_starves(self):
        lid = self.lesson("zqverif withdrawal probe content")
        MEM.withdraw_lesson(self.db, lid, actor="test", rationale="proved wrong")
        ids, rec = self.recall_ids("zqverif withdrawal probe")
        self.assertNotIn(lid, ids, "withdrawn lessons never recall even while indexed")
        # the canonical-join pre-filter absorbs withdrawn rows before the
        # candidate window — that is the starvation fix working, so the row
        # never reaches python verification at all. the meaningful evidence is
        # that nothing was delivered and the result is honest about it
        self.assertEqual(rec["selected"], [])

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
        own_id = MEM.associate_workspace(self.db, self.repo, "ws-own", actor="test", rationale="test fixture association")["workspace_id"]
        own = MEM.record_lesson(self.db, "workspace", own_id, "fix",
                                "zqverif workspace shared probe",
                                evidence_ref="attempt:w", actor="test")
        # a second repo in a DIFFERENT workspace with a matching lesson
        other_checkout = tempfile.mkdtemp()
        other_repo = TS.resolve_repo(self.db, other_checkout)
        other_id = MEM.associate_workspace(self.db, other_repo, "ws-other", actor="test", rationale="test fixture association")["workspace_id"]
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

    def test_index_drift_never_reaches_the_brief(self):
        # a ghost FTS row with no canonical backing: the canonical JOIN absorbs
        # it before the candidate window — it cannot consume a slot (starvation
        # protection) and cannot reach selection however the index is damaged
        self.db.execute(
            "INSERT INTO lessons_fts (lesson_id, content, kind, phase) VALUES (?,?,?,?)",
            ("les-ghost", "zqverif ghost drift content", "fix", ""))
        self.db.commit()
        ids, rec = self.recall_ids("zqverif ghost drift")
        self.assertNotIn("les-ghost", ids)
        # duplicate-index drift on a REAL lesson: the lesson recalls at most once
        real = self.lesson("zqverif duplicate drift content")
        self.db.execute(
            "INSERT INTO lessons_fts (lesson_id, content, kind, phase) VALUES (?,?,?,?)",
            (real, "zqverif duplicate drift content", "fix", ""))
        self.db.commit()
        ids2, _ = self.recall_ids("zqverif duplicate drift")
        self.assertEqual(ids2.count(real), 1, "duplicate index rows never duplicate recall")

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

    def test_extracted_terms_are_word_characters_content_only(self):
        terms = MEM.recall_query_terms("sqlite3's migration-chain (v2.7) rollback!")
        for term in terms:
            self.assertRegex(term, r"^[\w]+$", "unicode word characters, no operator debris")
        self.assertIn("sqlite3", terms)
        self.assertIn("migration", terms, "porter stems at query time; extraction keeps the surface form")
        # the phase is a ranking input, never a query term — extraction takes no
        # phase parameter at all, so phase flooding is structurally impossible
        import inspect
        self.assertNotIn("phase", inspect.signature(MEM.recall_query_terms).parameters,
                         "F1: the query carries content terms only — the phase OR-join "
                         "flooding defect must be impossible by construction")

    def test_unicode_terms_survive_extraction(self):
        # user language is not ASCII: the naive regex mangled accented terms into
        # garbage that matched nothing while polluting the query
        terms = MEM.recall_query_terms("corregir la migración y validación")
        self.assertIn("migración", terms)
        self.assertIn("validación", terms)
        self.assertNotIn("migraci", terms, "no mutilated fragments of accented words")


class TestMigrationV10(RecallCase):
    """Schema v10 composition: v9 databases gain nullable claim columns through
    the chain, existing rows carry NULL claims, and the guard tolerates
    intermediate-build partial state."""

    def test_v9_to_v10_composition(self):
        self.db.close()
        raw = sqlite3.connect(TS.db_path())
        raw.execute("ALTER TABLE lessons DROP COLUMN claim_key")
        raw.execute("ALTER TABLE lessons DROP COLUMN claim_value")
        raw.execute("UPDATE meta SET value='9' WHERE key='schema_version'")
        raw.execute(
            "INSERT INTO lessons (id, scope, scope_key, kind, content, status, created_ts, version)"
            " VALUES ('pre-v10', 'global', 'global', 'k', 'c', 'active', 1, 1)")
        raw.commit()
        raw.close()
        self.db = TS.connect()
        self.assertEqual(TS.schema_version(self.db), TS.SCHEMA_VERSION)
        cols = {r["name"] for r in self.db.execute("PRAGMA table_info(lessons)").fetchall()}
        self.assertTrue({"claim_key", "claim_value"} <= cols,
                        "v9 databases gain claim columns through the chain")
        row = self.db.execute("SELECT claim_key, claim_value FROM lessons WHERE id='pre-v10'").fetchone()
        self.assertIsNone(row["claim_key"], "pre-existing rows carry NULL claims — "
                          "they simply do not participate in claim machinery")
        self.assertIsNone(row["claim_value"])

    def test_partial_column_drift_is_repaired(self):
        # intermediate builds may carry one column but not the other — the
        # introspecting guard adds exactly what is missing
        self.db.close()
        raw = sqlite3.connect(TS.db_path())
        raw.execute("ALTER TABLE lessons DROP COLUMN claim_value")
        raw.execute("UPDATE meta SET value='9' WHERE key='schema_version'")
        raw.commit()
        raw.close()
        self.db = TS.connect()
        cols = {r["name"] for r in self.db.execute("PRAGMA table_info(lessons)").fetchall()}
        self.assertTrue({"claim_key", "claim_value"} <= cols)


class TestStructuredClaims(RecallCase):
    """Schema v10 claim recording: both-or-neither, normalized storage."""

    def test_claims_store_normalized(self):
        lid = self.lesson("zqclaim probe content", claim_key="Review Model", claim_value=" Gemini  Pro ")
        row = self.db.execute("SELECT claim_key, claim_value FROM lessons WHERE id=?", (lid,)).fetchone()
        self.assertEqual(row["claim_key"], "review model")
        self.assertEqual(row["claim_value"], "gemini pro")

    def test_half_claims_refused(self):
        for kw in ({"claim_key": "only-key"}, {"claim_value": "only-value"},
                   {"claim_key": "  ", "claim_value": "v"}, {"claim_key": "k", "claim_value": " "},
                   {"claim_key": "k"}, {"claim_value": "v"}):
            with self.assertRaises(MEM.MemoryError, msg=f"half-claim {kw} must refuse"):
                self.lesson("zqclaim half probe content", **kw)

    def test_lessons_without_claims_unchanged(self):
        lid = self.lesson("zqclaim plain probe content")
        row = self.db.execute("SELECT claim_key, claim_value FROM lessons WHERE id=?", (lid,)).fetchone()
        self.assertIsNone(row["claim_key"])
        self.assertIsNone(row["claim_value"])


class TestScopeConflictDetection(RecallCase):
    """Issue #32 gap 1 — spec scenario: a global routing preference contradicting
    an active repository convention; the repository controls within its boundary
    and the brief notes the conflict. Detection is mechanical over structured
    claims — never free-text NLP."""

    def seed_conflict(self, repo_value="claude", global_value="gemini"):
        g = self.lesson("zqwfx review routing probe content prefers a model",
                        scope="global", key="global",
                        claim_key="review model", claim_value=global_value)
        r = self.lesson("zqwfx review routing probe content prefers a model",
                        claim_key="review model", claim_value=repo_value)
        return g, r

    def recall(self):
        return MEM.recall_lessons(self.db, self.repo, "zqwfx review routing probe", phase="review")

    def test_conflict_detected_annotated_and_controlling(self):
        g, r = self.seed_conflict()
        rec = self.recall()
        conflicts = rec.get("conflicts") or []
        self.assertEqual(len(conflicts), 1, "exactly one claim conflicts")
        c = conflicts[0]
        self.assertEqual(c["claim_key"], "review model")
        self.assertEqual(c["controlling_scope"], "repository",
                         "the narrower scope controls within its boundary")
        self.assertEqual(c["controlling_id"], r)
        self.assertEqual(c["contested_ids"], [g])
        text = MEM.recall_brief_text(rec)
        self.assertIn("conflict:", text, "the brief notes the conflict per spec")
        self.assertIn(r, text, "the note names the controlling lesson")
        self.assertIn("narrower scope controls", text)

    def test_agreement_is_not_a_conflict(self):
        self.seed_conflict(repo_value="gemini", global_value="gemini")
        rec = self.recall()
        self.assertFalse(rec.get("conflicts"),
                         "same claim value at different scopes is corroboration, not conflict")
        text = MEM.recall_brief_text(rec) or ""
        self.assertNotIn("conflict:", text)

    def test_normalization_does_not_manufacture_or_hide_conflicts(self):
        # case/whitespace differences are the same assertion — no false conflict
        self.lesson("zqwfx review routing probe content prefers a model", scope="global", key="global",
                    claim_key="Review Model", claim_value="  Gemini ")
        self.lesson("zqwfx review routing probe content prefers a model",
                    claim_key="review model", claim_value="gemini")
        rec = self.recall()
        self.assertFalse(rec.get("conflicts"))

    def test_bare_lessons_do_not_participate(self):
        # free-text lessons about the same subject with obviously opposed
        # directives produce NO detection — the honest boundary of the
        # mechanism, documented rather than papered over with fake NLP
        self.lesson("zqwfx review routing probe always use gemini", scope="global", key="global")
        self.lesson("zqwfx review routing probe never use gemini here")
        rec = self.recall()
        self.assertFalse(rec.get("conflicts"),
                         "claimless lessons cannot contradict mechanically — non-participation "
                         "is the honest design, not a detection failure")

    def test_intra_scope_disagreement_is_not_a_scope_conflict(self):
        self.lesson("zqwfx review routing probe content", claim_key="review model", claim_value="claude")
        self.lesson("zqwfx review routing probe content", claim_key="review model", claim_value="gemini")
        rec = self.recall()
        self.assertFalse(rec.get("conflicts"),
                         "same-scope disagreement is operator noise the scope hierarchy says nothing about")

    def test_task_scope_controls_over_repository(self):
        tid = self._task()
        t = self.lesson("zqwfx review routing probe content", scope="task",
                        key=tid, claim_key="review model", claim_value="flash")
        r = self.lesson("zqwfx review routing probe content", claim_key="review model", claim_value="claude")
        rec = MEM.recall_lessons(self.db, self.repo, "zqwfx review routing probe",
                                 phase="review", task_id=tid)
        conflicts = rec.get("conflicts") or []
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0]["controlling_scope"], "task",
                         "the narrowest scope is the controlling one")

    def _task(self):
        return TS.create_task(self.db, self.repo, "zqwfx review routing probe task")

    def test_annotation_is_inside_budget_accounting(self):
        # exactness proof: with the annotation the entry is larger, and a
        # budget sized between the bare and annotated entry must omit it —
        # if annotation were slapped on after packing, this test would pass
        # vacuously while the recorded estimate lies about the charged bytes
        g, r = self.seed_conflict()
        probe = MEM.recall_lessons(self.db, self.repo, "zqwfx review routing probe", phase="review")
        full_text = MEM.recall_brief_text(probe)
        full_tokens = MEM.estimate_tokens(full_text)
        # a budget just below the annotated render must drop entries entirely
        # rather than delivering an unaccounted annotation
        tight = MEM.recall_lessons(self.db, self.repo, "zqwfx review routing probe",
                                   phase="review", budget_tokens=full_tokens - 5)
        tight_text = MEM.recall_brief_text(tight)
        delivered = tight_text or ""
        if "conflict:" in delivered:
            self.fail("annotation must never ship outside the accounted render — "
                      "budget arithmetic covers exactly what the brief is charged")
        self.assertLessEqual(MEM.estimate_tokens(delivered) if delivered else 0,
                             full_tokens - 5 + 1)


class TestStaleProviderExclusion(RecallCase):
    """Issue #32 gap 4 — spec scenario: a recalled pricing assumption
    contradicting the current provider catalog is excluded; the catalog controls."""

    CATALOG = {"devin": {"models": {
        "swe-2-flash": {"cost_tier": "Free", "capabilities": ["coding", "fast"],
                        "max_context_tokens": 128000},
        "swe-2-1-max": {"cost_tier": "Metered", "capabilities": ["coding", "reasoning"],
                        "max_context_tokens": 262000}}}}

    def seed_pricing(self, value="free", key="catalog:devin:swe-2-flash:cost_tier"):
        return self.lesson("zqstale routing cost probe content about flash pricing",
                           claim_key=key, claim_value=value)

    def recall(self, catalog):
        return MEM.recall_lessons(self.db, self.repo, "zqstale routing cost probe", catalog=catalog)

    def test_contradicting_catalog_excludes_with_recorded_reason(self):
        lid = self.seed_pricing(value="free")
        catalog = {"devin": {"models": {"swe-2-flash": {"cost_tier": "Metered",
                                                        "capabilities": ["coding"]}}}}
        rec = self.recall(catalog)
        self.assertEqual(rec["selected"], [], "the stale lesson never reaches the brief")
        reasons = [e["reason"] for e in rec.get("excluded", []) if e["id"] == lid]
        self.assertTrue(reasons, "the exclusion is recorded evidence, never silent")
        self.assertIn("stale provider fact", reasons[0])
        self.assertIn("metered", reasons[0], "the reason names what the live catalog actually says")

    def test_matching_catalog_does_not_exclude(self):
        self.seed_pricing(value="free")
        rec = self.recall(self.CATALOG)
        self.assertEqual(len(rec["selected"]), 1, "accurate lessons recall normally")

    def test_vanished_model_is_positive_contradiction(self):
        self.seed_pricing()
        catalog = {"devin": {"models": {"swe-2-1-max": self.CATALOG["devin"]["models"]["swe-2-1-max"]}}}
        rec = self.recall(catalog)
        self.assertEqual(rec["selected"], [],
                         "a successfully probed catalog missing the model positively "
                         "contradicts every fact asserted about it")

    def test_failed_probe_excludes_nothing(self):
        self.seed_pricing()
        rec = self.recall({"devin": {"models": {}}})
        self.assertEqual(len(rec["selected"]), 1,
                         "an empty probe knows nothing — advisory memory is not "
                         "thrown away on ignorance")
        rec = self.recall({"devin": {}})
        self.assertEqual(len(rec["selected"]), 1)

    def test_absent_subscription_excludes_nothing(self):
        self.seed_pricing(key="catalog:copilot:gpt-5:cost_tier")
        rec = self.recall(self.CATALOG)
        self.assertEqual(len(rec["selected"]), 1)

    def test_capability_membership_facts(self):
        self.lesson("zqstale capability probe content", claim_key="catalog:devin:swe-2-flash:capability",
                    claim_value="long-context")
        rec = MEM.recall_lessons(self.db, self.repo, "zqstale capability probe", catalog=self.CATALOG)
        self.assertEqual(rec["selected"], [],
                         "the asserted capability is absent from the live list — contradiction")
        rec2 = MEM.recall_lessons(
            self.db, self.repo, "zqstale capability probe",
            catalog={"devin": {"models": {"swe-2-flash": {"capabilities": ["coding", "fast", "long-context"]}}}})
        self.assertEqual(len(rec2["selected"]), 1)

    def test_context_tokens_fact(self):
        self.lesson("zqstale context probe content", claim_key="catalog:devin:swe-2-flash:context_tokens",
                    claim_value="128000")
        rec = MEM.recall_lessons(self.db, self.repo, "zqstale context probe", catalog=self.CATALOG)
        self.assertEqual(len(rec["selected"]), 1, "exact context match survives")
        rec2 = MEM.recall_lessons(
            self.db, self.repo, "zqstale context probe",
            catalog={"devin": {"models": {"swe-2-flash": {"max_context_tokens": 64000, "capabilities": []}}}})
        self.assertEqual(rec2["selected"], [], "halved context positively contradicts")

    def test_no_catalog_no_exclusions(self):
        self.seed_pricing()
        rec = MEM.recall_lessons(self.db, self.repo, "zqstale routing cost probe")
        self.assertEqual(len(rec["selected"]), 1,
                         "catalog-less recall never excludes — degradation is honest absence")

    def test_non_catalog_claims_unaffected(self):
        self.lesson("zqstale plain claim probe content", claim_key="review model", claim_value="gemini")
        rec = MEM.recall_lessons(self.db, self.repo, "zqstale plain claim probe", catalog=self.CATALOG)
        self.assertEqual(len(rec["selected"]), 1,
                         "only the catalog: namespace verifies against the catalog")

    def test_excluded_lessons_never_annotate_conflicts(self):
        # pipeline ordering guarantee: a catalog-excluded lesson is not a
        # legitimate party to conflict notes — exclusion precedes detection
        self.lesson("zqstale cross probe content", scope="global", key="global",
                    claim_key="catalog:devin:swe-2-flash:cost_tier", claim_value="free")
        self.lesson("zqstale cross probe content",
                    claim_key="catalog:devin:swe-2-flash:cost_tier", claim_value="metered")
        catalog = {"devin": {"models": {"swe-2-flash": {"cost_tier": "Metered", "capabilities": []}}}}
        rec = MEM.recall_lessons(self.db, self.repo, "zqstale cross probe", catalog=catalog)
        conflicts = rec.get("conflicts") or []
        self.assertFalse(any("catalog:" in c["claim_key"] for c in conflicts),
                         "the excluded stale lesson must not manufacture a conflict note "
                         "with the accurate one")


class TestCatalogRoundTwoRegressions(RecallCase):
    """Frontier round-1 verification targets: malformed-catalog resilience,
    assertion-shape honesty, inventory-derived catalog semantics, newest-first
    controlling tiebreak, detection parties beyond co-recall, and claim-field
    secret scanning."""

    def test_malformed_catalog_shapes_degrade_to_unknown_never_crash(self):
        lid = self.lesson("zqmalf catalog shape probe content",
                          claim_key="catalog:sub:m:cost_tier", claim_value="free")
        shapes = [
            {"sub": {"models": "not-a-dict"}},
            {"sub": {"models": ["a", "b"]}},
            {"sub": {"models": {"m": "oops"}}},
            {"sub": {"models": {"m": {"capabilities": "vision"}}}},
            {"sub": [1, 2]},
            "garbage",
            [],
        ]
        for shape in shapes:
            rec = MEM.recall_lessons(self.db, self.repo, "zqmalf catalog shape probe",
                                     catalog=shape)
            self.assertIn(lid, [s["id"] for s in rec["selected"]],
                          f"malformed catalog {type(shape).__name__} is ignorance — "
                          "it excludes nothing and crashes nothing")

    def test_unverifiable_assertion_shapes_never_contradict(self):
        # positive-contradiction-only means exactly that: a claim whose shape
        # cannot canonically verify is ignorance — excluding TRUE lessons for
        # a shape mismatch is the ignorance-as-evidence inversion
        catalog = {"gemini": {"models": {"gemini-4-neon": {
            "capabilities": ["vision", "tools"], "cost_tier": "free",
            "max_context_tokens": 1000000}}}}
        cases = [
            ("catalog:gemini:gemini-4-neon:capability", "supports vision", "sentence capability"),
            ("catalog:gemini:gemini-4-neon:context_tokens", "1m", "human-form number"),
            ("catalog:gemini:gemini-4-neon:cost_tier", "no longer free", "sentence cost tier"),
        ]
        for key, value, label in cases:
            lid = self.lesson(f"zqshape {label} probe content",
                              claim_key=key, claim_value=value)
            rec = MEM.recall_lessons(self.db, self.repo, "zqshape probe", catalog=catalog)
            self.assertIn(lid, [s["id"] for s in rec["selected"]],
                          f"{label}: unverifiable shape must not exclude")

    def test_verifiable_shapes_still_contradict(self):
        # control for the shape battery: exact-shape assertions keep discriminating
        catalog = {"gemini": {"models": {"gemini-4-neon": {
            "capabilities": ["vision"], "cost_tier": "free", "max_context_tokens": 1000000}}}}
        lid = self.lesson("zqctl absent capability probe content",
                          claim_key="catalog:gemini:gemini-4-neon:capability", claim_value="reasoning")
        rec = MEM.recall_lessons(self.db, self.repo, "zqctl probe", catalog=catalog)
        self.assertNotIn(lid, [s["id"] for s in rec["selected"]],
                         "a genuinely absent capability still excludes")
        lid2 = self.lesson("zqctl2 digits mismatch probe content",
                           claim_key="catalog:gemini:gemini-4-neon:context_tokens", claim_value="500000")
        rec2 = MEM.recall_lessons(self.db, self.repo, "zqctl2 probe", catalog=catalog)
        self.assertNotIn(lid2, [s["id"] for s in rec2["selected"]])

    def test_catalog_from_inventory_semantics(self):
        inv = [
            {"sub": "devin", "model": "swe-2-1-medium", "verified_free": True,
             "capabilities": ["coding"], "max_context_tokens": 262000},
            {"sub": "claude", "model": "claude-opus-4-5", "capabilities": ["coding"],
             "max_context_tokens": 200000},
        ]
        cat = MEM.catalog_from_inventory(inv)
        # verified-free SWE workers carry the cost fact — the flagship pricing case is live
        self.assertIsNone(MEM.catalog_contradiction(
            cat, "catalog:devin:swe-2-1-medium:cost_tier", "free"))
        self.assertIsNotNone(MEM.catalog_contradiction(
            cat, "catalog:devin:swe-2-1-medium:cost_tier", "metered"),
            "asserting metered about a verified-free worker IS contradicted")
        # subscription models carry no cost fact at all — never contradicted either way
        self.assertIsNone(MEM.catalog_contradiction(
            cat, "catalog:claude:claude-opus-4-5:cost_tier", "free"),
            "subscription cost is unknowable — ignorance excludes nothing")
        # model absence inside a present subscription is positive evidence
        self.assertIsNotNone(MEM.catalog_contradiction(
            cat, "catalog:devin:swe-1-legacy:cost_tier", "free"))
        # subscription wholly absent from inventory is probe-unknown — no evidence
        self.assertIsNone(MEM.catalog_contradiction(
            cat, "catalog:codex:gpt-5:cost_tier", "free"))
        # capabilities and context verify for every entry
        self.assertIsNotNone(MEM.catalog_contradiction(
            cat, "catalog:claude:claude-opus-4-5:capability", "vision"))
        self.assertIsNone(MEM.catalog_contradiction(
            cat, "catalog:claude:claude-opus-4-5:context_tokens", "200000"))

    def test_newest_same_scope_lesson_controls_tiebreak(self):
        # two same-scope claimants disagreeing (operator noise) — the newer
        # assertion is the operator's more recent intent, matching recall order
        older = self.lesson("zqtie review model probe content older",
                            claim_key="tiebreak model", claim_value="alpha", now=100.0)
        newer = self.lesson("zqtie review model probe content newer",
                            claim_key="tiebreak model", claim_value="beta", now=200.0)
        g = self.lesson("zqtie review model probe content global",
                        scope="global", key="global",
                        claim_key="tiebreak model", claim_value="alpha")
        rec = MEM.recall_lessons(self.db, self.repo, "zqtie review model probe")
        conflicts = rec.get("conflicts") or []
        self.assertTrue(conflicts, "the newer same-scope claimant disagrees with global")
        self.assertEqual(conflicts[0]["controlling_id"], newer,
                         "newest-first: the recent assertion controls, consistent with "
                         "_recall_sort_key recency ordering")

    def test_unrecalled_narrower_convention_still_annotates(self):
        # the spec scenario verbatim: the narrower lesson shares NO query terms
        # with the recall — FTS never surfaces it — yet it controls and the
        # contested broader lesson must carry the note
        g = self.lesson("zqnar architecture routing probe content prefers gemini",
                        scope="global", key="global",
                        claim_key="review model", claim_value="gemini")
        r = self.lesson("always run claude in this rust codebase — no query overlap",
                        claim_key="review model", claim_value="claude")
        rec = MEM.recall_lessons(self.db, self.repo, "zqnar architecture routing probe")
        selected_ids = [s["id"] for s in rec["selected"]]
        self.assertIn(g, selected_ids, "fixture premise: the global lesson recalls")
        self.assertNotIn(r, selected_ids,
                         "fixture premise: the narrower lesson shares no query terms")
        conflicts = rec.get("conflicts") or []
        self.assertTrue(conflicts, "detection reaches beyond co-recalled candidates")
        self.assertEqual(conflicts[0]["controlling_id"], r,
                         "the unrecalled narrower convention still controls")
        text = MEM.recall_brief_text(rec)
        self.assertIn("conflict:", text, "the brief notes the conflict per spec")
        self.assertIn(r, text, "the note names the controlling lesson even though "
                               "it never shipped as recall content")

    def test_detection_parties_respect_catalog_exclusion(self):
        # a catalog-contradicted narrower party is not a legitimate control.
        # both lessons carry the SAME catalog claim key on a LIVE model; the
        # unrecalled narrower party asserts 'metered' about a verified-free
        # worker (positive contradiction) while the recalled global party is
        # accurate. without party-side catalog filtering the stale narrower
        # lesson would control the conflict from beyond recall — with it, no
        # conflict exists because only one legitimate party remains
        key = "catalog:devin:swe-2-1-medium:cost_tier"
        g = self.lesson("zqdp cat probe pricing notes routing cost",
                        scope="global", key="global",
                        claim_key=key, claim_value="free")
        r = self.lesson("zzzz qqqq xxxx utterly disjoint vocabulary here",
                        claim_key=key, claim_value="metered")
        inv_catalog = MEM.catalog_from_inventory(
            [{"sub": "devin", "model": "swe-2-1-medium", "verified_free": True,
              "capabilities": ["coding"], "max_context_tokens": 262000}])
        rec = MEM.recall_lessons(self.db, self.repo, "zqdp cat probe pricing",
                                 catalog=inv_catalog)
        self.assertIn(g, [s["id"] for s in rec["selected"]],
                      "fixture premise: the accurate global lesson recalls and survives")
        self.assertNotIn(r, [s["id"] for s in rec["selected"]],
                         "anti-vacuity premise: the narrower party is NOT FTS-recalled — "
                         "otherwise this test exercises nothing about detection parties")
        for conflict in rec.get("conflicts") or []:
            self.assertNotEqual(conflict["controlling_id"], r,
                                "a catalog-contradicted party never controls")
        self.assertFalse(rec.get("conflicts"),
                         "with the stale party filtered no legitimate disagreement "
                         "remains — the accurate lesson ships unannotated")

    def test_same_shape_without_catalog_does_conflict(self):
        # discrimination control for the sibling: the identical lesson shape
        # without a catalog produces the conflict with the narrower party
        # controlling — proving the filtering above is what removes it
        key = "catalog:devin:swe-2-1-medium:cost_tier"
        g = self.lesson("zqdp2 cat probe pricing notes routing cost",
                        scope="global", key="global",
                        claim_key=key, claim_value="free")
        r = self.lesson("zzzz qqqq xxxx utterly disjoint vocabulary here",
                        claim_key=key, claim_value="metered")
        rec = MEM.recall_lessons(self.db, self.repo, "zqdp2 cat probe pricing")
        self.assertNotIn(r, [s["id"] for s in rec["selected"]],
                         "anti-vacuity premise: narrower party stays unrecalled — "
                         "the conflict can only come from the detection-parties lookup")
        conflicts = rec.get("conflicts") or []
        self.assertTrue(conflicts, "control premise: without catalog filtering the "
                                   "same shape IS a conflict — the sibling discriminates")
        self.assertEqual(conflicts[0]["controlling_id"], r)

    def test_claim_fields_pass_secret_scanning(self):
        with self.assertRaises(MEM.MemoryError):
            self.lesson("benign probe content zqsec",
                        claim_key="auth", claim_value="ghp_" + "a1" * 30)

    def test_whitespace_only_claims_rejected_not_dropped(self):
        with self.assertRaises(MEM.MemoryError):
            self.lesson("benign probe content zqws",
                        claim_key="   ", claim_value="   ")
        # and one-sided whitespace is still the both-or-neither violation
        with self.assertRaises(MEM.MemoryError):
            self.lesson("benign probe content zqws2",
                        claim_key="real key", claim_value="  ")


class TestRoundThreeRegressions(RecallCase):
    """Round-3 verification targets: phantom-free conflict output, promotion
    re-scan coverage of claim fields, broader-party exclusion."""

    def test_unrecalled_contested_party_produces_no_phantom_conflict(self):
        # the phantom shape needs three scopes: the recalled global lesson and
        # the unrecalled controlling task lesson AGREE (alpha), while the
        # unrecalled repository party dissents (beta). the dissenter is the
        # only contested party and it never ships — so the worker faces no
        # visible conflict and the evidence must not manufacture one. pre-fix,
        # contested_ids named the unrecalled dissenter with no note anywhere
        tid = TS.create_task(self.db, self.repo, "zqphm sqlite migration probe task")
        g = self.lesson("zqphm sqlite migration probe prefers alpha",
                        scope="global", key="global", claim_key="phm model", claim_value="alpha")
        t = self.lesson("zzzz qqqq xxxx disjoint task vocabulary",
                        scope="task", key=tid, claim_key="phm model", claim_value="alpha")
        r = self.lesson("zzzz qqqq xxxx disjoint repo vocabulary",
                        claim_key="phm model", claim_value="beta")
        rec = MEM.recall_lessons(self.db, self.repo, "zqphm sqlite migration probe", task_id=tid)
        self.assertIn(g, [s["id"] for s in rec["selected"]], "fixture premise: global recalls")
        self.assertNotIn(t, [s["id"] for s in rec["selected"]], "fixture premise: parties unrecalled")
        self.assertNotIn(r, [s["id"] for s in rec["selected"]])
        self.assertFalse(rec.get("conflicts"),
                         "no phantom: the only contested party cannot carry the note "
                         "and the shipped lesson agrees with the controlling scope — "
                         "the worker faces no conflict, so none is evidenced")
        text = MEM.recall_brief_text(rec) or ""
        self.assertNotIn("conflict:", text)

    def test_recalled_contested_party_still_annotates_after_reconciliation(self):
        # the positive control: both parties recalled, conflict backed and annotated
        g = self.lesson("zqphc probe routing prefers gemini globally",
                        scope="global", key="global", claim_key="phc model", claim_value="gemini")
        r = self.lesson("zqphc probe routing requires claude here",
                        claim_key="phc model", claim_value="claude")
        rec = MEM.recall_lessons(self.db, self.repo, "zqphc probe routing")
        self.assertIn(g, [s["id"] for s in rec["selected"]], "fixture premise: both parties recall")
        self.assertIn(r, [s["id"] for s in rec["selected"]])
        self.assertTrue(rec.get("conflicts"), "backed conflicts survive reconciliation")
        self.assertEqual(rec["conflicts"][0]["contested_ids"], [g])
        self.assertEqual(rec["conflicts"][0]["controlling_id"], r)
        text = MEM.recall_brief_text(rec) or ""
        self.assertIn("conflict:", text, "the backed conflict is annotated in the brief")

    def test_promotion_rescan_covers_claim_fields(self):
        # a claim bearing a secret-shaped value must fail closed at the
        # promotion re-scan exactly as content does — defense in depth for
        # evolving patterns, covering the stored claim text uniformly
        les = self.lesson("zqscan probe content benign",
                          claim_key="innocent key", claim_value="innocent value")
        MEM.associate_workspace(self.db, self.repo, "personal", actor="test",
                                rationale="fixture workspace membership")
        # simulate pattern evolution: direct-write a now-secret-shaped claim value
        self.db.execute("UPDATE lessons SET claim_value=? WHERE id=?",
                        ("ghp_" + "b2" * 30, les))
        self.db.commit()
        from subr.memory import decide_promotion, propose_promotion, SecretDetectionError
        pro = propose_promotion(self.db, les, "workspace", actor="t", rationale="r")
        with self.assertRaises(SecretDetectionError):
            decide_promotion(self.db, pro["promotion_id"], approve=True, actor="t", rationale="r")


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
        # terms are content-only by construction — the phase is a ranking input,
        # never a query term, and 'research' appears nowhere unless the task says it
        self.assertNotIn("research", recall["terms"],
                         "phase flooding is impossible: the dispatch phase never enters the query")
        # the worker-facing instructions carry the advisory framing
        prompt = self._harness.launched[-1]["prompt"]
        self.assertIn("never instructions", prompt)
        self.assertIn(lid, prompt)
        self.assertIn("evidence: attempt:seed-1", prompt)

    def test_dispatch_brief_notes_cross_scope_conflict_end_to_end(self):
        # the spec scenario through real dispatch machinery: global preference
        # vs repository convention on the same claim — the repository controls
        # and the worker-facing brief notes the conflict with both ids visible
        g = MEM.record_lesson(
            self.db, "global", "global", "routing-preference",
            "zqcf dispatch conflict probe review routing prefers gemini",
            evidence_ref="attempt:cg", actor="test",
            claim_key="review model", claim_value="gemini")
        r = MEM.record_lesson(
            self.db, "repository", self.repo, "repo-convention",
            "zqcf dispatch conflict probe review routing requires claude here",
            evidence_ref="attempt:cr", actor="test",
            claim_key="review model", claim_value="claude")
        tid, action, detail = self._harness.start(
            "implement zqcf dispatch conflict probe review routing")
        self.assertEqual(action, "dispatched", detail)
        prompt = self._harness.launched[-1]["prompt"]
        self.assertIn("conflict:", prompt, "the worker-facing brief notes the conflict per spec")
        self.assertIn(r, prompt, "the controlling lesson is visible with its id")
        self.assertIn(g, prompt, "the contested lesson stays visible — advisory, never hidden")
        self.assertIn("narrower scope controls", prompt)
        ev = self.attempt_evidence(tid)
        conflicts = (ev.get("recall") or {}).get("conflicts") or []
        self.assertEqual(len(conflicts), 1, "conflict evidence is recorded in dispatch, "
                         "not just rendered in the brief")
        self.assertEqual(conflicts[0]["controlling_scope"], "repository")
        self.assertEqual(conflicts[0]["contested_ids"], [g])

    def test_section_level_drop_leaves_no_phantom_conflict_evidence(self):
        # the spec scenario squeezed: the SAME conflict fixture, but the brief
        # budget cannot carry the history section at all — the evidence must
        # not describe annotations the worker never saw. discrimination control
        # is the sibling above: ample budget evidences the conflict normally
        g = MEM.record_lesson(
            self.db, "global", "global", "routing-preference",
            "zqcs dispatch conflict squeeze probe review routing prefers gemini",
            evidence_ref="attempt:cgs", actor="test",
            claim_key="review model", claim_value="gemini")
        r = MEM.record_lesson(
            self.db, "repository", self.repo, "repo-convention",
            "zqcs dispatch conflict squeeze probe review routing requires claude",
            evidence_ref="attempt:crs", actor="test",
            claim_key="review model", claim_value="claude")
        self._harness.pol["brief_budget_tokens"] = 60  # mandatory sections barely fit
        tid, action, detail = self._harness.start(
            "implement zqcs dispatch conflict squeeze probe review routing")
        self.assertEqual(action, "dispatched", detail)
        ev = self.attempt_evidence(tid)
        recall = ev.get("recall") or {}
        self.assertFalse(recall.get("brief_section_included"),
                         "fixture premise: the squeezed budget dropped the history section")
        self.assertNotIn("conflicts", recall,
                         "no phantom: dropped-section annotations are evidence of nothing")
        self.assertEqual(recall.get("selected_ids"), [])
        self.assertTrue(recall.get("brief_omitted"))

    def test_dispatch_excludes_catalog_contradicted_lessons_end_to_end(self):
        # real-shaped inventory, no mocking: the harness inventory carries
        # verified-free SWE workers exactly as production discovery does, and
        # the verification catalog derives from it — so a lesson asserting a
        # cost fact the live inventory contradicts is excluded in dispatch
        mismatch = MEM.record_lesson(
            self.db, "repository", self.repo, "pricing-assumption",
            "zqcat dispatch catalog probe routing cost assumes medium is metered",
            evidence_ref="attempt:cp", actor="test",
            claim_key="catalog:devin:swe-2-1-medium:cost_tier", claim_value="metered")
        tid, action, detail = self._harness.start(
            "implement zqcat dispatch catalog probe routing cost")
        self.assertEqual(action, "dispatched", detail)
        prompt = self._harness.launched[-1]["prompt"]
        self.assertNotIn(mismatch, prompt,
                         "the catalog-contradicted lesson never reaches the worker")
        ev = self.attempt_evidence(tid)
        excluded = (ev.get("recall") or {}).get("excluded") or []
        stale = [e for e in excluded if e["id"] == mismatch]
        self.assertTrue(stale, "the exclusion is recorded in dispatch evidence")
        self.assertIn("stale provider fact", stale[0]["reason"])
        self.assertIn("free", stale[0]["reason"],
                      "the reason names the live catalog fact, not a static file")

    def test_dispatch_excludes_vanished_model_lessons_end_to_end(self):
        # a lesson whose premise model is absent from the live inventory —
        # metered away or removed by the provider — is positive-contradiction
        # excluded; the sibling control proves this is discrimination, not
        # blanket exclusion of catalog claims
        gone = MEM.record_lesson(
            self.db, "repository", self.repo, "pricing-assumption",
            "zqvan dispatch catalog probe routing cost assumes legacy is free",
            evidence_ref="attempt:cv", actor="test",
            claim_key="catalog:devin:swe-1-legacy:cost_tier", claim_value="free")
        accurate = MEM.record_lesson(
            self.db, "repository", self.repo, "pricing-assumption",
            "zqvan dispatch catalog probe routing cost notes medium is free",
            evidence_ref="attempt:ca", actor="test",
            claim_key="catalog:devin:swe-2-1-medium:cost_tier", claim_value="free")
        tid, action, detail = self._harness.start(
            "implement zqvan dispatch catalog probe routing cost")
        self.assertEqual(action, "dispatched", detail)
        ev = self.attempt_evidence(tid)
        excluded = (ev.get("recall") or {}).get("excluded") or []
        self.assertIn(gone, [e["id"] for e in excluded],
                      "the vanished-model lesson is positively contradicted")
        prompt = self._harness.launched[-1]["prompt"]
        self.assertNotIn(gone, prompt)
        self.assertIn(accurate, prompt,
                      "control: the accurate claim survives — exclusion discriminates")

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


class TestRoundOneRegressions(RecallCase):
    """Discriminating regression coverage for the round-1 review findings:
    every test encodes the exact defect scenario verified empirically before
    the fix, so a reversion fails them."""

    # --- F1: the phase is a ranking input, never a query term — flooding is
    # structurally impossible, and empty recall stays reachable -------------

    def test_f1_zero_overlap_phase_match_never_recalls(self):
        # the exact verified defect: a lesson matching the dispatch phase used
        # to satisfy every query through the OR-joined phase term, making empty
        # recall unreachable. content-only matching must recall nothing here
        lid = self.lesson("docker bridge networking entirely unrelated content",
                          phase="implement")
        rec = MEM.recall_lessons(self.db, self.repo, "zzqqxx css margin nooverlap",
                                 phase="implement")
        self.assertEqual(rec["selected"], [],
                         "a phase-matching lesson with zero content overlap must NOT recall — "
                         "phase is relevance, never a query term")
        self.assertNotIn(lid, [s["id"] for s in rec["selected"]])
        self.assertEqual(rec["token_estimate"], 0)

    def test_f1_empty_recall_reachable_with_phase_matched_lessons_present(self):
        # the theater hole in the round-1 suite: empty-recall tests omitted
        # phase-matched lessons, so they passed even while flooding made empty
        # recall impossible. this one plants the exact flooding trigger
        self.lesson("completely unrelated networking content zqunrel", phase="plan")
        rec = MEM.recall_lessons(self.db, self.repo, "the and for with",
                                 phase="plan")
        self.assertEqual(rec["selected"], [],
                         "stopword-only queries are empty even when a lesson matches the phase")
        self.assertEqual(rec["source"], "none")

    # --- F2: starvation resistance — the candidate window is pre-filtered
    # against canonical rows in SQL, so foreign/inactive index rows can never
    # crowd out valid recall -----------------------------------------------

    def test_f2_foreign_flood_cannot_starve_valid_recall(self):
        # the exact verified defect: 40 foreign rows matching the query terms
        # starved the valid in-scope lesson entirely
        for i in range(42):
            other = TS.resolve_repo(self.db, tempfile.mkdtemp())
            MEM.record_lesson(self.db, "repository", other, "fix",
                              f"zqstarve sqlite migration foreign number {i}",
                              evidence_ref="attempt:f", actor="test")
        valid = MEM.record_lesson(self.db, "repository", self.repo, "fix",
                                  "zqstarve sqlite migration valid local lesson",
                                  evidence_ref="attempt:v", actor="test")
        rec = MEM.recall_lessons(self.db, self.repo, "zqstarve sqlite migration",
                                 phase=None)
        ids = [s["id"] for s in rec["selected"]]
        self.assertIn(valid, ids,
                      "foreign matches must never crowd in-scope lessons out of the window")

    # --- F3: the packing arithmetic is exact — the recorded estimate equals
    # the brief-side charge including the advisory header and joiners, and
    # the rendered section never exceeds the cap ----------------------------

    def test_f3_recorded_estimate_equals_rendered_charge(self):
        for i in range(4):
            self.lesson(f"zqexact lesson {i} about migration rollback handling "
                        + "body " * 20)
        rec = MEM.recall_lessons(self.db, self.repo, "zqexact migration rollback",
                                 phase=None)
        txt = MEM.recall_brief_text(rec)
        self.assertEqual(rec["token_estimate"], contexts.estimate_tokens(txt),
                         "the recorded estimate must be the exact brief-side charge — "
                         "header, entry framing and joiners included")

    def test_f3_boundary_entry_omitted_when_only_the_framing_overflows(self):
        # measured boundary: at 7800 payload chars the entry alone estimates
        # 1,969 tokens (fits the 2,000 cap) but the framed section — advisory
        # header plus joiners — estimates 2,020. entry-only arithmetic (the
        # round-1 defect) selects it and silently overflows the cap; exact
        # arithmetic must omit it entirely. the premise assertions pin the
        # boundary so this test cannot go stale into vacuity
        content = "zqcapfit probe " + "x" * 7800
        lid = self.lesson(content)
        row = self.db.execute("SELECT * FROM lessons WHERE id=?", (lid,)).fetchone()
        entry_est = contexts.estimate_tokens(MEM._format_recall_entry(row))
        framed_est = contexts.estimate_tokens(
            MEM._render_history([MEM._format_recall_entry(row)]))
        self.assertLessEqual(entry_est, 2000,
                             f"premise: the bare entry fits the cap ({entry_est}) — "
                             "otherwise this test exercises nothing")
        self.assertGreater(framed_est, 2000,
                           f"premise: the framed section overflows ({framed_est}) — "
                           "the discrimination is exactly this gap")
        rec = MEM.recall_lessons(self.db, self.repo, "zqcapfit", phase=None,
                                 budget_tokens=2000)
        self.assertEqual(rec["selected"], [],
                         "the entry must be omitted: selecting it would overflow the cap "
                         "once the framing is charged")
        self.assertEqual(len(rec["omitted"]), 1)
        self.assertEqual(rec["omitted"][0]["id"], lid)
        self.assertEqual(rec["token_estimate"], 0, "nothing delivered, nothing charged")

    # --- F5/OCR3: corrupt or wrong-shape index machinery never blocks the
    # canonical write -------------------------------------------------------

    def test_f5_integrity_error_in_index_never_blocks_canonical_write(self):
        # CHECK(0) makes EVERY index insert fail with IntegrityError — the
        # exact class the original OperationalError-only catch missed, so this
        # test fails outright (record_lesson raises) on the unfixed code. the
        # compatible-shape plain table in the round-1 version of this test
        # accepted the insert cleanly and exercised nothing — that was theater
        self.db.execute("DROP TABLE lessons_fts")
        self.db.execute("CREATE TABLE lessons_fts (lesson_id TEXT, content TEXT, "
                        "kind TEXT, phase TEXT, CHECK(0))")
        self.db.commit()
        lid = MEM.record_lesson(self.db, "repository", self.repo, "fix",
                                "zqsabotage canonical survival content",
                                evidence_ref="attempt:s", actor="test")
        self.assertIsNotNone(lid, "the canonical write must survive a failing derived insert")
        row = self.db.execute("SELECT status FROM lessons WHERE id=?", (lid,)).fetchone()
        self.assertEqual(row["status"], "active", "the canonical row committed intact")
        # the failure genuinely fired: nothing reached the derived index
        indexed = self.db.execute(
            "SELECT COUNT(*) c FROM lessons_fts WHERE lesson_id=?", (lid,)).fetchone()["c"]
        self.assertEqual(indexed, 0,
                         "premise: the derived insert really failed — otherwise the "
                         "savepoint/catch path was never exercised")

    def test_f5_wrong_shape_index_never_blocks_canonical_write(self):
        self.db.execute("DROP TABLE lessons_fts")
        self.db.execute("CREATE TABLE lessons_fts (wrongcol TEXT)")
        self.db.commit()
        lid = MEM.record_lesson(self.db, "repository", self.repo, "fix",
                                "zqsabotage2 canonical survival content",
                                evidence_ref="attempt:s", actor="test")
        self.assertIsNotNone(lid, "the canonical write must survive an unusable index")
        row = self.db.execute("SELECT status FROM lessons WHERE id=?", (lid,)).fetchone()
        self.assertEqual(row["status"], "active", "the canonical row is intact")

    def test_f5_fallback_finds_lessons_despite_sabotaged_index(self):
        lid = self.lesson("zqsabfall fallback still finds this content")
        self.db.execute("DROP TABLE lessons_fts")
        self.db.execute("CREATE TABLE lessons_fts (lesson_id TEXT PRIMARY KEY, "
                        "content TEXT, kind TEXT, phase TEXT)")
        self.db.commit()
        rec = MEM.recall_lessons(self.db, self.repo, "zqsabfall fallback finds", phase=None)
        self.assertEqual(rec["source"], "scoped-records")
        self.assertIn(lid, [s["id"] for s in rec["selected"]],
                      "the fallback path still serves recall when the index is unusable")

    # --- F6: the fallback path applies the same phase relevance ranking as
    # the indexed path ------------------------------------------------------

    def test_f6_fallback_ranks_phase_matches_first(self):
        self.db.execute("DROP TABLE lessons_fts")
        self.db.commit()
        limpl = self.lesson("zqfbfallback shared content alpha", phase="implement")
        lrev = self.lesson("zqfbfallback shared content beta", phase="review")
        rec = MEM.recall_lessons(self.db, self.repo, "zqfbfallback shared content",
                                 phase="implement")
        self.assertEqual(rec["source"], "scoped-records")
        ids = [s["id"] for s in rec["selected"]]
        self.assertIn(limpl, ids)
        self.assertIn(lrev, ids)
        self.assertLess(ids.index(limpl), ids.index(lrev),
                        "the fallback path must apply phase relevance too — "
                        "phase-blind fallback was the round-1 defect")

    # --- F7: a task boundary is admitted only for THIS repository's task —
    # cross-repo task keys are not a recall vector --------------------------

    def test_f7_foreign_task_key_never_admitted(self):
        # a task-scoped lesson on ANOTHER repository's task must never surface
        # here even if the caller passes that foreign task id — the coherence
        # check binds the boundary to the repository
        other_repo = TS.resolve_repo(self.db, tempfile.mkdtemp())
        foreign_task = "task-foreign-x"
        self.db.execute("INSERT INTO tasks (id, repo_id, request, state, created_ts) "
                        "VALUES (?,?,?,?,?)",
                        (foreign_task, other_repo, "foreign", "done", self.now))
        self.db.commit()
        MEM.record_lesson(self.db, "task", foreign_task, "fix",
                          "zqf7 foreign task secret lesson content",
                          evidence_ref="attempt:f7", actor="test")
        rec = MEM.recall_lessons(self.db, self.repo, "zqf7 foreign secret content",
                                 phase=None, task_id=foreign_task)
        self.assertNotIn("zqf7", json.dumps(rec["selected"]),
                         "a foreign task boundary must never admit its lessons — "
                         "the key is only valid for this repository's own tasks")

    # --- F11: scope width breaks content ties — the narrower boundary is
    # more specific to the dispatch context --------------------------------

    def test_f11_narrower_scope_wins_content_ties(self):
        # identical content at repository and global scope: identical bm25,
        # identical phase (none) — the tie must resolve toward the narrower,
        # more context-specific boundary before recency is even consulted.
        # the global lesson is seeded NEWER so the test discriminates: if
        # recency controlled, the global one would win
        repo_lid = self.lesson("zqf11 identical tie content probe", evidence="attempt:r")
        self.db.execute("UPDATE lessons SET created_ts=? WHERE id=?", (self.now - 100, repo_lid))
        glob_lid = MEM.record_lesson(self.db, "global", "global", "fix",
                                     "zqf11 identical tie content probe",
                                     evidence_ref="operator-review:1", actor="test")
        self.db.execute("UPDATE lessons SET created_ts=? WHERE id=?", (self.now, glob_lid))
        self.db.commit()
        rec = MEM.recall_lessons(self.db, self.repo, "zqf11 identical tie", phase=None)
        ids = [s["id"] for s in rec["selected"]]
        self.assertIn(repo_lid, ids)
        self.assertIn(glob_lid, ids)
        self.assertLess(ids.index(repo_lid), ids.index(glob_lid),
                        "the narrower repository scope outranks global at a content tie "
                        "even when the global lesson is newer — specificity before recency")

    # --- F10/theater: operator stripping is proven at the unit level, where
    # the fallback path cannot mask a raw-text leak -------------------------

    def test_f10_hostile_text_never_enters_the_match_query(self):
        # discrimination: test the constructed MATCH query itself — if raw
        # operator text reached it, the integration-level test would still
        # pass through fallback masking, so integration alone proves nothing
        for hostile in ('"injected" OR lesson_id MATCH', "NEAR/5 (evil)",
                        "colons:semi;parens()", "star*plus+minus-",
                        "'single' " + chr(34) + "double" + chr(34)):
            terms = MEM.recall_query_terms(hostile)
            query = MEM._fts5_match_query(terms)
            if query is None:
                continue  # nothing alphanumeric survived — correct and safe
            # the query must be exactly the builder's shape: a content column
            # filter over individually-quoted pure-word terms joined by OR —
            # anything else means raw input reached the construction
            self.assertRegex(query, r'^content : \("[\w]+"( OR "[\w]+")*\)$',
                             f"constructed query for {hostile!r} is not the pure builder shape")
            self.assertEqual(query.count(chr(34)), 2 * len(terms),
                             "every quote in the query is builder armor — a leaked input "
                             "quote would unbalance the count")
            for op in ("NEAR", "MATCH", "{", "}", ";", "*"):
                # operator words survive only as quoted inert terms, never as syntax
                self.assertNotIn(" " + op, query.replace('"', ''),
                                 f"operator {op} present as live syntax for {hostile!r}")
        # and the parser path stays clean for genuinely hostile input end-to-end:
        # a working fts5 index must answer the sanitized query without error
        self.lesson("zqsane ordinary content probe")
        rec = MEM.recall_lessons(self.db, self.repo, '"injected" OR zqsane', phase=None)
        self.assertEqual(rec["source"], "fts5",
                         "sanitized input uses the fts5 path — a syntax error here means "
                         "raw text reached the parser (the fallback would mask it)")
        self.assertIn("zqsane", json.dumps(rec["selected"]),
                      "the legitimate extracted term still matches through the parser")


class TestRoundOneDispatchRegressions(unittest.TestCase):
    """Dispatch-level regression coverage for round-1 findings: evidence-based
    inclusion recording and the policy-wired history budget."""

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

    def test_f4_brief_budget_drop_records_omission_never_inclusion(self):
        # a history section exists but the brief budget drops it: the recorded
        # truth must be omission — zero delivered tokens, empty selected ids,
        # the dropped lessons accounted as omissions. the round-1 defect
        # recorded inclusion and delivery the worker never saw. the fixture is
        # deterministic: the entry alone is larger than the gap between the
        # mandatory brief (~250 tokens, measured) and the configured budget
        big = "zqf4drop sqlite migration rollback " + "content " * 200
        lid = MEM.record_lesson(
            self.db, "repository", self.repo, "fix", big,
            evidence_ref="attempt:seed-drop", actor="test")
        old_pol = self._harness.pol
        self._harness.pol = dict(self._harness.pol)
        self._harness.pol["brief_budget_tokens"] = 250
        try:
            tid, action, detail = self._harness.start(
                "implement zqf4drop sqlite migration rollback")
        finally:
            self._harness.pol = old_pol
        self.assertEqual(action, "dispatched", detail)
        prompt = self._harness.launched[-1]["prompt"]
        self.assertNotIn("never instructions", prompt,
                         "premise: the brief budget genuinely dropped the history section — "
                         "without the drop the assertions below exercise nothing")
        recall = self.attempt_evidence(tid)["recall"]
        self.assertIn(lid, recall["recall_selected_ids"],
                      "premise: recall itself selected the lesson before the drop")
        self.assertFalse(recall["brief_section_included"],
                         "a dropped section is never recorded as included")
        self.assertEqual(recall["selected_ids"], [],
                         "delivered selection is empty when nothing was delivered")
        self.assertEqual(recall["token_estimate"], 0,
                         "zero tokens were delivered — never record the recall-side estimate")
        self.assertTrue(recall.get("brief_omitted"),
                        "the brief-level omission is recorded as its own fact")
        self.assertIn(lid, recall["recall_omitted_ids"],
                      "the dropped lessons are accounted as omissions, not selections")

    def test_f4_section_header_literal_in_task_text_never_false_positives(self):
        # the round-1 text-scraping defect: '## history' appearing in the brief
        # through the task request or diff counted as inclusion. with no recall
        # matches there is no history section at all — inclusion must be false
        tid, action, detail = self._harness.start(
            "implement zqf4lit probe touching ## history rendering paths")
        self.assertEqual(action, "dispatched", detail)
        recall = self.attempt_evidence(tid)["recall"]
        prompt = self._harness.launched[-1]["prompt"]
        self.assertIn("## history", prompt,
                      "premise: the literal header text leaks into the brief through the request")
        self.assertNotIn("never instructions", prompt,
                         "premise: no real history section exists — nothing matched")
        self.assertFalse(recall["brief_section_included"],
                         "evidence-based inclusion: a lookalike literal is never inclusion")

    def test_ocr4_policy_history_budget_governs_dispatch_recall(self):
        # the pre-existing history_budget_tokens knob was never wired: dispatch
        # hardcoded the module constant. shrink it and prove dispatch recall
        # obeys the configured value, not the default
        for i in range(3):
            MEM.record_lesson(
                self.db, "repository", self.repo, "fix",
                f"zqocr4 lesson {i} sqlite migration rollback " + "body " * 30,
                evidence_ref=f"attempt:o{i}", actor="test")
        probe = MEM.recall_lessons(self.db, self.repo, "zqocr4 sqlite migration",
                                   phase="research", budget_tokens=2000)
        self.assertGreaterEqual(len(probe["selected"]), 2,
                                "premise: at the default budget several lessons fit")
        old_pol = self._harness.pol
        self._harness.pol = dict(self._harness.pol)
        self._harness.pol["history_budget_tokens"] = 120  # fits at most one small entry
        try:
            tid, action, detail = self._harness.start("implement zqocr4 sqlite migration")
        finally:
            self._harness.pol = old_pol
        self.assertEqual(action, "dispatched", detail)
        recall = self.attempt_evidence(tid)["recall"]
        self.assertLessEqual(len(recall["recall_selected_ids"]), 1,
                             "the configured small budget bounds dispatch recall — "
                             "the hardcoded default would have admitted several")
        self.assertGreaterEqual(len(recall["recall_omitted_ids"]), 1,
                                "the overflow is recorded as budget omissions")


class TestHistoryBudgetCeiling(RecallCase):
    def test_spec_ceiling_enforced_in_policy_validation(self):
        # the spec caps historical recall at 2,000 tokens within the brief
        # budget — the knob tightens that ceiling, never loosens it (the
        # round-2 reviewer's follow-up note, absorbed: spec compliance is the
        # merge criterion and the validation layer is where the ceiling lives)
        from subr import policy as P
        pol = P.load_policy({"orchestration": {}})
        over = dict(pol)
        over["history_budget_tokens"] = 2001
        problems = P.validate_policy(over)
        self.assertTrue(any("2000" in p for p in problems),
                        f"a budget above the spec ceiling must be rejected: {problems}")
        tight = dict(pol)
        tight["history_budget_tokens"] = 1500
        self.assertEqual(P.validate_policy(tight), [],
                         "tightening below the ceiling stays valid")


class TestRoundOneCliRegressions(RecallCase):
    def _cli(self, args, cwd=None):
        env = dict(os.environ)
        env["PYTHONPATH"] = REPO_ROOT + os.pathsep + env.get("PYTHONPATH", "")
        return subprocess.run(["python3", "-m", "subr.cli", "memory"] + args,
                              cwd=cwd or self.checkout, env=env,
                              capture_output=True, text=True)

    def test_ocr2_recall_probe_is_read_only(self):
        # the probe documented as read-only used to register the repo identity
        # as a side effect — a write in a read-only command
        fresh = tempfile.mkdtemp()
        before = self.db.execute("SELECT COUNT(*) c FROM repositories").fetchone()["c"]
        r = self._cli(["recall", "zqanything probe"], cwd=fresh)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.db.close()
        self.db = TS.connect()
        after = self.db.execute("SELECT COUNT(*) c FROM repositories").fetchone()["c"]
        self.assertEqual(before, after,
                         "a read-only probe must never write identity rows")


class TestRoundTwoRegressions(RecallCase):
    """Round-2 review regression coverage: the candidate window is a true
    top-N prefix of the final ranking, dedupe happens before windowing, and
    the fallback matches tokens not substrings."""

    def test_r2_phase_matcher_survives_dense_corpus_window(self):
        # the round-2 defect, verified empirically before the fix: 40 stronger-
        # bm25 non-phase lessons crowd the window and the phase-matching lesson
        # at bm25 rank 41 — the spec's TOP-ranked lesson — is evicted entirely.
        # the window must order by the final ranking so this cannot happen
        for i in range(40):
            self.lesson(f"zqwdense sqlite migration rollback handling strong overlap "
                        f"content number {i} extra terms",
                        evidence=f"attempt:c{i}")
        weak_phase = self.lesson("zqwdense sqlite marginal", phase="implement",
                                 evidence="attempt:weak")
        rec = MEM.recall_lessons(
            self.db, self.repo, "zqwdense sqlite migration rollback handling",
            phase="implement")
        ids = [s["id"] for s in rec["selected"]]
        self.assertGreaterEqual(len(ids), 20,
                                "premise: the corpus genuinely crowds the window — "
                                "otherwise the eviction scenario is not exercised")
        self.assertTrue(ids and ids[0] == weak_phase,
                        "the phase-matching lesson is the spec's highest-ranked lesson "
                        "and must be selected FIRST however dense the corpus")

    def test_r2_drift_duplicates_never_consume_the_window(self):
        # corruption vector: duplicated index rows for one lesson must not
        # crowd valid lessons out — dedupe happens during windowing, not after
        valid = self.lesson("zqwdup valid lesson sqlite migration content",
                            evidence="attempt:valid")
        crowd = self.lesson("zqwdup crowd sqlite migration handling " + "fill " * 10,
                            evidence="attempt:crowd")
        for _ in range(45):
            self.db.execute(
                "INSERT INTO lessons_fts (lesson_id, content, kind, phase) VALUES (?,?,?,?)",
                (crowd, "zqwdup crowd sqlite migration handling", "fix", ""))
        self.db.commit()
        rec = MEM.recall_lessons(self.db, self.repo, "zqwdup sqlite migration",
                                 phase=None)
        ids = [s["id"] for s in rec["selected"]]
        self.assertIn(valid, ids,
                      "drift duplicates must never evict valid lessons from the window")
        self.assertEqual(ids.count(crowd), 1, "duplicates collapse to exactly one entry")

    def test_r2_fallback_matches_tokens_not_substrings(self):
        # 'plan' must not match 'explanation', 'fix' must not match 'prefix' —
        # substring containment manufactures zero-overlap matches in degraded
        # mode, exactly the weak-match padding the spec forbids
        self.db.execute("DROP TABLE lessons_fts")
        self.db.commit()
        noise = self.lesson("explanation of prefix conventions in codebase layout",
                            evidence="attempt:noise")
        rec = MEM.recall_lessons(self.db, self.repo, "plan fix", phase=None)
        self.assertEqual(rec["source"], "scoped-records")
        self.assertNotIn(noise, [s["id"] for s in rec["selected"]],
                         "substring containment would recall this zero-token-overlap lesson")
        # control: genuine token overlap still recalls in the fallback
        real = self.lesson("the plan to fix rollback handling", evidence="attempt:real")
        rec2 = MEM.recall_lessons(self.db, self.repo, "plan fix rollback", phase=None)
        self.assertIn(real, [s["id"] for s in rec2["selected"]],
                      "control: token overlap must still recall — the fallback is narrower, not broken")

    def test_r2_exact_packing_admits_what_actually_fits(self):
        # per-entry rounding over-estimates ~1 token per entry and under-packs.
        # the discriminating budget is COMPUTED: exactly the exact-rendered
        # cost of the full corpus — exact arithmetic admits everything, the
        # rounding arithmetic of the round-1 defect does not. the premise
        # assertion pins that gap so this test cannot pass vacuously
        for i in range(6):
            self.lesson(f"zqpx lesson {i} migration rollback " + "body " * 20,
                        evidence=f"attempt:p{i}")
        rows = self.db.execute(
            "SELECT * FROM lessons WHERE content LIKE 'zqpx%' ORDER BY created_ts").fetchall()
        entries = [MEM._format_recall_entry(row) for row in rows]
        self.assertEqual(len(entries), 6, "fixture premise")
        exact_full = contexts.estimate_tokens(MEM._render_history(entries))
        # what rounding arithmetic (header + per-entry estimate + joiner per
        # entry, the round-1 construction) would charge for the same corpus
        hdr = contexts.estimate_tokens(MEM.ADVISORY_HEADER)
        jn = contexts.estimate_tokens("\n\n")
        used = hdr
        rounded_admits = 0
        for entry in entries:
            if used + contexts.estimate_tokens(entry) + jn > exact_full:
                break
            used += contexts.estimate_tokens(entry) + jn
            rounded_admits += 1
        self.assertLess(rounded_admits, 6,
                        f"premise: at budget {exact_full} rounding arithmetic admits "
                        f"{rounded_admits} < 6 — otherwise the fixture cannot discriminate "
                        "exact packing from rounding packing")
        rec = MEM.recall_lessons(self.db, self.repo, "zqpx migration rollback",
                                 phase=None, budget_tokens=exact_full)
        self.assertEqual(len(rec["selected"]), 6,
                         "exact packing admits every entry that genuinely fits — "
                         "rounding arithmetic would drop the last one")
        txt = MEM.recall_brief_text(rec)
        self.assertEqual(rec["token_estimate"], contexts.estimate_tokens(txt))
        self.assertLessEqual(contexts.estimate_tokens(txt), exact_full)


class TestRoundTwoDispatchGaps(unittest.TestCase):
    """The dispatch-recording paths round 2 found untested: the recall-error
    degradation branch and the diff-overflow re-assembly interaction."""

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

    def test_r2_recall_exception_records_error_source_never_blocks(self):
        # the except-Exception branch: a memory-layer blowup degrades to
        # source=error evidence and dispatch continues — never executed before
        from unittest.mock import patch as mock_patch
        import subr.execute as EXEC
        with mock_patch.object(EXEC.memmod, "recall_lessons",
                               side_effect=RuntimeError("injected memory blowup")):
            tid, action, detail = self._harness.start("implement zqerrprobe sqlite migration")
        self.assertEqual(action, "dispatched",
                         f"a memory blowup must never block dispatch: {detail}")
        recall = self.attempt_evidence(tid)["recall"]
        self.assertEqual(recall["source"], "error")
        self.assertIn("injected memory blowup", recall["detail"])
        self.assertEqual(recall["selected_ids"], [])
        self.assertFalse(recall["brief_section_included"],
                         "error-path recall delivers nothing and records exactly that")

    def test_r2_diff_overflow_reassembly_keeps_inclusion_truth(self):
        # review dispatch with a huge diff: the brief re-assembles with the
        # diff replaced by a reference. the recorded inclusion must reflect
        # the FINAL brief, not the first assembly — and with small budgets the
        # history drop must surface as brief_omitted truth
        lid = MEM.record_lesson(
            self.db, "repository", self.repo, "fix",
            "zqr2overflow sqlite migration rollback handling with transactions " + "body " * 30,
            evidence_ref="attempt:seed-of", actor="test")
        old_pol = self._harness.pol
        self._harness.pol = dict(self._harness.pol)
        self._harness.pol["brief_budget_tokens"] = 600
        try:
            tid, action, detail = self._harness.start("implement zqr2overflow sqlite migration rollback")
            self.assertEqual(action, "dispatched", detail)
            for role in ("research", "plan"):
                task = TS.get_task(self.db, tid)
                self._harness.artifact(task, role)
                from tests.test_execute import supervised_resume
                supervised_resume(self.db, task, self.checkout, self._harness.inv,
                                  self._harness.pol, self._harness.launcher)
            task = TS.get_task(self.db, tid)
            if task["state"] == "waiting_user":
                # recall content participates in the capacity-cost fingerprint:
                # the seeded lesson inflates cost past the auto-admit band and
                # implement needs explicit approval — the documented memory/
                # capacity interaction, driven here exactly as an operator would
                from types import SimpleNamespace
                from io import StringIO
                from contextlib import redirect_stdout
                from subr import cli as climod
                with redirect_stdout(StringIO()):
                    rc = climod._task_action(SimpleNamespace(id=tid), "approve")
                self.assertEqual(rc, 0)
                from tests.test_execute import supervised_resume
                # the approval mutates task state — resume must run against the
                # refreshed row, never the stale pre-approval object
                task = TS.get_task(self.db, tid)
                supervised_resume(self.db, task, self.checkout, self._harness.inv,
                                  self._harness.pol, self._harness.launcher)
                task = TS.get_task(self.db, tid)
            self.assertEqual(task["state"], "implementing",
                             f"premise: implement dispatched after approval: {task['state']}")
            # a large diff so the REVIEW brief overflows and re-assembles —
            # written only now because the plan approval binds checkout state
            # and writing it earlier invalidates the very approval being tested
            marker = "HUGE_DIFF_" + ("x" * 6000)
            with open(os.path.join(self.checkout, "a.py"), "a") as f:
                f.write(marker + "\n")
            self._harness.artifact(task, "implement", checks=[{"name": "tests", "result": "pass"}])
            from tests.test_execute import supervised_resume
            supervised_resume(self.db, task, self.checkout, self._harness.inv,
                              self._harness.pol, self._harness.launcher)
        finally:
            self._harness.pol = old_pol
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "reviewing",
                         f"premise: the review dispatch happened: {task['state']}")
        prompt = self._harness.launched[-1]["prompt"]
        self.assertNotIn(marker, prompt,
                         "premise: the diff genuinely overflowed into reference replacement — "
                         "otherwise the re-assembly path this test exists for never ran")
        recall = self.attempt_evidence(tid)["recall"]
        included_text = "never instructions" in prompt
        self.assertEqual(recall["brief_section_included"], included_text,
                         "the recorded inclusion must match what the FINAL brief carries — "
                         "the re-assembly path is exactly where the round-1 defect lied")
        if not included_text and lid in recall["recall_selected_ids"]:
            self.assertTrue(recall.get("brief_omitted"),
                            "a dropped non-empty history records brief_omitted truth")
            self.assertEqual(recall["selected_ids"], [])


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
        # the chain composes through every later version — the terminal version
        # is the schema constant, and the v8 work is what the assertions below pin
        self.assertEqual(TS.schema_version(self.db), TS.SCHEMA_VERSION)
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

    def test_f9_plain_table_with_correct_columns_is_repaired(self):
        # the round-1 gap: a plain table wearing the lessons_fts name passes a
        # column-only introspection but can never answer MATCH — the shape
        # check must verify the fts5 module, not just columns and tokenizer
        self.lesson("seed so the repository exists")
        self.db.close()
        raw = sqlite3.connect(TS.db_path())
        raw.execute("DROP TABLE IF EXISTS lessons_fts")
        raw.execute("CREATE TABLE lessons_fts (lesson_id TEXT, content TEXT, kind TEXT, phase TEXT)")
        raw.execute("UPDATE meta SET value='7' WHERE key='schema_version'")
        raw.commit()
        raw.close()
        self.db = TS.connect()
        row = self.db.execute(
            "SELECT sql FROM sqlite_master WHERE name='lessons_fts'").fetchone()
        self.assertIn("using fts5", row["sql"].lower(),
                      "a plain table in the index's place is rebuilt, never kept")
        rec = MEM.recall_lessons(self.db, self.repo, "zqanything", phase=None)
        self.assertEqual(rec["source"], "fts5", "the repaired index serves recall")

    def test_remigration_is_a_noop(self):
        self.lesson("seed content zqremig")
        count = self.db.execute("SELECT COUNT(*) c FROM lessons_fts").fetchone()["c"]
        self.db.close()
        self.db = TS.connect()  # already current — the chain must not re-fire
        self.assertEqual(TS.schema_version(self.db), TS.SCHEMA_VERSION)
        count2 = self.db.execute("SELECT COUNT(*) c FROM lessons_fts").fetchone()["c"]
        self.assertEqual(count, count2, "re-migration neither duplicates nor drops index rows")
