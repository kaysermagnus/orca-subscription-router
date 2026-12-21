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

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from subr import memory as MEM
from subr import taskstore as TS


def git_repo(path):
    """A real git checkout — identity resolution must never depend on fakes
    that could drift from git's actual worktree behavior."""
    os.makedirs(path, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", "init"],
                   cwd=path, check=True, capture_output=True)
    return path


class MemoryCase(unittest.TestCase):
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
        again = MEM.associate_workspace(self.db, repo, "personal", actor="test", now=200.0)
        self.assertFalse(again["changed"],
                         "same-workspace re-association is an idempotent no-op")
        count = self.db.execute("SELECT COUNT(*) c FROM workspace_members").fetchone()["c"]
        self.assertEqual(count, 1)

    def test_rebinding_across_workspaces_refused(self):
        repo = TS.resolve_repo(self.db, self.tmp)
        MEM.associate_workspace(self.db, repo, "personal", actor="test")
        with self.assertRaisesRegex(MEM.MemoryError, "already associated"):
            MEM.associate_workspace(self.db, repo, "work", actor="test")
        ws = MEM.resolve_workspace(self.db, repo)
        self.assertEqual(ws["name"], "personal",
                         "the original binding survives the refused rebind")

    def test_unknown_repository_refused(self):
        with self.assertRaisesRegex(MEM.MemoryError, "unknown repository"):
            MEM.associate_workspace(self.db, "no-such-repo", "personal", actor="test")

    def test_association_is_atomic_on_refusal(self):
        repo = TS.resolve_repo(self.db, self.tmp)
        MEM.associate_workspace(self.db, repo, "personal", actor="test")
        # a refused rebind must not leave the new workspace row behind —
        # creation and membership are one atomic unit
        with self.assertRaises(MEM.MemoryError):
            MEM.associate_workspace(self.db, repo, "work", actor="test")
        orphan = self.db.execute("SELECT * FROM workspaces WHERE name='work'").fetchone()
        self.assertIsNone(orphan,
                          "the refused association must roll back workspace creation too")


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
        outcome = MEM.associate_clone(self.db, worktree, repo, actor="test")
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
            MEM.associate_clone(self.db, second, repo_a, actor="test")
        # the original independent registration survives
        self.assertEqual(TS.resolve_repo(self.db, second, register=False), repo_b)

    def test_alias_conflict_refused(self):
        first = git_repo(os.path.join(self.tmp, "one"))
        second = git_repo(os.path.join(self.tmp, "two"))
        clone = git_repo(os.path.join(self.tmp, "three"))
        repo_a = TS.resolve_repo(self.db, first)
        repo_b = TS.resolve_repo(self.db, second)
        MEM.associate_clone(self.db, clone, repo_a, actor="test")
        with self.assertRaisesRegex(MEM.MemoryError, "already aliased"):
            MEM.associate_clone(self.db, clone, repo_b, actor="test")
        self.assertEqual(TS.resolve_repo(self.db, clone, register=False), repo_a)

    def test_non_git_path_refused(self):
        checkout = git_repo(os.path.join(self.tmp, "proj"))
        repo = TS.resolve_repo(self.db, checkout)
        plain = os.path.join(self.tmp, "not-a-repo")
        os.makedirs(plain, exist_ok=True)
        with self.assertRaisesRegex(MEM.MemoryError, "not a git checkout"):
            MEM.associate_clone(self.db, plain, repo, actor="test")

    def test_non_git_target_identity_refused(self):
        """A path-keyed repository (registered outside git) must never become
        the target of a clone binding — the insert-only alias could never be
        undone and the binding is meaningless."""
        repo = TS.resolve_repo(self.db, self.tmp)  # non-git → path: identity
        clone = git_repo(os.path.join(self.tmp, "clone"))
        with self.assertRaisesRegex(MEM.MemoryError, "not git-backed"):
            MEM.associate_clone(self.db, clone, repo, actor="test")
        count = self.db.execute("SELECT COUNT(*) c FROM repo_aliases").fetchone()["c"]
        self.assertEqual(count, 0, "the refused binding writes nothing")

    def test_idempotent_reassociation(self):
        main_checkout = git_repo(os.path.join(self.tmp, "proj"))
        clone = git_repo(os.path.join(self.tmp, "proj-clone"))
        repo = TS.resolve_repo(self.db, main_checkout)
        MEM.associate_clone(self.db, clone, repo, actor="test")
        again = MEM.associate_clone(self.db, clone, repo, actor="test")
        self.assertFalse(again["changed"])
        count = self.db.execute("SELECT COUNT(*) c FROM repo_aliases").fetchone()["c"]
        self.assertEqual(count, 1)


