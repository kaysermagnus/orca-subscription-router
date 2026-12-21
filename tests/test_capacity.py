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


class TestCapacityCostAndProbe(unittest.TestCase):
    def cap_policy(self, capacity=None):
        return P.load_policy({"orchestration": {"capacity": capacity or {}}})["capacity"]

    def test_cost_policy_defaults_and_nested_conversion_validation(self):
        cap = self.cap_policy()
        self.assertEqual(cap["output_reserve_tokens"], 4096)
        self.assertEqual(cap["cost_class_thresholds"], {"medium": 20000, "large": 80000})
        self.assertEqual(cap["quota_conversion_units_per_window"], {})
        pol = P.load_policy({"orchestration": {"capacity": cap}})
        self.assertEqual(P.validate_policy(pol), [])

    def test_cost_policy_rejects_invalid_thresholds_reserve_and_conversion(self):
        cases = [
            {"output_reserve_tokens": 0},
            {"output_reserve_tokens": 40000},
            {"output_reserve_tokens": True},
            {"cost_class_thresholds": {"medium": 0}},
            {"cost_class_thresholds": {"medium": 80000, "large": 20000}},
            {"cost_class_thresholds": {"medium": 1.5}},
            {"cost_class_thresholds": {"medium": 20000, "large": 80000, "huge": 1}},
            {"quota_conversion_units_per_window": []},
            {"quota_conversion_units_per_window": {"antigravity": []}},
            {"quota_conversion_units_per_window": {"antigravity": {"group": []}}},
            {"quota_conversion_units_per_window": {"antigravity": {"group": {"5h": 0}}}},
            {"quota_conversion_units_per_window": {"antigravity": {"group": {"5h": True}}}},
            {"quota_conversion_units_per_window": {"antigravity": {"group": {"5h": 10**400}}}},
        ]
        for capacity in cases:
            with self.subTest(capacity=capacity):
                pol = P.load_policy({"orchestration": {"capacity": capacity}})
                problems = P.validate_policy(pol)
                self.assertTrue(problems, capacity)

    def test_unknown_conversion_disclosure_and_bounded_fallback_fractions(self):
        cap = self.cap_policy({"unknown_conversion_fractions": {"5h": 0.1}})
        cost = CAP.estimate_cost("short prompt", {}, "review", cap,
                                 integration="antigravity", quota_group="Gemini Models",
                                 windows=["5h", "weekly"])
        self.assertEqual(cost["quota_conversion"], "unknown")
        self.assertEqual(cost["estimated_quota_fractions"], {"5h": 0.1, "weekly": None})
        self.assertEqual(cost["output_reserve_tokens"], 4096)
        self.assertGreater(cost["instruction_tokens"], 0)

    def test_known_conversion_uses_weighted_units_without_false_precision(self):
        cap = self.cap_policy({
            "output_reserve_tokens": 1000,
            "cost_weights": {"input_token": 2.0, "output_token": 1.0},
            "quota_conversion_units_per_window": {"antigravity": {"Gemini Models": {
                "5h": 10000, "weekly": 40000}}},
        })
        prompt = "x" * 4000  # about 1000 input tokens by the conservative estimator
        cost = CAP.estimate_cost(prompt, {}, "review", cap,
                                 integration="antigravity", quota_group="Gemini Models",
                                 windows=["5h", "weekly"])
        self.assertEqual(cost["quota_conversion"], "known")
        weighted = 2.0 * cost["instruction_tokens"] + 1000
        self.assertAlmostEqual(cost["estimated_quota_fractions"]["5h"], weighted / 10000)
        self.assertAlmostEqual(cost["estimated_quota_fractions"]["weekly"], weighted / 40000)
        self.assertIn("input_token", cost["weights"])

    def test_cost_class_thresholds_classify_large_work(self):
        cap = self.cap_policy({"cost_class_thresholds": {"medium": 100, "large": 500},
                                "output_reserve_tokens": 10})
        small = CAP.estimate_cost("short", {}, "review", cap, windows=["5h"])
        large = CAP.estimate_cost("x" * 4000, {"diff": "y" * 4000}, "review", cap,
                                  windows=["5h"])
        self.assertEqual(small["cost_class"], "small")
        self.assertEqual(large["cost_class"], "large")

    def test_probe_cache_reuses_fresh_evidence_and_reprobes_stale(self):
        cache = CAP.QuotaProbeCache()
        calls = []

        def probe(timeout):
            calls.append(timeout)
            return {"integration": "antigravity", "probe_ts": 100.0, "groups": {}, "models": {}}

        cap = self.cap_policy({"quota_freshness_seconds": 10, "probe_timeout_seconds": 3})
        first = CAP.fresh_quota_evidence("antigravity", cache, cap, probe, now=100.0)
        second = CAP.fresh_quota_evidence("antigravity", cache, cap, probe, now=109.9)
        self.assertIs(first, second)
        self.assertEqual(calls, [3])
        third = CAP.fresh_quota_evidence("antigravity", cache, cap, probe, now=110.1)
        self.assertIsNot(third, first)
        self.assertEqual(calls, [3, 3])

    def test_probe_failure_is_not_cached_and_invalidation_forces_reprobe(self):
        cache = CAP.QuotaProbeCache()
        calls = []

        def failing(timeout):
            calls.append("fail")
            raise CAP.QuotaProbeError("timed out")

        cap = self.cap_policy()
        with self.assertRaises(CAP.QuotaProbeError):
            CAP.fresh_quota_evidence("antigravity", cache, cap, failing, now=100.0)
        self.assertIsNone(cache.get("antigravity", 100.0, 30))

        def healthy(timeout):
            calls.append("ok")
            return {"integration": "antigravity", "probe_ts": 101.0, "groups": {}, "models": {}}

        CAP.fresh_quota_evidence("antigravity", cache, cap, healthy, now=101.0)
        cache.invalidate("antigravity")
        CAP.fresh_quota_evidence("antigravity", cache, cap, healthy, now=102.0)
        self.assertEqual(calls, ["fail", "ok", "ok"])

    def test_antigravity_probe_normalizes_exact_shared_groups(self):
        catalog_models = [
            {"id": "gemini-4-neon", "label": "Gemini Neon"},
            {"id": "claude-opus-5-5", "label": "Claude Opus 5.5"},
        ]
        usage_groups = [
            {"name": "Gemini Models", "description": "Models within this group: Gemini Neon",
             "buckets": [
                 {"window": "weekly", "remaining_fraction": 0.8},
                 {"window": "5h", "remaining_fraction": 0.6}]},
            {"name": "Claude and GPT models", "description": "Models within this group: Claude Opus 5.5",
             "buckets": [
                 {"window": "weekly", "remaining_fraction": 0.4},
                 {"window": "5h", "remaining_fraction": 0.2}]},
        ]
        payloads = iter([
            {"result": {"agent": "antigravity", "models": catalog_models}},
            {"command": {"data": {"groups": usage_groups}}},
        ])
        evidence = CAP.probe_antigravity_quota(timeout=2, probe_fn=lambda *args, timeout=12: next(payloads))
        self.assertEqual(evidence["integration"], "antigravity")
        self.assertEqual(evidence["models"]["claude-opus-5-5"], "Claude and GPT models")
        self.assertEqual(evidence["models"]["gemini-4-neon"], "Gemini Models")
        self.assertGreater(evidence["probe_ts"], 0)


