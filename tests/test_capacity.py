"""Capacity persistence, admission validation and bounded configuration tests."""
import copy
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from subr import capacity as CAP
from subr import policy as P
from subr import taskstore as TS


def write_v1_database(root):
    """Create the execution-only schema exactly as schema version 1 shipped."""
    orch = os.path.join(root, "orchestrator")
    os.makedirs(orch, exist_ok=True)
    path = os.path.join(orch, "orchestrator.sqlite3")
    db = sqlite3.connect(path)
    with db:
        db.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
        db.execute("INSERT INTO meta VALUES ('schema_version', '1')")
        db.execute("""CREATE TABLE repositories (
            id TEXT PRIMARY KEY, host TEXT, common_dir TEXT, created_ts REAL)""")
        db.execute("""CREATE TABLE repo_aliases (
            host TEXT, common_dir TEXT, repo_id TEXT, created_ts REAL,
            PRIMARY KEY (host, common_dir))""")
        db.execute("""CREATE TABLE tasks (
            id TEXT PRIMARY KEY, repo_id TEXT NOT NULL, request TEXT NOT NULL,
            level TEXT, state TEXT NOT NULL, phase TEXT,
            owner TEXT, next_action TEXT,
            base_revision TEXT, working_revision TEXT,
            plan_revision INTEGER DEFAULT 0, approved_plan_revision INTEGER DEFAULT 0,
            return_phase TEXT,
            corrections_total INTEGER DEFAULT 0, failure_counts TEXT DEFAULT '{}',
            post_diagnosis_used INTEGER DEFAULT 0,
            version INTEGER NOT NULL DEFAULT 1,
            created_ts REAL, updated_ts REAL,
            FOREIGN KEY (repo_id) REFERENCES repositories(id))""")
        db.execute("""CREATE TABLE events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, ts REAL,
            kind TEXT, actor TEXT, data TEXT,
            FOREIGN KEY (task_id) REFERENCES tasks(id))""")
        db.execute("""CREATE TABLE attempts (
            id TEXT PRIMARY KEY, task_id TEXT NOT NULL, phase TEXT, role TEXT,
            agent TEXT, model TEXT, started_ts REAL, ended_ts REAL,
            status TEXT, usage TEXT, evidence TEXT,
            FOREIGN KEY (task_id) REFERENCES tasks(id))""")
        db.execute("INSERT INTO repositories VALUES (?,?,?,?)",
                   ("repo-live", "host", "/common", 10.0))
        db.execute("""INSERT INTO tasks
            (id, repo_id, request, level, state, phase, owner, next_action,
             base_revision, working_revision, plan_revision, approved_plan_revision,
             return_phase, corrections_total, failure_counts, post_diagnosis_used,
             version, created_ts, updated_ts)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            ("task-live", "repo-live", "implement feature", "medium", "implementing",
             "implement", "devin", "wait for artifact", "base", "work", 1, 1,
             None, 2, json.dumps({"tests:test_x": 1}), 0, 4, 20.0, 30.0))
        db.execute("INSERT INTO events (task_id, ts, kind, actor, data) VALUES (?,?,?,?,?)",
                   ("task-live", 30.0, "phase-started", "coordinator", "{}"))
        db.execute("""INSERT INTO attempts
            (id, task_id, phase, role, agent, model, started_ts, ended_ts,
             status, usage, evidence)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            ("att-live", "task-live", "implement", "implement", "devin", "swe-2-1-high",
             25.0, None, "dispatched", None, json.dumps({"artifact": "/tmp/result.json"})))
    db.close()


class CapacityCase(unittest.TestCase):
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


