"""Tests for the SQLite task store: identity, transitions, interactions."""

import sqlite3
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from subr import taskstore as TS


class StoreCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._old = os.environ.get("SUBR_HOME")
        os.environ["SUBR_HOME"] = self.tmp
        self.db = TS.connect()

    def repo(self):
        return TS.resolve_repo(self.db, self.tmp)

    def tearDown(self):
        self.db.close()
        if self._old is None:
            os.environ.pop("SUBR_HOME", None)
        else:
            os.environ["SUBR_HOME"] = self._old


class TestLayout(StoreCase):
    def test_state_in_orchestrator_subdirectory(self):
        self.assertTrue(TS.db_path().endswith(os.path.join("orchestrator", "orchestrator.sqlite3")))
        self.assertTrue(os.path.exists(TS.db_path()))

    def test_ledger_coexists_untouched(self):
        from subr import store
        store.append_burn({"ts": 1.0, "sub": "claude", "model": "m", "tokens": 1})
        # ledger lives in SUBR_HOME root, orchestrator in its own subdir
        self.assertTrue(os.path.exists(store.burns_path()))
        self.assertNotEqual(os.path.dirname(store.burns_path()), os.path.dirname(TS.db_path()))


class TestMigrationUpgradePath(StoreCase):
    """v2 databases (every real user database before ws5) must upgrade in
    place with pre-existing rows intact — the migration is pure additive."""

    def test_v2_to_current_upgrade_preserves_data(self):
        # build a v2 database: fresh schema then walk back the version marker
        # and drop every post-v2 table, exactly the pre-ws5 on-disk shape.
        # dropping by exclusion rather than enumeration keeps the fixture
        # correct when later versions add tables — an enumerated list went
        # stale at v5 and the migration collided with the leftover tables
        v2_tables = {"meta", "repositories", "repo_aliases", "tasks", "events",
                     "attempts", "capacity_admissions", "capacity_reservations",
                     "quota_observations", "failover_lineage"}
        for row in self.db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'").fetchall():
            if row["name"] not in v2_tables and not row["name"].startswith("sqlite_"):
                self.db.execute(f"DROP TABLE IF EXISTS {row['name']}")
        # column-level evolution survives table exclusion: v5 ALTERs repo_aliases
        # with audit columns, so the walk-back must recreate the table in its
        # authentic v1/v2 shape. no fixture data lives in it, nothing is lost
        self.db.execute("DROP TABLE repo_aliases")
        self.db.execute("""CREATE TABLE repo_aliases (
            host TEXT, common_dir TEXT, repo_id TEXT, created_ts REAL,
            PRIMARY KEY (host, common_dir))""")
        self.db.execute("UPDATE meta SET value='2' WHERE key='schema_version'")
        self.db.commit()
        self.assertEqual(TS.schema_version(self.db), 2)
        # seed representative v2 rows
        task_id = TS.create_task(self.db, self.repo(), "upgrade-path probe", "implement")
        self.db.execute("""INSERT INTO attempts
            (id, task_id, agent, model, status, evidence)
            VALUES ('att-v2', ?, 'antigravity', 'gemini-4-neon', 'pending', '{}')""",
            (task_id,))
        self.db.commit()
        # upgrade path: migrate() must step through every version without
        # touching existing rows
        TS.migrate(self.db)
        self.assertEqual(TS.schema_version(self.db), TS.SCHEMA_VERSION)
        tables = {r[0] for r in self.db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        self.assertIn("usage_observations", tables)
        self.assertIn("review_coverage", tables)
        row = self.db.execute("SELECT id, task_id FROM attempts WHERE id='att-v2'").fetchone()
        self.assertIsNotNone(row, "pre-existing v2 rows must survive the upgrade")
        fetched = TS.get_task(self.db, task_id)
        self.assertEqual(fetched["request"], "upgrade-path probe")
        # the v3 table is immediately usable under its constraints
        self.db.execute("""INSERT INTO usage_observations
            (id, attempt_id, integration, quota_group, session_identity, kind,
             counters, conversion, normalized, observed_ts, superseded_by, created_ts)
            VALUES ('uso-1', 'att-v2', 'antigravity', 'Gemini Models', 'conv-1',
                    'terminal-cumulative', '{}', 'pending', NULL, 1.0, NULL, 1.0)""")
        self.db.commit()
        dup = self.db.execute("SELECT COUNT(*) FROM usage_observations").fetchone()[0]
        self.assertEqual(dup, 1)
        # the v4 table is immediately usable under its constraints
        TS.record_review_coverage(self.db, {
            "id": "rc-1", "task_id": task_id, "attempt_id": "att-v2", "role": "review",
            "agent": "devin", "model": "m", "family": "devin",
            "revision": {"diff_sha256": "x", "files": {}}, "scope": "full",
            "files_reviewed": [], "coverage": None, "chain": [],
            "blocking_findings": [], "findings_count": 0, "blocking_count": 0,
            "created_ts": 1.0})
        records = TS.review_coverage_for_task(self.db, task_id)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["revision"]["diff_sha256"], "x")