class TestSchemaV6Repair(MemoryCase):
    """v5 was hardened in place during pre-merge review; databases stamped v5
    before the hardening batch (verified in the wild) lack the audit columns
    and the version short-circuit never repairs them. v6 must."""

    def _stamp_broken_intermediate_v5(self):
        """Reproduce the intermediate state: v5 schema present, repo_aliases
        in its original four-column shape, version stamped 5."""
        TS.migrate(self.db)
        self.db.execute("ALTER TABLE repo_aliases RENAME TO repo_aliases_rebuilt")
        self.db.execute("""CREATE TABLE repo_aliases (
            host TEXT, common_dir TEXT, repo_id TEXT, created_ts REAL,
            PRIMARY KEY (host, common_dir))""")
        self.db.execute("UPDATE meta SET value='5' WHERE key='schema_version'")
        self.db.commit()

    def test_broken_intermediate_v5_is_repaired(self):
        self._stamp_broken_intermediate_v5()
        TS.migrate(self.db)
        cols = [r[1] for r in self.db.execute("PRAGMA table_info(repo_aliases)").fetchall()]
        self.assertIn("actor", cols)
        self.assertIn("rationale", cols)
        self.assertEqual(TS.schema_version(self.db), TS.SCHEMA_VERSION)

    def test_repair_preserves_existing_alias_rows(self):
        self._stamp_broken_intermediate_v5()
        self.db.execute(
            "INSERT INTO repositories VALUES ('repo-x', 'h', '/common', 1.0)")
        self.db.execute(
            "INSERT INTO repo_aliases VALUES ('h', '/clone-common', 'repo-x', 2.0)")
        self.db.commit()
        TS.migrate(self.db)
        row = self.db.execute("SELECT * FROM repo_aliases WHERE repo_id='repo-x'").fetchone()
        self.assertIsNotNone(row, "pre-existing alias rows survive the repair")
        self.assertIsNone(row["actor"],
                          "rows recorded before the audit surface keep NULL provenance")

    def test_fresh_path_is_consistent(self):
        TS.migrate(self.db)
        cols = [r[1] for r in self.db.execute("PRAGMA table_info(repo_aliases)").fetchall()]
        self.assertIn("actor", cols)
        self.assertIn("rationale", cols)
        self.assertEqual(TS.schema_version(self.db), TS.SCHEMA_VERSION)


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
        MEM.associate_workspace(self.db, repo_a, "workspace-a", actor="test")
        MEM.associate_workspace(self.db, repo_b, "workspace-b", actor="test")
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
            ("les-a-ws", "workspace", ws_a), ("les-b-ws", "workspace", ws_b),
            ("les-global", "global", "global"),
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
        # repository+workspace+global: three visible active lessons each —
        # the foreign repo and workspace rows are structurally invisible
        self.assertEqual(counts_a.get("repository:active"), 1)
        self.assertEqual(counts_a.get("workspace:active"), 1)
        self.assertEqual(counts_a.get("global:active"), 1)
        self.assertEqual(sum(counts_a.values()), 3,
                         f"foreign lessons must not leak: {counts_a}")
        self.assertEqual(sum(counts_b.values()), 3,
                         f"foreign lessons must not leak: {counts_b}")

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
        MEM.associate_workspace(self.db, repo, "personal", actor="test")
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
        result = self.run_cli(["memory", "associate-clone", clone], cwd=main_checkout)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("bound", result.stdout)
        repo = TS.resolve_repo(self.db, main_checkout, register=False)
        self.assertEqual(TS.resolve_repo(self.db, clone, register=False), repo)


if __name__ == "__main__":
    unittest.main()
