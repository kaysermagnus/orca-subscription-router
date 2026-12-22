"""Memory foundation tests (workstream 1, issue #14): schema v5 migration,
workspace association, clone association and identity resolution with strict
cross-workspace isolation. Fake filesystem fixtures only — no live workers."""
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


def git_repo(path):
    """A real git checkout — identity resolution must never depend on fakes
    that could drift from git's actual worktree behavior."""
    os.makedirs(path, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True, capture_output=True)
    # explicit per-command identity: test fixtures must be hermetic — CI
    # runners carry no host git config and exit 128 without it
    subprocess.run(["git", "-c", "user.name=test", "-c", "user.email=test@test",
                    "commit", "-q", "--allow-empty", "-m", "init"],
                   cwd=path, check=True, capture_output=True)
    return path


class MemoryCase(unittest.TestCase):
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


class TestMemorySchema(MemoryCase):
    def table_names(self):
        rows = self.db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        return {r["name"] for r in rows}

    def test_fresh_database_is_v5_with_memory_tables(self):
        self.assertEqual(TS.schema_version(self.db), TS.SCHEMA_VERSION)
        self.assertGreaterEqual(TS.schema_version(self.db), 6)
        for table in ("workspaces", "workspace_members", "lessons",
                      "promotions", "retention_config"):
            self.assertIn(table, self.table_names())

    def test_retention_defaults_seeded(self):
        row = self.db.execute(
            "SELECT * FROM retention_config WHERE scope='*' AND artifact_type='transient'").fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["retention_days"], 30,
                         "transient artifacts default to 30 days per the spec")

    def test_lessons_scope_constraint_enforced(self):
        import sqlite3
        repo = TS.resolve_repo(self.db, self.tmp)
        with self.assertRaises(sqlite3.IntegrityError):
            with TS.write_transaction(self.db):
                self.db.execute(
                    """INSERT INTO lessons
                        (id, scope, scope_key, repo_id, kind, content, status, created_ts)
                        VALUES ('les-x', 'bogus', ?, ?, 'kind', 'content', 'active', 1)""",
                    (repo, repo))
        # task-scope keys must resolve — fail closed on dangling scope identity
        with self.assertRaises(MEM.MemoryError):
            MEM.validate_scope_key(self.db, "task", "no-such-task")
        MEM.validate_scope_key(self.db, "global", "global")
        MEM.validate_scope_key(self.db, "repository", repo)
        with self.assertRaises(MEM.MemoryError):
            MEM.validate_scope_key(self.db, "global", "anything-else")


class TestSchemaConstraints(MemoryCase):
    """The round-1 hardening constraints must actually fire — a CHECK that
    never rejects is documentation, not enforcement."""

    def test_promotion_scope_domains_enforced(self):
        import sqlite3
        insert = ("INSERT INTO promotions "
                  "(id, lesson_id, from_scope, to_scope, status, actor, rationale, created_ts) "
                  "VALUES (?,?,?,?, 'proposed', 'a', 'r', 1.0)")
        # seeded lesson so the FK never masks the scope-CHECK discrimination
        self.db.execute(
            """INSERT INTO lessons
                (id, scope, scope_key, kind, content, status, created_ts)
                VALUES ('les-seed', 'global', 'global', 'k', 'c', 'active', 1.0)""")
        self.db.commit()
        for i, (from_scope, to_scope) in enumerate([("bogus", "repository"), ("task", "bogus")]):
            with self.assertRaises(sqlite3.IntegrityError,
                                   msg=f"({from_scope},{to_scope}) must violate the domain CHECK") as ctx:
                self.db.execute(insert, (f"pro-{i}", "les-seed", from_scope, to_scope))
            self.db.rollback()
            self.assertIn("CHECK", str(ctx.exception).upper(),
                          "the rejection must be the scope CHECK, not some other constraint")
        # control: valid scope domains insert cleanly — over-rejection is also a defect
        self.db.execute(insert, ("pro-ok", "les-seed", "task", "repository"))
        self.db.commit()
        row = self.db.execute("SELECT * FROM promotions WHERE id='pro-ok'").fetchone()
        self.assertIsNotNone(row)

    def test_supersedes_self_reference_rejected(self):
        import sqlite3
        now = time.time()
        with self.assertRaises(sqlite3.IntegrityError) as ctx:
            self.db.execute(
                """INSERT INTO lessons
                    (id, scope, scope_key, kind, content, status, supersedes, created_ts)
                    VALUES ('les-self', 'global', 'global', 'k', 'c', 'active', 'les-self', ?)""",
                (now,))
        self.db.rollback()
        self.assertIn("CHECK", str(ctx.exception).upper(),
                      "the self-reference guard must fire, not some incidental constraint")

    def test_supersedes_foreign_key_enforced(self):
        import sqlite3
        now = time.time()
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute(
                """INSERT INTO lessons
                    (id, scope, scope_key, kind, content, status, supersedes, created_ts)
                    VALUES ('les-x', 'global', 'global', 'k', 'c', 'active', 'les-nonexistent', ?)""",
                (now,))
        self.db.rollback()

    def test_negative_retention_days_rejected(self):
        import sqlite3
        with self.assertRaises(sqlite3.IntegrityError) as ctx:
            self.db.execute(
                "INSERT INTO retention_config VALUES ('repository', 'transient', -1, 0)")
        self.db.rollback()
        self.assertIn("CHECK", str(ctx.exception).upper())

    def test_null_retention_days_accepted(self):
        """NULL means never expires — the constraint must not over-reject."""
        self.db.execute(
            "INSERT INTO retention_config VALUES ('repository', 'persistent', NULL, 0)")
        self.db.commit()
        row = self.db.execute(
            "SELECT * FROM retention_config WHERE scope='repository'").fetchone()
        self.assertIsNone(row["retention_days"])