class TestReservationPrimitives(CapacityCase):
    def setUp(self):
        super().setUp()
        self.repo = TS.resolve_repo(self.db, self.tmp)
        self.task_id = TS.create_task(self.db, self.repo, "capacity reservation")
        TS.record_attempt(self.db, self.task_id, "att-base", "review", "review",
                          "antigravity", "claude-opus-5-5")

    def admission(self, admission_id="adm-final", version=1, attempt="att-base",
                  fractions=None, status="final", remaining=None):
        record = copy.deepcopy(valid_admission(self.task_id, attempt))
        record["id"] = admission_id
        record["lineage_id"] = "adl-" + admission_id
        record["version"] = version
        record["status"] = status
        if fractions is not None:
            for window, fraction in fractions.items():
                record["cost_estimate"]["estimated_quota_fractions"][window] = fraction
        if remaining is not None:
            for window, fraction in remaining.items():
                record["windows"][window]["remaining_fraction"] = fraction
        return record

    def reservation_rows(self, attempt="att-base"):
        rows = self.db.execute("""SELECT * FROM capacity_reservations
                                  WHERE attempt_id=? ORDER BY window""", (attempt,)).fetchall()
        return [dict(row) for row in rows]

    def test_finalize_creates_bounded_reservations_and_supersedes_provisional(self):
        provisional = self.admission("adm-prov", version=1, status="provisional")
        CAP.record_admission(self.db, provisional)
        final = self.admission("adm-final", version=2)
        final["lineage_id"] = provisional["lineage_id"]
        CAP.finalize_admission(self.db, final, supersedes=provisional["id"])

        old = CAP.get_admission(self.db, provisional["id"])
        self.assertEqual(old["status"], "superseded")
        self.assertEqual(old["superseded_by"], final["id"])
        rows = self.reservation_rows()
        self.assertEqual([row["window"] for row in rows], ["5h", "weekly"])
        self.assertEqual([row["status"] for row in rows], ["active", "active"])
        self.assertEqual(rows[0]["reserved_fraction"], 0.1)
        self.assertEqual(rows[1]["reserved_fraction"], 0.02)
        self.assertEqual([row["exclusive"] for row in rows], [0, 0])

    def test_final_admission_refuses_insufficient_headroom_atomically(self):
        record = self.admission(remaining={"5h": 0.05, "weekly": 0.8})
        with self.assertRaises(CAP.CapacityAdmissionRejected) as raised:
            CAP.finalize_admission(self.db, record)
        self.assertTrue(any("insufficient" in b for b in raised.exception.blockers))
        self.assertIsNone(CAP.get_admission(self.db, record["id"]))
        self.assertEqual(self.reservation_rows(), [])

    def test_exhausted_window_rejected_even_when_conversion_unknown(self):
        """Regression: unknown-conversion admissions must fail closed on
        exhausted or unusable windows instead of skipping the fit check."""
        record = self.admission(fractions={"5h": None, "weekly": None},
                                remaining={"5h": 0.0, "weekly": 0.8})
        with self.assertRaises(CAP.CapacityAdmissionRejected) as raised:
            CAP.finalize_admission(self.db, record)
        self.assertTrue(any("no usable provider headroom" in b for b in raised.exception.blockers))
        self.assertIsNone(CAP.get_admission(self.db, record["id"]))
        self.assertEqual(self.reservation_rows(), [])

    def test_finalize_eligibility_enforced_inside_transaction(self):
        """Regression: the eligibility callback runs inside the write
        transaction; its blockers reject atomically and its writes commit
        atomically with the admission."""
        rejected = self.admission("adm-ineligible")
        calls = []
        def blocking_eligibility(headroom):
            calls.append(headroom)
            return ["fresh band policy denies this work"]
        with self.assertRaises(CAP.CapacityAdmissionRejected) as raised:
            CAP.finalize_admission(self.db, rejected, eligibility=blocking_eligibility)
        self.assertIn("fresh band policy denies this work", raised.exception.blockers)
        self.assertEqual(len(calls), 1)
        self.assertIsNone(CAP.get_admission(self.db, rejected["id"]))
        self.assertEqual(self.reservation_rows(), [])

        accepted = self.admission("adm-eligible")
        def consuming_eligibility(headroom):
            self.db.execute(
                "INSERT INTO events (task_id, ts, kind, actor, data) VALUES (?,?,?,?,?)",
                (self.task_id, 1.0, "capacity-approval-consumed", "coordinator",
                 '{"approval_event": 7}'))
            return []
        CAP.finalize_admission(self.db, accepted, eligibility=consuming_eligibility)
        self.assertIsNotNone(CAP.get_admission(self.db, accepted["id"]))
        event = self.db.execute(
            "SELECT kind FROM events WHERE task_id=? AND kind='capacity-approval-consumed'",
            (self.task_id,)).fetchone()
        self.assertIsNotNone(event)

        # A rejected finalization must roll back eligibility side effects in the
        # same transaction: no consumption without the admission it authorizes.
        rolled_back = self.admission("adm-rollback")
        def writing_then_blocking_eligibility(headroom):
            self.db.execute(
                "INSERT INTO events (task_id, ts, kind, actor, data) VALUES (?,?,?,?,?)",
                (self.task_id, 2.0, "capacity-approval-consumed", "coordinator",
                 '{"approval_event": 8}'))
            return ["denied after writing"]
        with self.assertRaises(CAP.CapacityAdmissionRejected):
            CAP.finalize_admission(self.db, rolled_back,
                                   eligibility=writing_then_blocking_eligibility)
        self.assertIsNone(CAP.get_admission(self.db, rolled_back["id"]))
        phantom = self.db.execute(
            "SELECT data FROM events WHERE task_id=? AND kind='capacity-approval-consumed'",
            (self.task_id,)).fetchall()
        self.assertEqual([json.loads(row["data"])["approval_event"] for row in phantom], [7])

    def test_lineage_version_must_be_the_next_version(self):
        provisional = self.admission("adm-skipped", version=1, status="provisional")
        CAP.record_admission(self.db, provisional)
        jumped = self.admission("adm-jumped", version=3)
        jumped["lineage_id"] = provisional["lineage_id"]
        with self.assertRaises(CAP.CapacityValidationError):
            CAP.finalize_admission(self.db, jumped, supersedes=provisional["id"])
        self.assertIsNone(CAP.get_admission(self.db, jumped["id"]))

    def test_concurrent_same_group_admissions_charge_the_first_reservation(self):
        TS.record_attempt(self.db, self.task_id, "att-second", "review", "review",
                          "antigravity", "gpt-5.5")
        first = self.admission("adm-concurrent-1", attempt="att-base",
                               fractions={"5h": 0.1, "weekly": 0.02},
                               remaining={"5h": 0.12, "weekly": 0.8})
        second = self.admission("adm-concurrent-2", attempt="att-second",
                                fractions={"5h": 0.1, "weekly": 0.02},
                                remaining={"5h": 0.12, "weekly": 0.8})
        second["model"] = "gpt-5.5"
        results, errors = [], []
        barrier = threading.Barrier(3)

        def worker(record):
            db = TS.connect()
            try:
                barrier.wait(timeout=5)
                CAP.finalize_admission(db, record)
                results.append(record["id"])
            except CAP.CapacityAdmissionRejected as exc:
                errors.append(exc)
            finally:
                db.close()

        threads = [threading.Thread(target=worker, args=(record,))
                   for record in (first, second)]
        for thread in threads:
            thread.start()
        barrier.wait(timeout=5)
        for thread in threads:
            thread.join(timeout=10)
        self.assertEqual(len(results), 1)
        self.assertEqual(len(errors), 1)
        self.assertTrue(any("insufficient" in b for b in errors[0].blockers))
        count = self.db.execute("SELECT COUNT(*) c FROM capacity_reservations").fetchone()["c"]
        self.assertEqual(count, 2)

    def test_release_requires_proven_zero_usage_and_is_exactly_once(self):
        CAP.finalize_admission(self.db, self.admission())
        outcome = CAP.reconcile_attempt_reservations(
            self.db, "att-base", terminal=False, now=100.0)
        self.assertEqual(outcome["status"], "deferred")
        self.assertEqual({row["status"] for row in self.reservation_rows()}, {"active"})

        outcome = CAP.reconcile_attempt_reservations(
            self.db, "att-base", terminal=True, zero_usage=True, proof=None, now=100.0)
        self.assertEqual(outcome["status"], "deferred")
        self.assertEqual({row["status"] for row in self.reservation_rows()}, {"active"})

        with self.assertRaises(CAP.CapacityReservationError):
            CAP.reconcile_attempt_reservations(
                self.db, "att-base", terminal=True, zero_usage=True, proof={},
                terminal_ts=101.0, now=102.0)
        self.assertEqual({row["status"] for row in self.reservation_rows()}, {"active"})

        proof = {"kind": "verified-pre-effect-launch-refusal"}
        first = CAP.reconcile_attempt_reservations(
            self.db, "att-base", terminal=True, zero_usage=True, proof=proof,
            terminal_ts=101.0, now=102.0)
        self.assertEqual(first["status"], "released")
        before = self.reservation_rows()
        second = CAP.reconcile_attempt_reservations(
            self.db, "att-base", terminal=True, zero_usage=True, proof=proof,
            terminal_ts=101.0, now=200.0)
        after = self.reservation_rows()
        self.assertEqual(second["status"], "already-terminal")
        self.assertEqual(after, before)
        self.assertEqual({row["status"] for row in after}, {"released"})

    def test_consumed_terminal_reconciles_once_and_invalidates_probe_cache(self):
        CAP.finalize_admission(self.db, self.admission())
        cache = CAP.QuotaProbeCache()
        cache.store("antigravity", {"integration": "antigravity", "probe_ts": 99.0,
                                    "groups": {}, "models": {}}, now=99.0)
        first = CAP.reconcile_attempt_reservations(
            self.db, "att-base", terminal=True, zero_usage=False,
            terminal_ts=200.0, now=201.0, probe_cache=cache)
        self.assertEqual(first["status"], "reconciled")
        self.assertIsNone(cache.get("antigravity", 202.0, 30))
        before = self.reservation_rows()
        second = CAP.reconcile_attempt_reservations(
            self.db, "att-base", terminal=True, zero_usage=False,
            terminal_ts=200.0, now=300.0, probe_cache=cache)
        self.assertEqual(second["status"], "already-terminal")
        self.assertEqual(self.reservation_rows(), before)

    def test_terminal_usage_fractions_supersede_conservative_estimates_once(self):
        CAP.finalize_admission(self.db, self.admission())
        outcome = CAP.reconcile_attempt_reservations(
            self.db, "att-base", terminal=True, zero_usage=False,
            usage_fractions={"5h": 0.03, "weekly": 0.01},
            terminal_ts=200.0, now=201.0)
        self.assertEqual(outcome["status"], "reconciled")
        rows = {row["window"]: row for row in self.reservation_rows()}
        self.assertEqual(rows["5h"]["reserved_fraction"], 0.03)
        self.assertEqual(rows["weekly"]["reserved_fraction"], 0.01)
        evidence = json.loads(rows["5h"]["evidence"])
        self.assertEqual(evidence["original_estimated_fraction"], 0.1)
        self.assertEqual(evidence["terminal_usage_fraction"], 0.03)
        before = self.reservation_rows()
        CAP.reconcile_attempt_reservations(
            self.db, "att-base", terminal=True, zero_usage=False,
            usage_fractions={"5h": 0.2, "weekly": 0.2},
            terminal_ts=200.0, now=202.0)
        self.assertEqual(self.reservation_rows(), before)

    def test_conflicting_terminal_rewrite_never_rewrites_durable_normalization(self):
        """Regression (ws7 review round 3): with conversion rates configured the
        first terminal application normalizes fractions; a conflicting rewrite
        of the same key must flag corruption while leaving durable counters,
        conversion state and normalization exactly as first written — a
        fall-through or silent rewrite would re-normalize consumption evidence
        from fabricated counters, the fail-unsafe direction."""
        CAP.finalize_admission(self.db, self.admission())
        conversion_policy = {
            "quota_conversion_units_per_window": {
                "antigravity": {"Claude and GPT models": {"5h": 1000.0, "weekly": 10000.0}},
            },
        }
        counters = {"input_tokens": 500, "output_tokens": 10, "total_tokens": 510}
        first = CAP.record_usage_observations(
            self.db, "att-base", "antigravity", "Claude and GPT models", "conv-1",
            terminal_usage=counters, capacity_policy=conversion_policy, now=100.0)
        self.assertEqual(first.get("conversion"), "normalized",
                         "configured conversion normalizes the first application")
        self.assertIsNotNone(first.get("usage_fractions"))
        row_before = self.db.execute(
            "SELECT * FROM usage_observations WHERE id=?", (first["terminal_id"],)).fetchone()
        conflict = CAP.record_usage_observations(
            self.db, "att-base", "antigravity", "Claude and GPT models", "conv-1",
            terminal_usage={"input_tokens": 99999, "output_tokens": 99999},
            capacity_policy=conversion_policy, now=200.0)
        self.assertTrue(conflict.get("conflict"),
                        "conflicting terminal counters must flag evidence corruption")
        self.assertIsNone(conflict.get("usage_fractions"),
                          "the conflicting rewrite produces no fractions of its own")
        row_after = self.db.execute(
            "SELECT * FROM usage_observations WHERE id=?", (first["terminal_id"],)).fetchone()
        self.assertEqual(row_after["counters"], row_before["counters"],
                         "durable counters are never silently rewritten")
        self.assertEqual(row_after["conversion"], row_before["conversion"],
                         "the first application's conversion decision is immutable")
        self.assertEqual(row_after["normalized"], row_before["normalized"],
                         "durable normalization survives the conflicting rewrite exactly")
        count = self.db.execute(
            "SELECT COUNT(*) c FROM usage_observations WHERE attempt_id='att-base'").fetchone()["c"]
        self.assertEqual(count, 1, "conflicting rewrites never create shadow rows")

    def test_unknown_conversion_terminal_usage_becomes_bounded_nonexclusive_deduction(self):
        record = self.admission(fractions={"5h": None, "weekly": None},
                                remaining={"5h": 0.5, "weekly": 0.5})
        CAP.finalize_admission(self.db, record)
        self.assertEqual([row["exclusive"] for row in self.reservation_rows()], [1, 1])
        CAP.reconcile_attempt_reservations(
            self.db, "att-base", terminal=True, zero_usage=False,
            usage_fractions={"5h": 0.03, "weekly": 0.01},
            terminal_ts=200.0, now=201.0)
        rows = self.reservation_rows()
        self.assertEqual([row["exclusive"] for row in rows], [0, 0])
        self.assertEqual([row["reserved_fraction"] for row in rows], [0.03, 0.01])

        TS.record_attempt(self.db, self.task_id, "att-after-usage", "review", "review",
                          "antigravity", "gpt-5.5")
        replacement = self.admission("adm-after-usage", attempt="att-after-usage",
                                     fractions={"5h": 0.1, "weekly": 0.02},
                                     remaining={"5h": 0.5, "weekly": 0.5})
        replacement["model"] = "gpt-5.5"
        CAP.finalize_admission(self.db, replacement)
        self.assertEqual(len(self.reservation_rows("att-after-usage")), 2)

    def test_malformed_terminal_usage_fails_closed_without_partial_reconciliation(self):
        CAP.finalize_admission(self.db, self.admission())
        with self.assertRaises(CAP.CapacityReservationError):
            CAP.reconcile_attempt_reservations(
                self.db, "att-base", terminal=True, zero_usage=False,
                usage_fractions={"5h": 1.2, "weekly": 0.01},
                terminal_ts=200.0, now=201.0)
        rows = self.reservation_rows()
        self.assertEqual({row["status"] for row in rows}, {"active"})
        self.assertEqual([row["reserved_fraction"] for row in rows], [0.1, 0.02])

    def test_post_termination_probe_supersedes_deduction_once_pretermination_does_not(self):
        CAP.finalize_admission(self.db, self.admission())
        CAP.reconcile_attempt_reservations(
            self.db, "att-base", terminal=True, zero_usage=False,
            terminal_ts=200.0, now=201.0)
        windows = {"5h": {"reset_ts": 500.0}, "weekly": {"reset_ts": None}}
        changed = CAP.supersede_reconciled_by_probe(
            self.db, "antigravity", "third-party", windows, probe_ts=199.0, now=202.0)
        self.assertEqual(changed, 0)
        self.assertEqual({row["status"] for row in self.reservation_rows()}, {"reconciled"})
        changed = CAP.supersede_reconciled_by_probe(
            self.db, "antigravity", "third-party", windows, probe_ts=201.0, now=202.0)
        self.assertEqual(changed, 2)
        self.assertEqual({row["status"] for row in self.reservation_rows()}, {"superseded"})
        before = self.reservation_rows()
        changed = CAP.supersede_reconciled_by_probe(
            self.db, "antigravity", "third-party", windows, probe_ts=202.0, now=203.0)
        self.assertEqual(changed, 0)
        self.assertEqual(self.reservation_rows(), before)

    def test_reset_probe_supersedes_reconciled_deduction(self):
        CAP.finalize_admission(self.db, self.admission())
        CAP.reconcile_attempt_reservations(
            self.db, "att-base", terminal=True, zero_usage=False,
            terminal_ts=200.0, now=201.0)
        windows = {"5h": {"reset_ts": 400.0}, "weekly": {"reset_ts": None}}
        changed = CAP.supersede_reconciled_by_probe(
            self.db, "antigravity", "third-party", windows, probe_ts=199.0, now=350.0)
        self.assertEqual(changed, 0)
        rows = {row["window"]: row for row in self.reservation_rows()}
        self.assertEqual(rows["5h"]["status"], "reconciled")
        # Once the reset passes, consumption terminal in the pre-reset window is
        # superseded even by a probe that pre-dates termination: the deduction
        # belonged to the ended window instance, which the reset itself proves.
        changed = CAP.supersede_reconciled_by_probe(
            self.db, "antigravity", "third-party", windows, probe_ts=199.0, now=450.0)
        self.assertEqual(changed, 1)
        rows = {row["window"]: row for row in self.reservation_rows()}
        self.assertEqual(rows["5h"]["status"], "superseded")
        self.assertEqual(rows["weekly"]["status"], "reconciled")

    def test_reset_never_supersedes_post_reset_consumption(self):
        CAP.finalize_admission(self.db, self.admission())
        CAP.reconcile_attempt_reservations(
            self.db, "att-base", terminal=True, zero_usage=False,
            terminal_ts=405.0, now=406.0)
        windows = {"5h": {"reset_ts": 400.0}, "weekly": {"reset_ts": None}}
        # Consumption terminated after the reset: the reset boundary says nothing
        # about it even after the reset passes, because it belongs to the live
        # window instance.
        changed = CAP.supersede_reconciled_by_probe(
            self.db, "antigravity", "third-party", windows, probe_ts=404.0, now=420.0)
        self.assertEqual(changed, 0)
        self.assertEqual({row["status"] for row in self.reservation_rows()}, {"reconciled"})
        # But post-termination probe evidence still supersedes it honestly.
        changed = CAP.supersede_reconciled_by_probe(
            self.db, "antigravity", "third-party", windows, probe_ts=406.0, now=420.0)
        self.assertEqual(changed, 2)
        rows = {row["window"]: row for row in self.reservation_rows()}
        self.assertEqual(rows["5h"]["status"], "superseded")
        self.assertEqual(rows["weekly"]["status"], "superseded")

    def test_unknown_conversion_null_reservation_is_group_exclusive(self):
        record = self.admission(fractions={"5h": None, "weekly": None})
        CAP.finalize_admission(self.db, record)
        rows = self.reservation_rows()
        self.assertEqual([row["reserved_fraction"] for row in rows], [None, None])
        self.assertEqual([row["exclusive"] for row in rows], [1, 1])

        TS.record_attempt(self.db, self.task_id, "att-blocked", "review", "review",
                          "antigravity", "gpt-5.5")
        blocked = self.admission("adm-blocked", attempt="att-blocked")
        blocked["model"] = "gpt-5.5"
        with self.assertRaises(CAP.CapacityAdmissionRejected) as raised:
            CAP.finalize_admission(self.db, blocked)
        self.assertTrue(any("exclusive" in b for b in raised.exception.blockers))
        self.assertIsNone(CAP.get_admission(self.db, blocked["id"]))

    def test_human_resolution_is_recorded_and_releases_exclusive_headroom(self):
        record = self.admission(fractions={"5h": None, "weekly": None})
        CAP.finalize_admission(self.db, record)
        resolved = CAP.human_resolve_attempt_reservations(
            self.db, "att-base", actor="operator", resolution="release-zero-usage",
            note="provider console proves no session usage", now=300.0)
        self.assertEqual(resolved, 2)
        self.assertEqual({row["status"] for row in self.reservation_rows()}, {"human-resolved"})
        observations = self.db.execute(
            "SELECT * FROM quota_observations WHERE kind='human-resolution'").fetchall()
        self.assertEqual(len(observations), 2)
        self.assertIn("operator", observations[0]["evidence"])

        TS.record_attempt(self.db, self.task_id, "att-after-human", "review", "review",
                          "antigravity", "gpt-5.5")
        replacement = self.admission("adm-after-human", attempt="att-after-human")
        replacement["model"] = "gpt-5.5"
        CAP.finalize_admission(self.db, replacement)
        self.assertEqual(len(self.reservation_rows("att-after-human")), 2)

    def test_malformed_reservation_remains_visible_and_human_resolvable(self):
        CAP.finalize_admission(self.db, self.admission())
        row = self.reservation_rows()[0]
        self.db.execute("UPDATE capacity_reservations SET evidence=? WHERE id=?",
                        ("not-json", row["id"]))
        self.db.commit()
        stale = CAP.stale_reservations(self.db)
        malformed = [item for item in stale if item["id"] == row["id"]]
        self.assertEqual(len(malformed), 1)
        self.assertIn("evidence_error", malformed[0])
        fit = CAP.evaluate_capacity_fit(
            self.db, "antigravity", "third-party",
            {"5h": {"remaining_fraction": 0.8, "reset_ts": None},
             "weekly": {"remaining_fraction": 0.8, "reset_ts": None}},
            self.admission()["cost_estimate"], probe_ts=100.0)
        self.assertIn(row["id"], fit["headroom"]["windows"]["5h"]["reservations"])
        resolved = CAP.human_resolve_attempt_reservations(
            self.db, "att-base", actor="operator", resolution="dismiss-inconsistent",
            note="malformed local evidence; provider console inspected")
        self.assertGreaterEqual(resolved, 1)
        updated = self.db.execute("SELECT status,evidence FROM capacity_reservations WHERE id=?",
                                  (row["id"],)).fetchone()
        self.assertEqual(updated["status"], "human-resolved")
        self.assertIn("malformed_prior_evidence", updated["evidence"])

    def test_crash_stale_terminal_attempt_reconciles_once_from_durable_evidence(self):
        CAP.finalize_admission(self.db, self.admission())
        TS.finish_attempt(self.db, "att-base", "success")
        row = self.db.execute("SELECT ended_ts FROM attempts WHERE id='att-base'").fetchone()
        outcome = CAP.reconcile_crash_stale_reservations(self.db, now=row["ended_ts"] + 1)
        self.assertEqual(outcome["errors"], [])
        self.assertEqual(outcome["reconciled"], 2)
        rows = self.reservation_rows()
        self.assertEqual({r["status"] for r in rows}, {"reconciled"})
        evidence = json.loads(rows[0]["evidence"])
        self.assertEqual(evidence["terminal_ts"], row["ended_ts"])
        before = self.reservation_rows()
        outcome = CAP.reconcile_crash_stale_reservations(self.db, now=row["ended_ts"] + 2)
        self.assertEqual(outcome["reconciled"], 0)
        self.assertEqual(self.reservation_rows(), before)

    def test_crash_stale_bare_terminal_status_is_consumed_without_durable_proof(self):
        # The same status string can be pre-effect (launch-time catalog refusal)
        # or post-effect (runtime pin failure after the worker ran). A bare
        # terminal close carries no consumption evidence, so the sweep must
        # reconcile conservatively rather than freeing headroom.
        CAP.finalize_admission(self.db, self.admission())
        TS.finish_attempt(self.db, "att-base", "pin-unverified")
        outcome = CAP.reconcile_crash_stale_reservations(self.db)
        self.assertEqual(outcome["errors"], [])
        self.assertEqual(outcome["released"], 0)
        self.assertEqual(outcome["reconciled"], 2)
        self.assertEqual({row["status"] for row in self.reservation_rows()}, {"reconciled"})

    def test_crash_stale_durable_zero_usage_proof_releases(self):
        CAP.finalize_admission(self.db, self.admission())
        attempt = self.db.execute(
            "SELECT evidence FROM attempts WHERE id='att-base'").fetchone()
        merged = json.loads(attempt["evidence"] or "{}")
        merged["capacity_zero_usage_proof"] = {
            "kind": "launcher-pre-effect-contract", "error": "catalog refused"}
        TS.finish_attempt(self.db, "att-base", "pin-unverified", evidence=merged)
        outcome = CAP.reconcile_crash_stale_reservations(self.db)
        self.assertEqual(outcome["errors"], [])
        self.assertEqual(outcome["released"], 2)
        rows = self.reservation_rows()
        self.assertEqual({row["status"] for row in rows}, {"released"})
        evidence = json.loads(rows[0]["evidence"])
        self.assertEqual(evidence["zero_usage_proof"]["kind"], "launcher-pre-effect-contract")

    def test_crash_stale_malformed_attempt_evidence_never_frees_headroom(self):
        CAP.finalize_admission(self.db, self.admission())
        TS.finish_attempt(self.db, "att-base", "dispatch-superseded")
        self.db.execute("UPDATE attempts SET evidence='not-json' WHERE id='att-base'")
        self.db.commit()
        outcome = CAP.reconcile_crash_stale_reservations(self.db)
        self.assertEqual(outcome["errors"], [])
        self.assertEqual(outcome["released"], 0)
        self.assertEqual(outcome["reconciled"], 2)

    def test_crash_stale_active_reservations_remain_visible_without_time_expiry(self):
        CAP.finalize_admission(self.db, self.admission())
        stale = CAP.stale_reservations(self.db, now=time.time() + 10 * 86400)
        self.assertEqual(len(stale), 2)
        self.assertEqual({row["status"] for row in stale}, {"active"})
        self.assertTrue(all(row["age_seconds"] > 0 for row in stale))
        self.assertEqual({row["status"] for row in self.reservation_rows()}, {"active"})