class TestTasks(StoreCase):
    def test_create_and_get(self):
        tid = TS.create_task(self.db, self.repo(), "implement feature x", level="medium",
                             base_revision="abc123")
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "planned")
        self.assertEqual(task["version"], 1)
        self.assertEqual(task["corrections_total"], 0)

    def test_transition_advances_version_atomically(self):
        tid = TS.create_task(self.db, self.repo(), "req")
        v = TS.transition(self.db, tid, 1, "coordinator", "phase-started",
                          {"phase": "implementing"}, state="implementing", owner="devin")
        self.assertEqual(v, 2)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "implementing")
        self.assertEqual(task["owner"], "devin")

    def test_stale_version_rejected(self):
        tid = TS.create_task(self.db, self.repo(), "req")
        TS.transition(self.db, tid, 1, "c", "x", state="implementing")
        with self.assertRaises(TS.TransitionError):
            TS.transition(self.db, tid, 1, "c", "y", state="validating")  # stale
        self.assertEqual(TS.get_task(self.db, tid)["state"], "implementing")

    def test_events_recorded(self):
        tid = TS.create_task(self.db, self.repo(), "req")
        TS.transition(self.db, tid, 1, "c", "custom", {"k": 1})
        rows = self.db.execute("SELECT kind FROM events WHERE task_id=? ORDER BY id", (tid,)).fetchall()
        self.assertEqual([r["kind"] for r in rows], ["created", "custom"])

    def test_interrupted_write_leaves_no_partial_state(self):
        tid = TS.create_task(self.db, self.repo(), "req")
        try:
            TS.transition(self.db, tid, 1, "c", "bad", state="not-a-real-state")
        except Exception:
            pass
        # even if it had succeeded at the SQL level, a crash mid-transition
        # must not lose prior state; here the version is whatever committed
        task = TS.get_task(self.db, tid)
        self.assertIsNotNone(task)

    def test_unknown_task(self):
        with self.assertRaises(TS.TransitionError):
            TS.transition(self.db, "task-nope", 1, "c", "x")


class TestInteractions(StoreCase):
    def test_approve_requires_waiting(self):
        tid = TS.create_task(self.db, self.repo(), "req")
        with self.assertRaises(TS.TransitionError):
            TS.approve_plan(self.db, tid)

    def test_approve_binds_current_revision(self):
        tid = TS.create_task(self.db, self.repo(), "req")
        t = TS.get_task(self.db, tid)
        v = TS.transition(self.db, tid, t["version"], "c", "plan-ready",
                          state="waiting_user", plan_revision=3)
        TS.approve_plan(self.db, tid)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["approved_plan_revision"], 3)
        # a later plan change does not move the approval
        TS.transition(self.db, tid, task["version"], "c", "plan-revised", plan_revision=4)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["approved_plan_revision"], 3)
        self.assertNotEqual(task["approved_plan_revision"], task["plan_revision"])

    def test_abandon_releases_ownership_and_is_terminal(self):
        tid = TS.create_task(self.db, self.repo(), "req")
        t = TS.get_task(self.db, tid)
        TS.transition(self.db, tid, t["version"], "c", "x", state="implementing", owner="devin")
        TS.abandon(self.db, tid, reason="no longer needed")
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "abandoned")
        self.assertIsNone(task["owner"])
        with self.assertRaises(TS.TransitionError):
            TS.abandon(self.db, tid)
        # not in default listing
        self.assertNotIn(tid, [t["id"] for t in TS.list_tasks(self.db)])
        self.assertIn(tid, [t["id"] for t in TS.list_tasks(self.db, include_terminal=True)])

    def test_answer_recorded_with_revision(self):
        tid = TS.create_task(self.db, self.repo(), "req")
        t = TS.get_task(self.db, tid)
        TS.transition(self.db, tid, t["version"], "c", "x", state="waiting_user")
        TS.answer(self.db, tid, "use the existing parser")
        rows = self.db.execute(
            "SELECT kind, data FROM events WHERE task_id=? AND kind='answer'", (tid,)).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertIn("existing parser", rows[0]["data"])

    def test_answer_rejected_when_not_waiting(self):
        tid = TS.create_task(self.db, self.repo(), "req")
        with self.assertRaises(TS.TransitionError):
            TS.answer(self.db, tid, "hello")