class TestInputValidation(MemoryCase):
    """Non-string and empty inputs fail closed with MemoryError, never leak
    raw TypeError/ProgrammingError from the sqlite layer."""

    def test_scope_rank_rejects_non_string(self):
        for bad in [None, 42, b"task"]:
            with self.assertRaises(MEM.MemoryError):
                MEM.scope_rank(bad)

    def test_validate_scope_key_rejects_empty_and_nonstring(self):
        for bad in [None, "", "   ", 42]:
            with self.assertRaises(MEM.MemoryError):
                MEM.validate_scope_key(self.db, "workspace", bad)

    def test_identity_report_rejects_empty_path(self):
        for bad in [None, "", 42]:
            with self.assertRaises(MEM.MemoryError):
                MEM.identity_report(self.db, bad)

    def test_nul_byte_path_fails_closed(self):
        with self.assertRaises(MEM.MemoryError):
            MEM.identity_report(self.db, "/tmp/\x00embedded")

    def test_concurrent_registration_converges_on_one_identity(self):
        """The serialized re-check inside the write lock: concurrent resolvers
        of the same unregistered checkout must converge on one row and one
        identity — duplicates would split tasks and lessons across unstable
        identities, the corruption class insert-only identity exists to prevent."""
        import threading
        checkout = tempfile.mkdtemp()
        results, errors = [], []

        def racer():
            try:
                db = TS.connect()
                results.append(TS.resolve_repo(db, checkout))
                db.close()
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=racer) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertFalse(errors, f"racer errors: {errors[:1]}")
        rows = self.db.execute("SELECT COUNT(*) c FROM repositories").fetchone()["c"]
        self.assertEqual(rows, 1, f"concurrent registration duplicated identity rows: {rows}")
        self.assertEqual(len(set(results)), 1, "all racers must converge on the same identity")

    def test_resolve_repo_store_boundary_guard(self):
        """resolve_repo is called directly across the codebase, outside
        memory.py's validated entry points — the guard lives at the store
        boundary itself."""
        for bad in ["/tmp/\x00embedded", "", "   ", None, 42]:
            self.assertIsNone(TS.resolve_repo(self.db, bad, register=False),
                              f"read-only resolution of {bad!r} must fail soft")
            with self.assertRaises(ValueError):
                TS.resolve_repo(self.db, bad, register=True)