class TestResolveReservationCli(CapacityCase):
    """The operator surface directs users to human resolution — the CLI
    command must exist, record the resolution through the capacity machinery,
    and reject evidence-free invocations."""

    def setUp(self):
        super().setUp()
        self.repo = TS.resolve_repo(self.db, self.tmp)
        self.task_id = TS.create_task(self.db, self.repo, "reservation cli")
        TS.record_attempt(self.db, self.task_id, "att-cli", "review", "review",
                          "antigravity", "claude-opus-5-5")
        record = valid_admission(self.task_id, "att-cli")
        record["id"] = "adm-cli"
        record["lineage_id"] = "adl-cli"
        CAP.finalize_admission(self.db, record)
        rows = self.db.execute("SELECT id FROM capacity_reservations WHERE attempt_id='att-cli'").fetchall()
        self.assertTrue(rows, "fixture must create reservations")

    def _run_cli(self, argv):
        import io
        from contextlib import redirect_stdout, redirect_stderr
        from subr import cli
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_resolve_reservation_records_human_resolution(self):
        code, out, err = self._run_cli([
            "resolve-reservation", "att-cli",
            "--resolution", "supersede-consumption",
            "--note", "worker verified dead; consumption counted already"])
        self.assertEqual(code, 0, err)
        rows = self.db.execute("""SELECT status, resolution FROM capacity_reservations
            WHERE attempt_id='att-cli'""").fetchall()
        self.assertTrue(rows)
        self.assertTrue(all(r["status"] == "human-resolved" for r in rows))
        self.assertTrue(all(r["resolution"] == "supersede-consumption" for r in rows),
                        "persisted resolution column must carry the attested kind")
        obs = self.db.execute("""SELECT kind, evidence FROM quota_observations
            WHERE kind='human-resolution'""").fetchall()
        self.assertEqual(len(obs), len(rows))
        evidence = json.loads(obs[0]["evidence"])
        self.assertIn("worker verified dead", evidence["note"])
        self.assertEqual(evidence["resolution"], "supersede-consumption")
        self.assertIn("human-resolved", out)

    def test_resolve_reservation_second_run_reports_none(self):
        self._run_cli(["resolve-reservation", "att-cli",
                       "--resolution", "supersede-consumption", "--note", "first"])
        code, out, _ = self._run_cli(["resolve-reservation", "att-cli",
                                      "--resolution", "supersede-consumption", "--note", "second"])
        self.assertEqual(code, 0)
        self.assertIn("no unresolved reservations", out)

    def test_resolve_reservation_reports_capacity_error_cleanly(self):
        """A whitespace actor passes argparse but fails capacity validation —
        the CLI must report the error, not a traceback."""
        code, out, err = self._run_cli([
            "resolve-reservation", "att-cli",
            "--resolution", "supersede-consumption",
            "--note", "evidence", "--actor", "   "])
        self.assertEqual(code, 2)
        self.assertIn("error:", err)
        self.assertNotIn("Traceback", err)

    def test_resolve_reservation_rejects_whitespace_note(self):
        code, out, err = self._run_cli([
            "resolve-reservation", "att-cli",
            "--resolution", "supersede-consumption", "--note", "   "])
        self.assertEqual(code, 2)
        self.assertIn("evidence", err)
        rows = self.db.execute("""SELECT status FROM capacity_reservations
            WHERE attempt_id='att-cli'""").fetchall()
        self.assertTrue(all(r["status"] == "active" for r in rows),
                        "rejected invocation must not mutate reservations")