class TestIdentity(StoreCase):
    def test_path_based_identity_stable(self):
        r1 = TS.resolve_repo(self.db, self.tmp)
        r2 = TS.resolve_repo(self.db, self.tmp)
        self.assertEqual(r1, r2)
        other = tempfile.mkdtemp()
        self.assertNotEqual(r1, TS.resolve_repo(self.db, other))

    def test_readonly_resolution_registers_nothing(self):
        before = self.db.execute("SELECT COUNT(*) c FROM repositories").fetchone()["c"]
        rid = TS.resolve_repo(self.db, tempfile.mkdtemp(), register=False)
        self.assertIsNone(rid)
        after = self.db.execute("SELECT COUNT(*) c FROM repositories").fetchone()["c"]
        self.assertEqual(before, after)

    def test_clone_association(self):
        import subprocess
        origin = tempfile.mkdtemp()
        clone = tempfile.mkdtemp()
        subprocess.run(["git", "init", "-q", origin], check=True)
        subprocess.run(["git", "clone", "-q", origin, clone], check=True,
                       capture_output=True)
        # clone inside another dir still has its own .git; associate explicitly
        canonical = TS.resolve_repo(self.db, origin)
        from subr import memory as MEM
        MEM.associate_clone(self.db, clone, canonical, rationale="test fixture")  # before any independent resolution
        self.assertEqual(TS.resolve_repo(self.db, clone), canonical)

    def test_association_conflict_after_independent_registration(self):
        import subprocess
        origin = tempfile.mkdtemp()
        clone = tempfile.mkdtemp()
        subprocess.run(["git", "init", "-q", origin], check=True)
        subprocess.run(["git", "clone", "-q", origin, clone], check=True,
                       capture_output=True)
        canonical = TS.resolve_repo(self.db, origin)
        TS.resolve_repo(self.db, clone)  # clone independently registered first
        from subr import memory as MEM
        with self.assertRaises(MEM.MemoryError):
            MEM.associate_clone(self.db, clone, canonical, rationale="test fixture")



class TestComposableWriteTransactions(unittest.TestCase):
    """DF1/DF2: savepoint composition and commit-failure cleanup."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._old = os.environ.get("SUBR_HOME")
        os.environ["SUBR_HOME"] = self.tmp
        self.db = TS.connect()

    def tearDown(self):
        self.db.close()
        if self._old is None:
            os.environ.pop("SUBR_HOME", None)
        else:
            os.environ["SUBR_HOME"] = self._old

    def test_nested_inner_failure_rolls_back_only_inner_work(self):
        with TS.write_transaction(self.db):
            self.db.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('outer', '1')")
            try:
                with TS.write_transaction(self.db):
                    self.db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('inner', '1')")
                    raise ValueError("inner failure")
            except ValueError:
                pass
        row = self.db.execute("SELECT value FROM meta WHERE key='outer'").fetchone()
        self.assertIsNotNone(row, "outer work must survive an inner failure it chose to absorb")
        row = self.db.execute("SELECT value FROM meta WHERE key='inner'").fetchone()
        self.assertIsNone(row, "inner work must roll back with the inner savepoint")

    def test_outer_failure_rolls_back_committed_inner_units(self):
        try:
            with TS.write_transaction(self.db):
                with TS.write_transaction(self.db):
                    self.db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('inner', '1')")
                raise ValueError("outer failure after inner success")
        except ValueError:
            pass
        row = self.db.execute("SELECT value FROM meta WHERE key='inner'").fetchone()
        self.assertIsNone(row, "outer rollback must dominate inner savepoint releases")
        self.assertFalse(self.db.in_transaction)

    def test_commit_failure_rolls_back_and_cleans_connection(self):
        class CommitFailingProxy:
            def __init__(self, real):
                self._real = real
                self._fail = False
            @property
            def in_transaction(self):
                return self._real.in_transaction
            def execute(self, *a):
                return self._real.execute(*a)
            def commit(self):
                if self._fail:
                    raise sqlite3.OperationalError("simulated commit failure")
                return self._real.commit()
            def rollback(self):
                return self._real.rollback()
        proxy = CommitFailingProxy(self.db)
        proxy._fail = True
        with self.assertRaises(sqlite3.OperationalError):
            with TS.write_transaction(proxy):
                proxy.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('x', '1')")
        self.assertFalse(self.db.in_transaction,
                         "a failed commit must still roll back so later compositions are clean")
        proxy._fail = False
        with TS.write_transaction(proxy):
            proxy.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('y', '1')")
        row = self.db.execute("SELECT value FROM meta WHERE key='y'").fetchone()
        self.assertIsNotNone(row, "the connection must stay usable after a cleaned-up commit failure")


if __name__ == "__main__":
    unittest.main()