class TestMemoryMigration(MemoryCase):
    def test_v1_walk_back_migrates_through_memory_tables(self):
        from tests.test_capacity import write_v1_database
        self.db.close()
        legacy_root = tempfile.mkdtemp()
        write_v1_database(legacy_root)
        os.environ["SUBR_HOME"] = legacy_root
        self.db = TS.connect()
        self.assertEqual(TS.schema_version(self.db), TS.SCHEMA_VERSION)
        tables = {r["name"] for r in self.db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        for table in ("workspaces", "workspace_members", "lessons",
                      "promotions", "retention_config",
                      "capacity_admissions", "review_coverage"):
            self.assertIn(table, tables,
                          f"the v1→v5 chain must produce {table}")
        # data carried through the chain survives: the legacy task row is intact
        task = TS.get_task(self.db, "task-live")
        self.assertEqual(task["state"], "implementing")


class TestWorkspaceAssociation(MemoryCase):
    def test_associate_and_idempotent_reassociation(self):
        repo = TS.resolve_repo(self.db, self.tmp)
        first = MEM.associate_workspace(self.db, repo, "personal",
                                        actor="test", rationale="initial", now=100.0)
        self.assertTrue(first["changed"])
        ws = MEM.resolve_workspace(self.db, repo)
        self.assertIsNotNone(ws)
        self.assertEqual(ws["name"], "personal")
        row = self.db.execute("SELECT * FROM workspace_members WHERE repo_id=?",
                              (repo,)).fetchone()
        self.assertEqual(row["actor"], "test")
        self.assertEqual(row["rationale"], "initial")
        self.assertEqual(row["created_ts"], 100.0,
                         "the association is recorded with its timestamp")
        again = MEM.associate_workspace(self.db, repo, "personal", actor="test", now=200.0, rationale="test fixture association")
        self.assertFalse(again["changed"],
                         "same-workspace re-association is an idempotent no-op")
        count = self.db.execute("SELECT COUNT(*) c FROM workspace_members").fetchone()["c"]
        self.assertEqual(count, 1)

    def test_rebinding_across_workspaces_refused(self):
        repo = TS.resolve_repo(self.db, self.tmp)
        MEM.associate_workspace(self.db, repo, "personal", actor="test", rationale="test fixture association")
        with self.assertRaisesRegex(MEM.MemoryError, "already associated"):
            MEM.associate_workspace(self.db, repo, "work", actor="test", rationale="test fixture association")
        ws = MEM.resolve_workspace(self.db, repo)
        self.assertEqual(ws["name"], "personal",
                         "the original binding survives the refused rebind")

    def test_unknown_repository_refused(self):
        with self.assertRaisesRegex(MEM.MemoryError, "unknown repository"):
            MEM.associate_workspace(self.db, "no-such-repo", "personal", actor="test", rationale="test fixture association")

    def test_association_is_atomic_on_refusal(self):
        repo = TS.resolve_repo(self.db, self.tmp)
        MEM.associate_workspace(self.db, repo, "personal", actor="test", rationale="test fixture association")
        # a refused rebind must not leave the new workspace row behind —
        # creation and membership are one atomic unit
        with self.assertRaises(MEM.MemoryError):
            MEM.associate_workspace(self.db, repo, "work", actor="test", rationale="test fixture association")
        orphan = self.db.execute("SELECT * FROM workspaces WHERE name='work'").fetchone()
        self.assertIsNone(orphan,
                          "the refused association must roll back workspace creation too")


class TestAssociationRationaleRequired(MemoryCase):
    """Spec: every memory-management action is recorded with timestamp and
    rationale — the associations were the holdout surfaces accepting NULL."""

    def test_workspace_association_refuses_missing_rationale(self):
        repo = TS.resolve_repo(self.db, self.tmp)
        for bad in (None, "", "   "):
            with self.assertRaises(MEM.MemoryError) as cm:
                MEM.associate_workspace(self.db, repo, "personal",
                                        actor="test", rationale=bad)
            self.assertIn("rationale", str(cm.exception),
                          "the refusal must name the missing rationale, not fail incidentally")
        # and the refusal is total — no membership row exists afterwards
        self.assertIsNone(MEM.resolve_workspace(self.db, repo))

    def test_workspace_idempotent_path_also_requires_rationale(self):
        repo = TS.resolve_repo(self.db, self.tmp)
        MEM.associate_workspace(self.db, repo, "personal", actor="test", rationale="initial")
        # even though re-association is a recorded no-op, the uniform contract holds:
        # the operator never has to reason about which paths 'count'
        with self.assertRaises(MEM.MemoryError):
            MEM.associate_workspace(self.db, repo, "personal", actor="test")

    def test_clone_association_refuses_missing_rationale(self):
        main_checkout = git_repo(os.path.join(self.tmp, "proj"))
        clone = git_repo(os.path.join(self.tmp, "proj-clone"))
        repo = TS.resolve_repo(self.db, main_checkout)
        with self.assertRaises(MEM.MemoryError) as cm:
            MEM.associate_clone(self.db, clone, repo, actor="test", rationale=None)
        self.assertIn("rationale", str(cm.exception))
        row = self.db.execute("SELECT COUNT(*) c FROM repo_aliases").fetchone()
        self.assertEqual(row["c"], 0, "a refused association leaves zero trace")

    def test_rationale_is_recorded_with_the_association(self):
        repo = TS.resolve_repo(self.db, self.tmp)
        MEM.associate_workspace(self.db, repo, "personal",
                                actor="test", rationale="grouping side projects")
        row = self.db.execute("SELECT * FROM workspace_members WHERE repo_id=?",
                              (repo,)).fetchone()
        self.assertEqual(row["rationale"], "grouping side projects")
        self.assertIsNotNone(row["created_ts"])


class TestCloneAssociation(MemoryCase):
    def test_clone_and_original_share_identity(self):
        main_checkout = git_repo(os.path.join(self.tmp, "proj"))
        clone = git_repo(os.path.join(self.tmp, "proj-clone"))
        repo = TS.resolve_repo(self.db, main_checkout)
        outcome = MEM.associate_clone(self.db, clone, repo, actor="test",
                                      rationale="second clone", now=100.0)
        self.assertTrue(outcome["changed"])
        row = self.db.execute("SELECT * FROM repo_aliases WHERE repo_id=?", (repo,)).fetchone()
        self.assertEqual(row["actor"], "test")
        self.assertEqual(row["rationale"], "second clone")
        self.assertEqual(row["created_ts"], 100.0,
                         "clone associations record actor, rationale and timestamp per the spec")
        # resolution through the clone now yields the original identity
        self.assertEqual(TS.resolve_repo(self.db, clone, register=False), repo)
        # and the resolution is recorded as alias-based
        report = MEM.identity_report(self.db, clone)
        self.assertEqual(report["resolution"], "alias")
        self.assertEqual(report["repo_id"], repo)

    def test_worktree_shares_identity_without_alias(self):
        main_checkout = git_repo(os.path.join(self.tmp, "proj"))
        repo = TS.resolve_repo(self.db, main_checkout)
        worktree = os.path.join(self.tmp, "proj-wt")
        subprocess.run(["git", "worktree", "add", "-q", worktree],
                       cwd=main_checkout, check=True, capture_output=True)
        # no alias needed: git worktrees share the common dir inherently
        self.assertEqual(TS.resolve_repo(self.db, worktree, register=False), repo)
        outcome = MEM.associate_clone(self.db, worktree, repo, actor="test", rationale="test fixture association")
        self.assertFalse(outcome["changed"],
                         "worktrees need no alias — association is a reported no-op")
        count = self.db.execute("SELECT COUNT(*) c FROM repo_aliases").fetchone()["c"]
        self.assertEqual(count, 0, "no redundant alias rows are written")

    def test_conflict_with_registered_repository_refused(self):
        first = git_repo(os.path.join(self.tmp, "alpha"))
        second = git_repo(os.path.join(self.tmp, "beta"))
        repo_a = TS.resolve_repo(self.db, first)
        repo_b = TS.resolve_repo(self.db, second)  # registers second independently
        self.assertNotEqual(repo_a, repo_b)
        with self.assertRaisesRegex(MEM.MemoryError, "already registered"):
            MEM.associate_clone(self.db, second, repo_a, actor="test", rationale="test fixture association")
        # the original independent registration survives
        self.assertEqual(TS.resolve_repo(self.db, second, register=False), repo_b)

    def test_alias_conflict_refused(self):
        first = git_repo(os.path.join(self.tmp, "one"))
        second = git_repo(os.path.join(self.tmp, "two"))
        clone = git_repo(os.path.join(self.tmp, "three"))
        repo_a = TS.resolve_repo(self.db, first)
        repo_b = TS.resolve_repo(self.db, second)
        MEM.associate_clone(self.db, clone, repo_a, actor="test", rationale="test fixture association")
        with self.assertRaisesRegex(MEM.MemoryError, "already aliased"):
            MEM.associate_clone(self.db, clone, repo_b, actor="test", rationale="test fixture association")
        self.assertEqual(TS.resolve_repo(self.db, clone, register=False), repo_a)

    def test_non_git_path_refused(self):
        checkout = git_repo(os.path.join(self.tmp, "proj"))
        repo = TS.resolve_repo(self.db, checkout)
        plain = os.path.join(self.tmp, "not-a-repo")
        os.makedirs(plain, exist_ok=True)
        with self.assertRaisesRegex(MEM.MemoryError, "not a git checkout"):
            MEM.associate_clone(self.db, plain, repo, actor="test", rationale="test fixture association")

    def test_non_git_target_identity_refused(self):
        """A path-keyed repository (registered outside git) must never become
        the target of a clone binding — the insert-only alias could never be
        undone and the binding is meaningless."""
        repo = TS.resolve_repo(self.db, self.tmp)  # non-git → path: identity
        clone = git_repo(os.path.join(self.tmp, "clone"))
        with self.assertRaisesRegex(MEM.MemoryError, "not git-backed"):
            MEM.associate_clone(self.db, clone, repo, actor="test", rationale="test fixture association")
        count = self.db.execute("SELECT COUNT(*) c FROM repo_aliases").fetchone()["c"]
        self.assertEqual(count, 0, "the refused binding writes nothing")

    def test_idempotent_reassociation(self):
        main_checkout = git_repo(os.path.join(self.tmp, "proj"))
        clone = git_repo(os.path.join(self.tmp, "proj-clone"))
        repo = TS.resolve_repo(self.db, main_checkout)
        MEM.associate_clone(self.db, clone, repo, actor="test", rationale="test fixture association")
        again = MEM.associate_clone(self.db, clone, repo, actor="test", rationale="test fixture association")
        self.assertFalse(again["changed"])
        count = self.db.execute("SELECT COUNT(*) c FROM repo_aliases").fetchone()["c"]
        self.assertEqual(count, 1)


class TestSchemaV6Repair(MemoryCase):
    """v5 was hardened in place during pre-merge review; databases stamped v5
    before the hardening batch (verified in the wild) lack the audit columns
    and the version short-circuit never repairs them. v6 must."""

    def _scratch_db(self):
        """A raw connection connect() never touched — the fixture controls the
        migration chain exactly; the suite connection auto-migrated at open."""
        import sqlite3 as _sq
        path = os.path.join(self.tmp, "scratch.sqlite3")
        db = _sq.connect(path)
        db.row_factory = _sq.Row
        return db

    def _stamp_broken_intermediate_v5(self, db):
        """Reproduce the intermediate state authentically by limiting the
        migration chain to v5: the database then carries exactly what a real
        v5 database carries — including the four-column repo_aliases the v6
        repair exists for — no matter what later versions add. walk-back
        fixtures go stale with every column-level addition; chain-limiting
        cannot, because it never creates the future in the first place."""
        real = dict(TS.MIGRATIONS)
        TS.MIGRATIONS.clear()
        TS.MIGRATIONS.update({k: v for k, v in real.items() if k <= 5})
        try:
            try:
                TS.migrate(db)
            except RuntimeError as exc:
                # reaching v5 with no v6 in the limited chain raises after the
                # v5 step commits — the authentic end state of the era
                if "migration chain missing" not in str(exc):
                    raise
        finally:
            TS.MIGRATIONS.clear()
            TS.MIGRATIONS.update(real)
        version = db.execute(
            "SELECT value FROM meta WHERE key='schema_version'").fetchone()["value"]
        assert version == "5", f"fixture must produce authentic v5, got v{version}"

    def test_broken_intermediate_v5_is_repaired(self):
        db = self._scratch_db()
        self._stamp_broken_intermediate_v5(db)
        TS.migrate(db)
        cols = [r[1] for r in db.execute("PRAGMA table_info(repo_aliases)").fetchall()]
        self.assertIn("actor", cols)
        self.assertIn("rationale", cols)
        self.assertEqual(TS.schema_version(db), TS.SCHEMA_VERSION)
        db.close()

    def test_content_hash_backfilled_on_migrating_rows(self):
        """round-2: rows written before content_hash existed must not key
        rejection-memory joins as NULL — NULL never equals NULL and memory
        would silently fail open. the backfill derives the digest from content."""
        db = self._scratch_db()
        real = dict(TS.MIGRATIONS)
        TS.MIGRATIONS.clear()
        TS.MIGRATIONS.update({k: v for k, v in real.items() if k <= 6})
        try:
            try:
                TS.migrate(db)
            except RuntimeError as exc:
                if "migration chain missing" not in str(exc):
                    raise
        finally:
            TS.MIGRATIONS.clear()
            TS.MIGRATIONS.update(real)
        # write a lesson row the v6 way — no content_hash column exists yet
        db.execute("INSERT INTO repositories VALUES ('repo-bf', 'h', '/c', 1.0)")
        db.execute(
            """INSERT INTO lessons
                (id, scope, scope_key, repo_id, kind, content, status, created_ts, version)
                VALUES ('les-bf', 'repository', 'repo-bf', 'repo-bf', 'fix', 'hashless content',
                        'active', 1.0, 1)""")
        db.commit()
        TS.migrate(db)
        row = db.execute("SELECT content_hash FROM lessons WHERE id='les-bf'").fetchone()
        import hashlib
        self.assertEqual(row["content_hash"],
                         hashlib.sha256("hashless content".encode()).hexdigest(),
                         "migrating rows receive their content digest — memory never keys on NULL")
        db.close()

    def test_target_key_backfilled_on_legacy_rejections(self):
        """round-2: the schema permitted rejected promotions before target_key
        existed; the backfill derives the target from data — the global literal,
        workspace membership through the lesson's repo, or the repo itself —
        because unkeyed rows fail open and forget the user's rejection."""
        db = self._scratch_db()
        real = dict(TS.MIGRATIONS)
        TS.MIGRATIONS.clear()
        TS.MIGRATIONS.update({k: v for k, v in real.items() if k <= 6})
        try:
            try:
                TS.migrate(db)
            except RuntimeError as exc:
                if "migration chain missing" not in str(exc):
                    raise
        finally:
            TS.MIGRATIONS.clear()
            TS.MIGRATIONS.update(real)
        db.execute("INSERT INTO repositories VALUES ('repo-tk', 'h', '/c', 1.0)")
        db.execute(
            """INSERT INTO lessons
                (id, scope, scope_key, repo_id, kind, content, status, created_ts, version)
                VALUES ('les-tk', 'repository', 'repo-tk', 'repo-tk', 'fix', 'rejected content',
                        'active', 1.0, 1)""")
        db.execute(
            """INSERT INTO promotions
                (id, lesson_id, from_scope, to_scope, status, created_ts)
                VALUES ('pro-tk', 'les-tk', 'repository', 'global', 'rejected', 1.0)""")
        db.commit()
        # a workspace rejection in the same fixture exercises the membership derivation
        db.execute("INSERT INTO workspaces VALUES ('ws-tk', 'ws', 1.0)")
        db.execute(
            """INSERT INTO workspace_members (workspace_id, repo_id, actor, rationale, created_ts)
                VALUES ('ws-tk', 'repo-tk', 'test', 'setup', 1.0)""")
        db.execute(
            """INSERT INTO promotions
                (id, lesson_id, from_scope, to_scope, status, created_ts)
                VALUES ('pro-tk-ws', 'les-tk', 'repository', 'workspace', 'rejected', 1.0)""")
        db.commit()
        TS.migrate(db)
        row = db.execute("SELECT target_key FROM promotions WHERE id='pro-tk'").fetchone()
        self.assertEqual(row["target_key"], "global",
                         "global rejections key on the global literal — never NULL")
        row = db.execute("SELECT target_key FROM promotions WHERE id='pro-tk-ws'").fetchone()
        self.assertEqual(row["target_key"], "ws-tk",
                         "workspace rejections derive their target through the lesson's "
                         "repo membership — the memory of which workspace said no survives")
        db.close()

    def test_repair_preserves_existing_alias_rows(self):
        db = self._scratch_db()
        self._stamp_broken_intermediate_v5(db)
        db.execute(
            "INSERT INTO repositories VALUES ('repo-x', 'h', '/common', 1.0)")
        db.execute(
            "INSERT INTO repo_aliases VALUES ('h', '/clone-common', 'repo-x', 2.0)")
        db.commit()
        TS.migrate(db)
        row = db.execute("SELECT * FROM repo_aliases WHERE repo_id='repo-x'").fetchone()
        self.assertIsNotNone(row, "pre-existing alias rows survive the repair")
        self.assertIsNone(row["actor"],
                          "rows recorded before the audit surface keep NULL provenance")
        db.close()

    def test_fresh_path_is_consistent(self):
        TS.migrate(self.db)
        cols = [r[1] for r in self.db.execute("PRAGMA table_info(repo_aliases)").fetchall()]
        self.assertIn("actor", cols)
        self.assertIn("rationale", cols)
        self.assertEqual(TS.schema_version(self.db), TS.SCHEMA_VERSION)


class TestCliAtomicity(MemoryCase):
    """Failed memory commands leave zero permanent trace — insert-only state
    offers no recovery from the poison a half-committed command writes."""

    def _cli(self, args, cwd):
        env = dict(os.environ)
        env["PYTHONPATH"] = REPO_ROOT + os.pathsep + env.get("PYTHONPATH", "")
        return subprocess.run(["python3", "-m", "subr.cli", "memory"] + args,
                              cwd=cwd, env=env, capture_output=True, text=True)

    def test_non_git_cwd_refused_with_zero_trace(self):
        checkout = git_repo(os.path.join(self.tmp, "proj"))
        plain = os.path.join(self.tmp, "plain")
        os.makedirs(plain, exist_ok=True)
        r = self._cli(["associate-clone", checkout, "--note", "test"], cwd=plain)
        self.assertEqual(r.returncode, 2)
        db = TS.connect()
        repos = db.execute("SELECT COUNT(*) c FROM repositories").fetchone()["c"]
        aliases = db.execute("SELECT COUNT(*) c FROM repo_aliases").fetchone()["c"]
        db.close()
        self.assertEqual((repos, aliases), (0, 0),
                         "the refusal must precede any registration — zero trace")

    def test_swapped_argument_failure_leaves_zero_trace(self):
        """The round-2 bricking scenario: origin registered, user stands in the
        unregistered clone and passes the origin. The association refuses — and
        if the clone registration commits anyway, the correct command can never
        succeed again because the clone's common dir is already a primary."""
        base = os.path.join(self.tmp, "sw")
        origin = git_repo(os.path.join(base, "origin"))
        clone = os.path.join(base, "clone")
        subprocess.run(["git", "clone", "-q", origin, clone], check=True, capture_output=True)
        r = self._cli(["associate-workspace", "mainproj", "--note", "test"], cwd=origin)
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self._cli(["associate-clone", origin, "--note", "test"], cwd=clone)
        self.assertEqual(r.returncode, 2, "the swapped call must refuse")
        db = TS.connect()
        repos = db.execute("SELECT COUNT(*) c FROM repositories").fetchone()["c"]
        db.close()
        self.assertEqual(repos, 1, f"failed command poisoned the registry ({repos} rows)")
        # the recovery path exists precisely because nothing poisoned:
        # the correct command — from the origin, passing the clone — succeeds
        r = self._cli(["associate-clone", clone, "--note", "test"], cwd=origin)
        self.assertEqual(r.returncode, 0, f"recovery bricked: {r.stderr}")
        self.assertIn("bound", r.stdout)


class TestWorkspaceIsolation(MemoryCase):
    def test_same_name_repositories_resolve_distinctly(self):
        """Spec scenario: two unrelated repositories share a directory name —
        identity must never derive from names."""
        first = git_repo(os.path.join(self.tmp, "ws-a-parent", "proj"))
        second = git_repo(os.path.join(self.tmp, "ws-b-parent", "proj"))
        repo_a = TS.resolve_repo(self.db, first)
        repo_b = TS.resolve_repo(self.db, second)
        self.assertNotEqual(repo_a, repo_b,
                            "same-name repositories have distinct identities")
        MEM.associate_workspace(self.db, repo_a, "workspace-a", actor="test", rationale="test fixture association")
        MEM.associate_workspace(self.db, repo_b, "workspace-b", actor="test", rationale="test fixture association")
        report_a = MEM.identity_report(self.db, first)
        report_b = MEM.identity_report(self.db, second)
        self.assertEqual(report_a["workspace"]["name"], "workspace-a")
        self.assertEqual(report_b["workspace"]["name"], "workspace-b")
        self.assertNotEqual(report_a["workspace"]["id"], report_b["workspace"]["id"])
        # lesson visibility follows the same isolation: seed lessons in both
        # repositories, both workspaces and global scope — each report must
        # count only its own repository, its own workspace and global, never
        # the foreign side
        ws_a = MEM.resolve_workspace(self.db, repo_a)["id"]
        ws_b = MEM.resolve_workspace(self.db, repo_b)["id"]
        now = time.time()
        seeds = [
            ("les-a-repo", "repository", repo_a), ("les-b-repo", "repository", repo_b),
            # asymmetric: two workspace-a lessons against one in workspace-b —
            # a filter leak or miscount shows in the arithmetic, not just presence
            ("les-a-ws", "workspace", ws_a), ("les-a-ws2", "workspace", ws_a),
            ("les-b-ws", "workspace", ws_b),
            ("les-global", "global", "global"),
            # task scope is narrower than repository and never surfaces in a
            # repository-level report — a widened query would leak it
            ("les-task", "task", "task-x"),
        ]
        for lid, scope, key in seeds:
            self.db.execute(
                """INSERT INTO lessons
                    (id, scope, scope_key, kind, content, status, created_ts)
                    VALUES (?,?,?, 'kind', 'content', 'active', ?)""",
                (lid, scope, key, now))
        self.db.commit()
        counts_a = MEM.identity_report(self.db, first)["lessons"]
        counts_b = MEM.identity_report(self.db, second)["lessons"]
        self.assertEqual(counts_a.get("repository:active"), 1)
        self.assertEqual(counts_a.get("workspace:active"), 2, "both own-workspace lessons visible")
        self.assertEqual(counts_a.get("global:active"), 1)
        self.assertEqual(sum(counts_a.values()), 4,
                         f"foreign and task-scoped lessons must not leak: {counts_a}")
        self.assertEqual(counts_b.get("workspace:active"), 1)
        self.assertEqual(sum(counts_b.values()), 3,
                         f"foreign and task-scoped lessons must not leak: {counts_b}")
        self.assertNotIn("task:active", counts_a, "task scope never widens into repository reports")

    def test_unassociated_repository_has_no_workspace(self):
        repo = TS.resolve_repo(self.db, self.tmp)
        self.assertIsNone(MEM.resolve_workspace(self.db, repo))
        report = MEM.identity_report(self.db, self.tmp)
        self.assertIsNone(report["workspace"],
                          "workspace sharing never happens without explicit association")

    def test_unregistered_path_reports_cleanly(self):
        plain = os.path.join(self.tmp, "never-registered")
        os.makedirs(plain, exist_ok=True)
        report = MEM.identity_report(self.db, plain)
        self.assertEqual(report["resolution"], "unregistered")
        self.assertIsNone(report["repo_id"])
        # the read-only report must not register anything as a side effect
        self.assertIsNone(TS.resolve_repo(self.db, plain, register=False))


class TestMemoryCli(MemoryCase):
    def run_cli(self, argv, cwd=None):
        env = dict(os.environ)
        env["SUBR_HOME"] = self.tmp
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        env["PYTHONPATH"] = repo_root + os.pathsep + env.get("PYTHONPATH", "")
        return subprocess.run([sys.executable, "-m", "subr.cli"] + argv,
                              capture_output=True, text=True, cwd=cwd or self.tmp, env=env)

    def test_identity_json_output(self):
        checkout = git_repo(os.path.join(self.tmp, "proj"))
        repo = TS.resolve_repo(self.db, checkout)
        MEM.associate_workspace(self.db, repo, "personal", actor="test", rationale="test fixture association")
        result = self.run_cli(["memory", "identity", "--json"], cwd=checkout)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["repo_id"], repo)
        self.assertEqual(report["workspace"]["name"], "personal")

    def test_associate_workspace_command_records_rationale(self):
        checkout = git_repo(os.path.join(self.tmp, "proj"))
        TS.resolve_repo(self.db, checkout)
        result = self.run_cli(["memory", "associate-workspace", "personal",
                               "--note", "grouping my projects"], cwd=checkout)
        self.assertEqual(result.returncode, 0, result.stderr)
        repo = TS.resolve_repo(self.db, checkout, register=False)
        row = self.db.execute("SELECT * FROM workspace_members WHERE repo_id=?",
                              (repo,)).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["rationale"], "grouping my projects")

    def test_associate_clone_command(self):
        main_checkout = git_repo(os.path.join(self.tmp, "proj"))
        clone = git_repo(os.path.join(self.tmp, "clone"))
        TS.resolve_repo(self.db, main_checkout)
        result = self.run_cli(["memory", "associate-clone", clone,
                               "--note", "second dev machine"], cwd=main_checkout)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("bound", result.stdout)
        repo = TS.resolve_repo(self.db, main_checkout, register=False)
        self.assertEqual(TS.resolve_repo(self.db, clone, register=False), repo)


if __name__ == "__main__":
    unittest.main()