class TestCapacityMigration(CapacityCase):
    def table_names(self):
        rows = self.db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        return {r["name"] for r in rows}

    def connect_concurrently(self, count=2):
        barrier = threading.Barrier(count)
        errors = []

        def worker():
            try:
                barrier.wait(timeout=5)
                db = TS.connect()
                db.close()
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(count)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        return errors

    def test_fresh_database_is_latest_version_with_capacity_tables(self):
        version = self.db.execute(
            "SELECT value FROM meta WHERE key='schema_version'").fetchone()["value"]
        self.assertEqual(int(version), TS.SCHEMA_VERSION)
        self.assertGreaterEqual(TS.SCHEMA_VERSION, 2)
        for table in ("capacity_admissions", "capacity_reservations",
                      "quota_observations", "failover_lineage"):
            self.assertIn(table, self.table_names())

    def test_reservation_observation_and_lineage_tables_are_writable(self):
        repo = TS.resolve_repo(self.db, self.tmp)
        tid = TS.create_task(self.db, repo, "review capacity")
        TS.record_attempt(self.db, tid, "att-base", "review", "review",
                          "antigravity", "claude-opus-5-5")
        admission = valid_admission(tid, "att-base")
        CAP.record_admission(self.db, admission)
        now = time.time()
        with self.db:
            for window in ("5h", "weekly"):
                self.db.execute("""INSERT INTO capacity_reservations
                    (id, admission_id, task_id, attempt_id, integration, quota_group, window,
                     reserved_fraction, exclusive, status, created_ts, updated_ts, evidence)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    ("res-" + window, admission["id"], tid, "att-base", "antigravity",
                     "third-party", window, 0.1, 0, "active", now, now, "{}"))
            self.db.execute("""INSERT INTO quota_observations
                (id, integration, quota_group, window, kind, observed_ts, reset_ts,
                 evidence, created_ts)
                VALUES (?,?,?,?,?,?,?,?,?)""",
                ("obs-1", "antigravity", "third-party", "5h", "exhaustion",
                 now, now + 3600, "{}", now))
            self.db.execute("""INSERT INTO failover_lineage
                (id, task_id, phase, role, exhausted_attempt_id, replacement_attempt_id,
                 failover_index, status, evidence, created_ts, updated_ts)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                ("fo-1", tid, "review", "review", "att-base", None, 1,
                 "pending", "{}", now, now))
        counts = [self.db.execute(f"SELECT COUNT(*) c FROM {table}").fetchone()["c"]
                  for table in ("capacity_reservations", "quota_observations", "failover_lineage")]
        self.assertEqual(counts, [2, 1, 1])
        with self.assertRaises(sqlite3.IntegrityError):
            with self.db:
                self.db.execute("""INSERT INTO capacity_reservations
                    (id, admission_id, task_id, attempt_id, integration, quota_group, window,
                     reserved_fraction, exclusive, status, created_ts, updated_ts, evidence)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    ("res-duplicate", admission["id"], tid, "att-base", "antigravity",
                     "third-party", "5h", 0.1, 0, "active", now, now, "{}"))

    def test_reservation_bounds_and_superseded_status_are_enforced(self):
        repo = TS.resolve_repo(self.db, self.tmp)
        tid = TS.create_task(self.db, repo, "reserve capacity")
        TS.record_attempt(self.db, tid, "att-reserve", "review", "review",
                          "antigravity", "claude-opus-5-5")
        admission = valid_admission(tid, "att-reserve")
        CAP.record_admission(self.db, admission)
        now = time.time()

        def insert(reservation_id, window, fraction, exclusive, status="active"):
            with self.db:
                self.db.execute("""INSERT INTO capacity_reservations
                    (id, admission_id, task_id, attempt_id, integration, quota_group, window,
                     reserved_fraction, exclusive, status, created_ts, updated_ts, evidence)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (reservation_id, admission["id"], tid, "att-reserve", "antigravity",
                     "third-party", window, fraction, exclusive, status, now, now, "{}"))

        invalid = [
            ("zero-nonexclusive", "w-zero", 0.0, 0),
            ("null-nonexclusive", "w-null", None, 0),
            ("negative-nonexclusive", "w-negative", -0.1, 0),
            ("over-window", "w-over", 1.1, 0),
            ("invalid-exclusive-flag", "w-flag", 0.1, 2),
        ]
        for reservation_id, window, fraction, exclusive in invalid:
            with self.subTest(reservation_id=reservation_id):
                with self.assertRaises(sqlite3.IntegrityError):
                    insert(reservation_id, window, fraction, exclusive)
        insert("exclusive-unbounded", "w-exclusive", None, 1)
        insert("superseded", "w-superseded", 0.1, 0, status="superseded")
        count = self.db.execute("SELECT COUNT(*) c FROM capacity_reservations").fetchone()["c"]
        self.assertEqual(count, 2)

    def test_failover_lineage_rejects_duplicate_exhausted_attempt_and_self_replacement(self):
        repo = TS.resolve_repo(self.db, self.tmp)
        tid = TS.create_task(self.db, repo, "fail over review")
        for attempt in ("att-exhausted", "att-replacement"):
            TS.record_attempt(self.db, tid, attempt, "review", "review",
                              "antigravity", "claude-opus-5-5")
        now = time.time()

        def insert(row_id, exhausted, replacement, index):
            with self.db:
                self.db.execute("""INSERT INTO failover_lineage
                    (id, task_id, phase, role, exhausted_attempt_id, replacement_attempt_id,
                     failover_index, status, evidence, created_ts, updated_ts)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (row_id, tid, "review", "review", exhausted, replacement, index,
                     "pending", "{}", now, now))

        insert("fo-1", "att-exhausted", None, 1)
        with self.assertRaises(sqlite3.IntegrityError):
            insert("fo-duplicate", "att-exhausted", "att-replacement", 2)
        with self.assertRaises(sqlite3.IntegrityError):
            insert("fo-self", "att-replacement", "att-replacement", 2)
        count = self.db.execute("SELECT COUNT(*) c FROM failover_lineage").fetchone()["c"]
        self.assertEqual(count, 1)

    def test_upgrade_from_v1_preserves_in_flight_task_state(self):
        self.db.close()
        legacy_root = tempfile.mkdtemp()
        write_v1_database(legacy_root)
        os.environ["SUBR_HOME"] = legacy_root
        self.db = TS.connect()
        version = self.db.execute(
            "SELECT value FROM meta WHERE key='schema_version'").fetchone()["value"]
        self.assertEqual(int(version), TS.SCHEMA_VERSION)
        task = TS.get_task(self.db, "task-live")
        self.assertEqual(task["state"], "implementing")
        self.assertEqual(task["phase"], "implement")
        self.assertEqual(task["owner"], "devin")
        self.assertEqual(task["version"], 4)
        self.assertEqual(task["corrections_total"], 2)
        self.assertEqual(task["failure_counts"], {"tests:test_x": 1})
        attempt = self.db.execute("SELECT * FROM attempts WHERE id='att-live'").fetchone()
        self.assertEqual(attempt["status"], "dispatched")
        self.assertEqual(json.loads(attempt["evidence"])["artifact"], "/tmp/result.json")
        event_count = self.db.execute(
            "SELECT COUNT(*) c FROM events WHERE task_id='task-live'").fetchone()["c"]
        self.assertEqual(event_count, 1)
        new_version = TS.transition(self.db, "task-live", 4, "coordinator", "migration-check",
                                    state="implementing")
        self.assertEqual(new_version, 5)
        self.db.close()
        self.db = TS.connect()
        version = self.db.execute(
            "SELECT value FROM meta WHERE key='schema_version'").fetchone()["value"]
        self.assertEqual(int(version), TS.SCHEMA_VERSION)
        for table in ("capacity_admissions", "capacity_reservations",
                      "quota_observations", "failover_lineage"):
            self.assertIn(table, self.table_names())

    def test_interrupted_capacity_migration_rolls_back_and_can_retry(self):
        self.db.close()
        legacy_root = tempfile.mkdtemp()
        write_v1_database(legacy_root)
        os.environ["SUBR_HOME"] = legacy_root
        original = TS.MIGRATIONS[2]

        def interrupted(db):
            db.execute("CREATE TABLE capacity_admissions (id TEXT PRIMARY KEY)")
            raise RuntimeError("simulated migration crash")

        TS.MIGRATIONS[2] = interrupted
        try:
            with self.assertRaisesRegex(RuntimeError, "simulated migration crash"):
                TS.connect()
        finally:
            TS.MIGRATIONS[2] = original

        raw = sqlite3.connect(TS.db_path())
        try:
            version = raw.execute(
                "SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]
            self.assertEqual(version, "1")
            partial = raw.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='capacity_admissions'"
            ).fetchone()
            self.assertIsNone(partial)
        finally:
            raw.close()

        self.db = TS.connect()
        version = self.db.execute(
            "SELECT value FROM meta WHERE key='schema_version'").fetchone()["value"]
        self.assertEqual(int(version), TS.SCHEMA_VERSION)
        self.assertIn("capacity_admissions", self.table_names())
        self.assertEqual(TS.get_task(self.db, "task-live")["state"], "implementing")

    def test_interrupted_fresh_schema_creation_rolls_back_and_can_retry(self):
        self.db.close()
        fresh_root = tempfile.mkdtemp()
        os.environ["SUBR_HOME"] = fresh_root
        original = TS.create_schema_v1

        def interrupted(db):
            db.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
            raise RuntimeError("simulated fresh-schema crash")

        TS.create_schema_v1 = interrupted
        try:
            with self.assertRaisesRegex(RuntimeError, "simulated fresh-schema crash"):
                TS.connect()
        finally:
            TS.create_schema_v1 = original

        raw = sqlite3.connect(TS.db_path())
        try:
            partial = raw.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='meta'").fetchone()
            self.assertIsNone(partial)
        finally:
            raw.close()

        self.db = TS.connect()
        version = self.db.execute(
            "SELECT value FROM meta WHERE key='schema_version'").fetchone()["value"]
        self.assertEqual(int(version), TS.SCHEMA_VERSION)

    def test_concurrent_fresh_connects_do_not_replay_schema_creation(self):
        self.db.close()
        fresh_root = tempfile.mkdtemp()
        os.environ["SUBR_HOME"] = fresh_root
        original = TS.create_schema_v1

        def slow_create(db):
            time.sleep(0.2)
            original(db)

        TS.create_schema_v1 = slow_create
        try:
            errors = self.connect_concurrently()
        finally:
            TS.create_schema_v1 = original
        self.assertFalse(errors, [str(exc) for exc in errors])
        self.db = TS.connect()
        version = self.db.execute(
            "SELECT value FROM meta WHERE key='schema_version'").fetchone()["value"]
        self.assertEqual(int(version), TS.SCHEMA_VERSION)

    def test_concurrent_v1_upgrades_do_not_replay_capacity_migration(self):
        self.db.close()
        legacy_root = tempfile.mkdtemp()
        write_v1_database(legacy_root)
        os.environ["SUBR_HOME"] = legacy_root
        original = TS.MIGRATIONS[2]

        def slow_migration(db):
            time.sleep(0.2)
            original(db)

        TS.MIGRATIONS[2] = slow_migration
        try:
            errors = self.connect_concurrently()
        finally:
            TS.MIGRATIONS[2] = original
        self.assertFalse(errors, [str(exc) for exc in errors])
        self.db = TS.connect()
        version = self.db.execute(
            "SELECT value FROM meta WHERE key='schema_version'").fetchone()["value"]
        self.assertEqual(int(version), TS.SCHEMA_VERSION)
        self.assertEqual(TS.get_task(self.db, "task-live")["state"], "implementing")


def valid_admission(task_id, attempt_id):
    return {
        "id": "adm-test-1",
        "lineage_id": "adl-test-1",
        "version": 1,
        "task_id": task_id,
        "attempt_id": attempt_id,
        "role": "review",
        "agent": "antigravity",
        "model": "claude-opus-5-5",
        "family": "anthropic",
        "integration": "antigravity",
        "quota_group": "third-party",
        "windows": {
            "5h": {"remaining_fraction": 0.4, "reset_ts": time.time() + 3600},
            "weekly": {"remaining_fraction": 0.8, "reset_ts": None},
        },
        "probe_ts": time.time(),
        "cost_estimate": {
            "instruction_tokens": 1200,
            "context_tokens": 300,
            "diff_tokens": 200,
            "output_reserve_tokens": 4096,
            "cost_class": "small",
            "quota_conversion": "unknown",
            "estimated_quota_fractions": {"5h": 0.1, "weekly": 0.02},
            "weights": {"input_token": 1.0, "output_token": 1.0},
        },
        "alternatives": [{
            "agent": "antigravity",
            "model": "gemini-4-neon",
            "family": "google",
            "integration": "antigravity",
            "quota_group": "gemini",
            "rejected_reason": "lower conservation priority",
        }],
        "blockers": [],
        "instruction_fingerprint": "a" * 64,
        "status": "final",
    }


class TestCapacityAdmission(CapacityCase):
    def setUp(self):
        super().setUp()
        self.repo = TS.resolve_repo(self.db, self.tmp)
        self.tid = TS.create_task(self.db, self.repo, "review implementation")
        TS.record_attempt(self.db, self.tid, "att-review", "review", "review",
                          "antigravity", "claude-opus-5-5")

    def admission_count(self):
        return self.db.execute("SELECT COUNT(*) c FROM capacity_admissions").fetchone()["c"]

    def test_valid_final_admission_persists_and_roundtrips(self):
        record = valid_admission(self.tid, "att-review")
        CAP.record_admission(self.db, record)
        stored = CAP.get_admission(self.db, record["id"])
        self.assertIsNotNone(stored)
        self.assertEqual(stored["lineage_id"], record["lineage_id"])
        self.assertEqual(stored["windows"]["5h"]["remaining_fraction"], 0.4)
        self.assertEqual(stored["cost_estimate"]["quota_conversion"], "unknown")
        self.assertEqual(stored["alternatives"][0]["model"], "gemini-4-neon")
        self.assertEqual(stored["status"], "final")

    def test_malformed_records_fail_closed(self):
        cases = []

        def add(name, mutate):
            record = valid_admission(self.tid, "att-review")
            mutate(record)
            cases.append((name, record))

        add("missing identity", lambda r: r.pop("id"))
        add("version below one", lambda r: r.update(version=0))
        add("empty windows", lambda r: r.update(windows={}))
        add("fraction above one", lambda r: r["windows"]["5h"].update(remaining_fraction=1.1))
        add("huge integer fraction", lambda r: r["windows"]["5h"].update(remaining_fraction=10**400))
        add("negative probe timestamp", lambda r: r.update(probe_ts=-1))
        add("negative instruction tokens", lambda r: r["cost_estimate"].update(instruction_tokens=-1))
        add("unknown conversion above cap", lambda r: r["cost_estimate"].update(
            estimated_quota_fractions={"5h": 0.26, "weekly": 0.02}))
        add("known conversion without fraction", lambda r: r["cost_estimate"].update(
            quota_conversion="known", estimated_quota_fractions={"5h": None, "weekly": 0.02}))
        add("fraction missing admitted window", lambda r: r["cost_estimate"].update(
            estimated_quota_fractions={"5h": 0.1}))
        add("fraction for unadmitted window", lambda r: r["cost_estimate"].update(
            estimated_quota_fractions={"5h": 0.1, "weekly": 0.02, "monthly": 0.01}))
        add("bad fingerprint", lambda r: r.update(instruction_fingerprint="not-a-sha256"))
        add("non-serializable window evidence", lambda r: r["windows"]["5h"].update(extra=object()))
        add("nan nested window evidence", lambda r: r["windows"]["5h"].update(extra=float("nan")))
        add("non-string nested window key", lambda r: r["windows"]["5h"].update({1: "bad"}))
        add("non-string blocker", lambda r: r.update(blockers=[{"reason": "bad"}]))
        add("final admission with blocker", lambda r: r.update(blockers=["5h exhausted"]))
        add("rejected admission without blocker", lambda r: r.update(status="rejected"))
        add("alternative missing reason", lambda r: r["alternatives"][0].pop("rejected_reason"))
        add("alternative null agent", lambda r: r["alternatives"][0].update(agent=None))
        add("unknown top-level key", lambda r: r.update(unexpected=True))
        add("non-string top-level key", lambda r: r.update({1: True}))
        add("bad status", lambda r: r.update(status="launched"))

        for name, record in cases:
            with self.subTest(name):
                with self.assertRaises(CAP.CapacityValidationError):
                    CAP.record_admission(self.db, record)
        self.assertEqual(self.admission_count(), 0)

    def test_known_conversion_may_exceed_one_window_without_being_malformed(self):
        record = valid_admission(self.tid, "att-review")
        fractions = {"5h": 1.4, "weekly": 0.3}
        record["cost_estimate"].update(quota_conversion="known",
                                       estimated_quota_fractions=fractions)
        CAP.record_admission(self.db, record)
        stored = CAP.get_admission(self.db, record["id"])
        self.assertEqual(stored["cost_estimate"]["estimated_quota_fractions"], fractions)

    def test_unknown_conversion_may_leave_windows_unbounded_for_group_exclusive_handling(self):
        record = valid_admission(self.tid, "att-review")
        fractions = {"5h": None, "weekly": None}
        record["cost_estimate"]["estimated_quota_fractions"] = fractions
        CAP.record_admission(self.db, record)
        stored = CAP.get_admission(self.db, record["id"])
        self.assertEqual(stored["cost_estimate"]["estimated_quota_fractions"], fractions)

    def test_alternatives_may_record_unmapped_family_or_group_as_null(self):
        record = valid_admission(self.tid, "att-review")
        record["alternatives"][0].update(family=None, quota_group=None,
                                         rejected_reason="model has no resolvable quota group")
        CAP.record_admission(self.db, record)
        stored = CAP.get_admission(self.db, record["id"])
        self.assertIsNone(stored["alternatives"][0]["family"])
        self.assertIsNone(stored["alternatives"][0]["quota_group"])

    def test_unbound_and_mismatched_records_fail_closed(self):
        cases = []
        for name, patch in (
            ("unknown task", {"task_id": "task-missing"}),
            ("unknown attempt", {"attempt_id": "att-missing"}),
            ("role mismatch", {"role": "implement"}),
            ("agent mismatch", {"agent": "devin"}),
            ("model mismatch", {"model": "gemini-4-neon"}),
        ):
            record = valid_admission(self.tid, "att-review")
            record.update(patch)
            cases.append((name, record))

        other_task = TS.create_task(self.db, self.repo, "other task")
        record = valid_admission(self.tid, "att-review")
        record["task_id"] = other_task
        cases.append(("attempt belongs to another task", record))

        for name, record in cases:
            with self.subTest(name):
                with self.assertRaises(CAP.CapacityValidationError):
                    CAP.record_admission(self.db, record)
        self.assertEqual(self.admission_count(), 0)

    def test_duplicate_lineage_version_fails_closed(self):
        record = valid_admission(self.tid, "att-review")
        CAP.record_admission(self.db, record)
        duplicate = copy.deepcopy(record)
        duplicate["id"] = "adm-test-2"
        with self.assertRaises(CAP.CapacityValidationError):
            CAP.record_admission(self.db, duplicate)
        self.assertEqual(self.admission_count(), 1)

    def test_record_admission_preserves_outer_transaction_ownership(self):
        record = valid_admission(self.tid, "att-review")
        self.db.execute("BEGIN IMMEDIATE")
        CAP.record_admission(self.db, record)
        self.assertTrue(self.db.in_transaction)
        self.db.rollback()
        self.assertEqual(self.admission_count(), 0)
        CAP.record_admission(self.db, record)
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(self.admission_count(), 1)

    def test_single_final_admission_and_deferred_supersession_fk_are_enforced(self):
        record = valid_admission(self.tid, "att-review")
        CAP.record_admission(self.db, record)
        second = copy.deepcopy(record)
        second.update(id="adm-test-2", version=2)
        with self.assertRaises(CAP.CapacityValidationError):
            CAP.record_admission(self.db, second)
        self.assertEqual(self.admission_count(), 1)

        with self.assertRaises(sqlite3.IntegrityError):
            with self.db:
                self.db.execute("UPDATE capacity_admissions SET superseded_by=? WHERE id=?",
                                (record["id"], record["id"]))
        with self.assertRaises(sqlite3.IntegrityError):
            with self.db:
                self.db.execute(
                    "UPDATE capacity_admissions SET status='superseded', superseded_by=? WHERE id=?",
                    ("adm-missing", record["id"]))

        with self.db:
            self.db.execute(
                "UPDATE capacity_admissions SET status='superseded', superseded_by=? WHERE id=?",
                (second["id"], record["id"]))
            CAP.record_admission(self.db, second)
        rows = CAP.admissions_for_attempt(self.db, "att-review")
        self.assertEqual([row["status"] for row in rows], ["superseded", "final"])
        self.assertEqual(rows[0]["superseded_by"], second["id"])


class TestCapacityPolicy(unittest.TestCase):
    def load(self, capacity=None):
        orch = {} if capacity is None else {"capacity": capacity}
        return P.load_policy({"orchestration": orch})

    def test_missing_capacity_configuration_uses_safe_defaults(self):
        cap = self.load()["capacity"]
        self.assertEqual(cap["quota_freshness_seconds"], 30)
        self.assertEqual(cap["probe_timeout_seconds"], 10)
        self.assertEqual(cap["failover_count"], 1)
        self.assertEqual(cap["artifact_settling_grace_seconds"], 30)
        self.assertEqual(cap["unknown_conversion_fractions"], {})
        self.assertEqual(cap["cost_weights"]["input_token"], 1.0)
        self.assertTrue(cap["review_conservation"]["allow_focused_delta"])
        self.assertTrue(cap["review_conservation"]["allow_lower_cost_independent"])
        self.assertTrue(cap["review_conservation"]["require_exact_coverage_for_reduction"])
        self.assertEqual(P.validate_policy(self.load()), [])

    def test_partial_configuration_keeps_missing_defaults(self):
        pol = self.load({"quota_freshness_seconds": 0, "failover_count": 0})
        cap = pol["capacity"]
        self.assertEqual(cap["quota_freshness_seconds"], 0)
        self.assertEqual(cap["failover_count"], 0)
        self.assertEqual(cap["probe_timeout_seconds"], 10)
        self.assertEqual(cap["artifact_settling_grace_seconds"], 30)
        self.assertEqual(P.validate_policy(pol), [])

    def test_unknown_conversion_fraction_mapping_is_copied(self):
        raw = {"5h": 0.1}
        pol = self.load({"unknown_conversion_fractions": raw})
        pol["capacity"]["unknown_conversion_fractions"]["5h"] = 0.2
        self.assertEqual(raw["5h"], 0.1)

    def test_out_of_range_scalar_values_fail_validation(self):
        cases = [
            ("quota_freshness_seconds", -1), ("quota_freshness_seconds", 121),
            ("quota_freshness_seconds", 10**400), ("quota_freshness_seconds", True),
            ("probe_timeout_seconds", 0), ("probe_timeout_seconds", 31),
            ("failover_count", -1), ("failover_count", 4), ("failover_count", 1.5),
            ("artifact_settling_grace_seconds", 0), ("artifact_settling_grace_seconds", 301),
        ]
        for key, value in cases:
            with self.subTest(key=key, value=value):
                pol = self.load({key: value})
                problems = P.validate_policy(pol)
                self.assertTrue(any(key in p for p in problems), problems)

    def test_unknown_conversion_fractions_are_bounded(self):
        for value in ({"5h": 0.26}, {"5h": 0}, {"5h": "0.1"}, {"": 0.1}, 0.1):
            with self.subTest(value=value):
                pol = self.load({"unknown_conversion_fractions": value})
                problems = P.validate_policy(pol)
                self.assertTrue(any("unknown_conversion" in p for p in problems), problems)
        pol = self.load({"unknown_conversion_fractions": {"5h": 0.25, "weekly": 0.05}})
        self.assertEqual(P.validate_policy(pol), [])

    def test_cost_weights_must_be_nonnegative_numbers(self):
        for value in ({"input_token": -1}, {"input_token": "1"}, [], {"": 1.0}):
            with self.subTest(value=value):
                pol = self.load({"cost_weights": value})
                problems = P.validate_policy(pol)
                self.assertTrue(any("cost_weights" in p for p in problems), problems)
        pol = self.load({"cost_weights": {"input_token": 2.0, "provider:antigravity": 1.5}})
        self.assertEqual(P.validate_policy(pol), [])

    def test_review_conservation_defaults_to_full_review_and_validates_types(self):
        for value in (
            {"allow_focused_delta": "yes"},
            {"allow_lower_cost_independent": 1},
            {"require_exact_coverage_for_reduction": False},
            "focused",
        ):
            with self.subTest(value=value):
                pol = self.load({"review_conservation": value})
                problems = P.validate_policy(pol)
                self.assertTrue(any("review_conservation" in p for p in problems), problems)
        pol = self.load({"review_conservation": {
            "allow_focused_delta": True, "allow_lower_cost_independent": True,
            "require_exact_coverage_for_reduction": True}})
        self.assertEqual(P.validate_policy(pol), [])

    def test_invalid_capacity_container_and_unknown_keys_fail_validation(self):
        for value in ([], "capacity"):
            with self.subTest(value=value):
                pol = self.load(value)
                problems = P.validate_policy(pol)
                self.assertTrue(any("capacity" in p for p in problems), problems)
        pol = self.load({"freshness": 30})
        problems = P.validate_policy(pol)
        self.assertTrue(any("unknown capacity key" in p for p in problems), problems)


if __name__ == "__main__":
    unittest.main()