class TestNestedReconcileAtomicity(CapacityCase):
    """DF1: a reconcile failure inside an outer transaction must not commit
    partial per-window updates — nested units compose as savepoints."""

    def test_mid_loop_reconcile_failure_commits_no_window_updates(self):
        repo = TS.resolve_repo(self.db, self.tmp)
        tid = TS.create_task(self.db, repo, "reserve capacity")
        TS.record_attempt(self.db, tid, "att-nest", "review", "review",
                          "antigravity", "claude-opus-5-5")
        admission = valid_admission(tid, "att-nest")
        CAP.record_admission(self.db, admission)
        now = time.time()
        with self.db:
            for window in ("5h", "weekly"):
                self.db.execute("""INSERT INTO capacity_reservations
                    (id, admission_id, task_id, attempt_id, integration, quota_group, window,
                     reserved_fraction, exclusive, status, created_ts, updated_ts, evidence)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    ("res-nest-" + window, admission["id"], tid, "att-nest", "antigravity",
                     "third-party", window, 0.1, 0, "active", now, now, "{}"))
        # corrupt the weekly row's evidence: processed after 5h, it fails mid-loop
        with self.db:
            self.db.execute("UPDATE capacity_reservations SET evidence='not-json' WHERE id='res-nest-weekly'")

        # mimic finish_terminal_attempt exactly: the reconcile error is caught
        # INSIDE the outer close transaction, which then commits. Without
        # savepoint composition the first window's partial update would persist.
        def close_path():
            try:
                CAP.reconcile_attempt_reservations(self.db, "att-nest", terminal=True)
            except CAP.CapacityReservationError:
                return "fail-closed"
            return "reconciled"

        with TS.write_transaction(self.db):
            outcome = close_path()
        self.assertEqual(outcome, "fail-closed")
        rows = self.db.execute(
            "SELECT id, status, evidence FROM capacity_reservations WHERE attempt_id='att-nest' ORDER BY window").fetchall()
        for row in rows:
            self.assertEqual(row["status"], "active",
                             f"{row['id']} must not be partially reconciled")
            self.assertNotIn("terminal-consumption", row["evidence"] or "",
                             f"{row['id']} must not carry partial reconciliation evidence")


if __name__ == "__main__":
    unittest.main()


class TestExhaustionQuarantine(CapacityCase):
    """Workstream 4.2: durable exhaustion observations and lifting rules."""

    def record_exhaustion(self, now, reset_ts=None, attempt="att-x",
                          windows=("5h", "weekly")):
        return CAP.record_exhaustion_observation(
            self.db, "antigravity", "claude-gpt", list(windows),
            {"attempt_id": attempt, "outcome": "capacity-exhausted"},
            reset_ts=reset_ts, now=now)

    def probe_windows(self, remaining):
        return {w: {"remaining_fraction": remaining, "reset_ts": None} for w in ("5h", "weekly")}

    def test_unquarantined_group_is_clear(self):
        self.assertIsNone(CAP.evaluate_quarantine(
            self.db, "antigravity", "claude-gpt", self.probe_windows(0.5), 1000.0, now=1000.0))

    def test_exhaustion_quarantines_immediately(self):
        self.record_exhaustion(1000.0, reset_ts=2000.0)
        result = CAP.evaluate_quarantine(
            self.db, "antigravity", "claude-gpt", self.probe_windows(0.0), 1001.0, now=1001.0)
        self.assertIsNotNone(result)
        self.assertIn("quarantined", result["detail"])

    def test_reset_path_positive_probe_before_reset_passage_cannot_lift(self):
        # the provider reports capacity but the reset window has not passed:
        # demand-smoothing means this positive probe proves nothing
        self.record_exhaustion(1000.0, reset_ts=2000.0)
        for probe_ts, now in ((1500.0, 1500.0), (1999.0, 1999.0)):
            result = CAP.evaluate_quarantine(
                self.db, "antigravity", "claude-gpt", self.probe_windows(0.9), probe_ts, now=now)
            self.assertIsNotNone(result, f"probe at {probe_ts} must not lift before reset passage")
        rows = self.db.execute(
            "SELECT COUNT(*) c FROM quota_observations WHERE kind='lift'").fetchone()
        self.assertEqual(rows["c"], 0)

    def test_reset_path_stale_predated_probe_cannot_lift_after_reset(self):
        # reset passed but the probe evidence predates it: not a post-reset probe
        self.record_exhaustion(1000.0, reset_ts=2000.0)
        result = CAP.evaluate_quarantine(
            self.db, "antigravity", "claude-gpt", self.probe_windows(0.9), 1999.0, now=2001.0)
        self.assertIsNotNone(result)
        self.assertIn("post-reset", result["detail"])

    def test_reset_path_lifts_with_reset_passage_and_post_reset_capacity_probe(self):
        self.record_exhaustion(1000.0, reset_ts=2000.0)
        # still blocked right at the boundary and without capacity evidence
        blocked = CAP.evaluate_quarantine(
            self.db, "antigravity", "claude-gpt", self.probe_windows(0.0), 2001.0, now=2001.0)
        self.assertIsNotNone(blocked)
        # reset passed, probe post-dates reset and shows capacity: lifted durably
        lifted = CAP.evaluate_quarantine(
            self.db, "antigravity", "claude-gpt", self.probe_windows(0.9), 2001.0, now=2001.0)
        self.assertIsNone(lifted)
        rows = self.db.execute(
            "SELECT * FROM quota_observations WHERE kind='lift'").fetchall()
        self.assertEqual(len(rows), 2)  # one per affected window
        for row in rows:
            evidence = json.loads(row["evidence"])
            self.assertEqual(evidence["reset_ts"], 2000.0)
            self.assertGreater(evidence["probe_ts"], evidence["reset_ts"])
        # subsequent evaluations stay clear even with depleted probes:
        # the lift post-dates the exhaustion and is durable
        stay = CAP.evaluate_quarantine(
            self.db, "antigravity", "claude-gpt", self.probe_windows(0.0), 2002.0, now=2002.0)
        self.assertIsNone(stay)

    def test_no_reset_single_positive_probe_never_lifts(self):
        self.record_exhaustion(1000.0, reset_ts=None)
        result = CAP.evaluate_quarantine(
            self.db, "antigravity", "claude-gpt", self.probe_windows(0.9), 1001.0, now=1001.0)
        self.assertIsNotNone(result)
        self.assertIn("single", result["detail"])
        # repeated positive probes over a long period still cannot lift:
        # demand-smoothed capacity can change faster than probe cadence
        for tick in range(1002, 1010):
            result = CAP.evaluate_quarantine(
                self.db, "antigravity", "claude-gpt", self.probe_windows(0.9),
                float(tick), now=float(tick))
            self.assertIsNotNone(result)

    def test_no_reset_probe_observed_recovery_transition_lifts(self):
        self.record_exhaustion(1000.0, reset_ts=None)
        # first post-exhaustion probe still observes depletion: corroboration
        depleted = CAP.evaluate_quarantine(
            self.db, "antigravity", "claude-gpt", self.probe_windows(0.0), 1100.0, now=1100.0)
        self.assertIsNotNone(depleted)
        corroborations = self.db.execute(
            "SELECT * FROM quota_observations WHERE kind='exhaustion'").fetchall()
        self.assertTrue(any(json.loads(r["evidence"]).get("probe_corroboration")
                            for r in corroborations))
        # the SAME probe re-evaluated cannot lift (capacity must post-date corroboration)
        same = CAP.evaluate_quarantine(
            self.db, "antigravity", "claude-gpt", self.probe_windows(0.9), 1100.0, now=1100.0)
        self.assertIsNotNone(same)
        # a later probe showing capacity completes the transition
        lifted = CAP.evaluate_quarantine(
            self.db, "antigravity", "claude-gpt", self.probe_windows(0.8), 1200.0, now=1200.0)
        self.assertIsNone(lifted)
        rows = self.db.execute(
            "SELECT * FROM quota_observations WHERE kind='recovery'").fetchall()
        self.assertEqual(len(rows), 2)
        evidence = json.loads(rows[0]["evidence"])
        self.assertLess(evidence["corroboration_ts"], evidence["probe_ts"])

    def test_no_reset_corroboration_written_once_per_episode(self):
        self.record_exhaustion(1000.0, reset_ts=None)
        for tick in (1100.0, 1200.0, 1300.0):
            CAP.evaluate_quarantine(
                self.db, "antigravity", "claude-gpt", self.probe_windows(0.0),
                tick, now=tick)
        rows = self.db.execute(
            "SELECT COUNT(*) c FROM quota_observations WHERE kind='exhaustion'").fetchone()
        # 2 initial episode rows (5h+weekly) + 2 corroborations, not 6+
        self.assertEqual(rows["c"], 4)

    def test_no_reset_human_resolution_lifts(self):
        self.record_exhaustion(1000.0, reset_ts=None)
        CAP.record_exhaustion_human_resolution(
            self.db, "antigravity", "claude-gpt", ["5h", "weekly"],
            "operator", "provider confirmed reset")
        lifted = CAP.evaluate_quarantine(
            self.db, "antigravity", "claude-gpt", self.probe_windows(0.0), 1100.0, now=1100.0)
        self.assertIsNone(lifted)

    def test_reservation_resolution_never_lifts_exhaustion_quarantine(self):
        # F2 regression: supersede-consumption/dismiss-inconsistent bookkeeping
        # rows from human_resolve_attempt_reservations must not lift quarantine
        self.record_exhaustion(1000.0, reset_ts=None)
        for window in ("5h", "weekly"):
            CAP._insert_observation(self.db, "antigravity", "claude-gpt", window,
                                    "human-resolution", 1050.0, None,
                                    {"actor": "operator", "note": "bookkeeping",
                                     "resolution": "supersede-consumption",
                                     "reservation_id": "res-x", "attempt_id": "att-x"})
        self.db.commit()
        blocked = CAP.evaluate_quarantine(
            self.db, "antigravity", "claude-gpt", self.probe_windows(0.0), 1100.0, now=1100.0)
        self.assertIsNotNone(blocked)

    def test_human_resolution_does_not_lift_window_with_reset_evidence(self):
        # spec: with reset evidence, lifting requires reset passage plus a
        # post-reset authoritative probe — human resolution is only the
        # no-reset lifting path
        future = 2000.0
        self.record_exhaustion(1000.0, reset_ts={"5h": future, "weekly": future})
        CAP.record_exhaustion_human_resolution(
            self.db, "antigravity", "claude-gpt", ["5h", "weekly"],
            "operator", "provider confirmed capacity restored")
        blocked = CAP.evaluate_quarantine(
            self.db, "antigravity", "claude-gpt", self.probe_windows(0.9), 1100.0, now=1100.0)
        self.assertIsNotNone(blocked)

    def test_human_resolution_predating_exhaustion_cannot_lift(self):
        # lifting evidence must post-date the exhaustion observation
        # rows carry genuine lifting evidence: only the timestamp ordering
        # prevents the lift — without lifts_exhaustion this test would be
        # vacuous because such rows never lift anything
        for window in ("5h", "weekly"):
            CAP._insert_observation(self.db, "antigravity", "claude-gpt", window,
                                    "human-resolution", 900.0, None,
                                    {"actor": "operator", "note": "earlier episode",
                                     "lifts_exhaustion": True})
        self.db.commit()
        self.record_exhaustion(1000.0, reset_ts=None)
        result = CAP.evaluate_quarantine(
            self.db, "antigravity", "claude-gpt", self.probe_windows(0.9), 1100.0, now=1100.0)
        self.assertIsNotNone(result)
        # and the control: the same resolution AFTER the exhaustion does lift
        CAP.record_exhaustion_human_resolution(
            self.db, "antigravity", "claude-gpt", ["5h", "weekly"],
            "operator", "verified recovered with the provider")
        result = CAP.evaluate_quarantine(
            self.db, "antigravity", "claude-gpt", self.probe_windows(0.9), 1100.0, now=1100.0)
        self.assertIsNone(result)

    def test_probe_predating_exhaustion_cannot_lift_even_with_reset(self):
        # stale positive cache: probe evidence older than the exhaustion itself
        self.record_exhaustion(1000.0, reset_ts=900.0)
        result = CAP.evaluate_quarantine(
            self.db, "antigravity", "claude-gpt", self.probe_windows(0.9), 950.0, now=1001.0)
        self.assertIsNotNone(result)

    def test_partial_window_lift_stays_quarantined(self):
        # the 5h window lifts via the reset path, but the probe evidence covers
        # no weekly window at all: without positive post-reset evidence for
        # weekly the group stays quarantined
        self.record_exhaustion(1000.0, reset_ts=2000.0)
        result = CAP.evaluate_quarantine(
            self.db, "antigravity", "claude-gpt",
            {"5h": {"remaining_fraction": 0.9, "reset_ts": 2000.0}},
            2200.0, now=2200.0)
        self.assertIsNotNone(result)
        self.assertIn("weekly", result["detail"])
        # once post-reset capacity evidence for weekly arrives, the group lifts
        lifted = CAP.evaluate_quarantine(
            self.db, "antigravity", "claude-gpt",
            {"5h": {"remaining_fraction": 0.9, "reset_ts": 2000.0},
             "weekly": {"remaining_fraction": 0.7, "reset_ts": 2000.0}},
            2201.0, now=2201.0)
        self.assertIsNone(lifted)

    def test_capacity_fit_reports_quarantine_blocker(self):
        self.record_exhaustion(1000.0, reset_ts=None)
        cost = {
            "instruction_tokens": 100, "context_tokens": 100, "diff_tokens": 0,
            "output_reserve_tokens": 100, "cost_class": "small",
            "quota_conversion": "known",
            "estimated_quota_fractions": {"5h": 0.01, "weekly": 0.01},
            "weights": {"input_token": 1.0, "output_token": 1.0},
        }
        fit = CAP.evaluate_capacity_fit(
            self.db, "antigravity", "claude-gpt", self.probe_windows(0.9), cost,
            1100.0, now=1100.0)
        self.assertTrue(any("quarantined" in b for b in fit["blockers"]))
        self.assertIsNotNone(fit["headroom"]["quarantine"])

    def test_exhaustion_recording_idempotent_per_attempt(self):
        self.record_exhaustion(1000.0, reset_ts=None, attempt="att-1")
        self.record_exhaustion(1000.0, reset_ts=None, attempt="att-1")
        rows = self.db.execute(
            "SELECT COUNT(*) c FROM quota_observations WHERE kind='exhaustion'").fetchone()
        self.assertEqual(rows["c"], 2)  # 5h + weekly, once
        self.record_exhaustion(1000.0, reset_ts=None, attempt="att-2")
        rows = self.db.execute(
            "SELECT COUNT(*) c FROM quota_observations WHERE kind='exhaustion'").fetchone()
        self.assertEqual(rows["c"], 4)

    def test_exhaustion_recording_validation_fails_closed(self):
        with self.assertRaises(CAP.CapacityValidationError):
            CAP.record_exhaustion_observation(self.db, "", "g", ["5h"], {"a": 1})
        with self.assertRaises(CAP.CapacityValidationError):
            CAP.record_exhaustion_observation(self.db, "antigravity", "g", [], {"a": 1})
        with self.assertRaises(CAP.CapacityValidationError):
            CAP.record_exhaustion_observation(self.db, "antigravity", "g", ["5h"], {})
        with self.assertRaises(CAP.CapacityValidationError):
            CAP.record_exhaustion_observation(self.db, "antigravity", "g", ["5h"],
                                              {"a": 1}, reset_ts=float("nan"))

    def test_new_exhaustion_after_lift_requarantines(self):
        self.record_exhaustion(1000.0, reset_ts=2000.0)
        CAP.evaluate_quarantine(
            self.db, "antigravity", "claude-gpt", self.probe_windows(0.9), 2001.0, now=2001.0)
        # a fresh exhaustion episode post-dating the lift quarantines again
        self.record_exhaustion(3000.0, reset_ts=None, attempt="att-new")
        result = CAP.evaluate_quarantine(
            self.db, "antigravity", "claude-gpt", self.probe_windows(0.9), 3001.0, now=3001.0)
        self.assertIsNotNone(result)

    def test_same_group_exclusion_covers_every_model_family_in_it(self):
        # the Claude/GPT shared group quarantines as a group: every model bound
        # to it is excluded regardless of which family or model the error
        # originally surfaced on — there is no model-scoped escape hatch
        self.record_exhaustion(1000.0, reset_ts=None)
        cost = {
            "instruction_tokens": 100, "context_tokens": 100, "diff_tokens": 0,
            "output_reserve_tokens": 100, "cost_class": "small",
            "quota_conversion": "known",
            "estimated_quota_fractions": {"5h": 0.01, "weekly": 0.01},
            "weights": {"input_token": 1.0, "output_token": 1.0},
        }
        windows = self.probe_windows(0.9)
        # exclusion is group-scoped by design: any model binding to the
        # quarantined group — claude-opus, gpt-5.5, whatever the catalog
        # carries — evaluates against the same group key and is blocked.
        # both recorded windows must appear in the blockers, proving the
        # quarantine is the group's and not one window's accident
        fit = CAP.evaluate_capacity_fit(
            self.db, "antigravity", "claude-gpt", windows, cost, 1100.0, now=1100.0)
        quarantine_blockers = [b for b in fit["blockers"] if "quarantined" in b]
        self.assertTrue(quarantine_blockers, "quarantined group must block admission")
        blocked_text = " ".join(quarantine_blockers)
        self.assertIn("5h", blocked_text)
        self.assertIn("weekly", blocked_text)
        # a genuinely separate group remains clear
        fit = CAP.evaluate_capacity_fit(
            self.db, "antigravity", "gemini", windows, cost, 1100.0, now=1100.0)
        self.assertFalse(any("quarantined" in b for b in fit["blockers"]))

    def test_unaffected_group_unquarantined(self):
        self.record_exhaustion(1000.0, reset_ts=None)
        result = CAP.evaluate_quarantine(
            self.db, "antigravity", "gemini", self.probe_windows(0.5), 1001.0, now=1001.0)
        self.assertIsNone(result)

