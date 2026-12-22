"""Durable orchestrator state: SQLite task records with transactional transitions.

Layout: <state_root>/orchestrator/orchestrator.sqlite3 plus evidence under
orchestrator/repositories/<repo-id>/tasks/<task-id>/. Only the coordinator
(this module) writes. Every transition verifies owner + version and records
its event atomically in one transaction.
"""

import json
import os
import platform
import sqlite3
import subprocess
import time
import uuid
from contextlib import closing

SCHEMA_VERSION = 10

ACTIVE_STATES = {"planned", "researching", "planning", "implementing", "validating",
                 "reviewing", "correcting", "diagnosing"}
HOLD_STATES = {"waiting_user", "deferred", "blocked"}
TERMINAL_STATES = {"complete", "abandoned"}
ALL_STATES = ACTIVE_STATES | HOLD_STATES | TERMINAL_STATES


def orch_root():
    """Orchestrator state directory per the design's two-tenant layout."""
    override = os.environ.get("SUBR_HOME")
    if override:
        root = os.path.join(override, "orchestrator")
    else:
        root = os.path.expanduser("~/.local/share/subr/orchestrator")
    os.makedirs(root, exist_ok=True)
    return root


def db_path():
    return os.path.join(orch_root(), "orchestrator.sqlite3")


class _write_transaction:
    """Composable immediate write transaction.

    sqlite3's ``with conn:`` commits even when nested inside an outer
    transaction, and a nested BEGIN is an error — neither composes. This
    helper opens BEGIN IMMEDIATE/COMMIT at the outermost level and composes
    nested units as SAVEPOINTs, so inner work stays atomic even when the
    outer transaction commits around it. A failed COMMIT still rolls back:
    deferred-constraint violations surface at commit time with the
    transaction still active, and leaving it open would poison every later
    composition on the connection.
    """

    def __init__(self, db):
        self.db = db

    def __enter__(self):
        self.nested = self.db.in_transaction
        self.savepoint = None
        if self.nested:
            self.savepoint = f"subr_sp_{id(self)}"
            self.db.execute(f"SAVEPOINT {self.savepoint}")
        else:
            self.db.execute("BEGIN IMMEDIATE")
        return self.db

    def __exit__(self, exc_type, exc, tb):
        if self.nested:
            try:
                if exc_type is not None:
                    self.db.execute(f"ROLLBACK TO {self.savepoint}")
            finally:
                self.db.execute(f"RELEASE {self.savepoint}")
            return False
        if exc_type is not None:
            if self.db.in_transaction:
                self.db.rollback()
            return False
        try:
            self.db.commit()
        except Exception:
            if self.db.in_transaction:
                self.db.rollback()
            raise
        return False


def write_transaction(db):
    return _write_transaction(db)


def connect():
    deadline = time.monotonic() + 10
    while True:
        db = sqlite3.connect(db_path(), timeout=10)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA foreign_keys=ON")
            migrate(db)
        except sqlite3.OperationalError as exc:
            db.close()
            locked = getattr(exc, "sqlite_errorcode", None) in (
                sqlite3.SQLITE_BUSY, getattr(sqlite3, "SQLITE_BUSY_SNAPSHOT", -1))
            if locked and time.monotonic() < deadline:
                time.sleep(0.05)
                continue
            raise
        except Exception:
            db.close()
            raise
        return db


def create_schema_v1(db):
    """Original execution-only schema. Kept as the base of the migration chain."""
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


def migrate_1_to_2(db):
    """Add capacity admission, reservation, quarantine and failover evidence."""
    db.execute("""CREATE TABLE capacity_admissions (
        id TEXT PRIMARY KEY,
        lineage_id TEXT NOT NULL,
        version INTEGER NOT NULL CHECK (version >= 1),
        task_id TEXT NOT NULL,
        attempt_id TEXT NOT NULL,
        role TEXT NOT NULL,
        agent TEXT NOT NULL,
        model TEXT NOT NULL,
        family TEXT NOT NULL,
        integration TEXT NOT NULL,
        quota_group TEXT NOT NULL,
        windows TEXT NOT NULL,
        probe_ts REAL NOT NULL,
        cost_estimate TEXT NOT NULL,
        alternatives TEXT NOT NULL,
        blockers TEXT NOT NULL,
        instruction_fingerprint TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('provisional','final','superseded','rejected')),
        created_ts REAL NOT NULL,
        superseded_by TEXT,
        UNIQUE (lineage_id, version),
        CHECK (superseded_by IS NULL OR superseded_by != id),
        FOREIGN KEY (task_id) REFERENCES tasks(id),
        FOREIGN KEY (attempt_id) REFERENCES attempts(id),
        FOREIGN KEY (superseded_by) REFERENCES capacity_admissions(id)
            DEFERRABLE INITIALLY DEFERRED)""")
    db.execute("""CREATE INDEX capacity_admissions_attempt_idx
        ON capacity_admissions (attempt_id, lineage_id, version)""")
    db.execute("""CREATE UNIQUE INDEX capacity_admissions_final_attempt_idx
        ON capacity_admissions (attempt_id) WHERE status='final'""")
    db.execute("""CREATE UNIQUE INDEX capacity_admissions_final_lineage_idx
        ON capacity_admissions (lineage_id) WHERE status='final'""")
    db.execute("""CREATE TABLE capacity_reservations (
        id TEXT PRIMARY KEY,
        admission_id TEXT NOT NULL,
        task_id TEXT NOT NULL,
        attempt_id TEXT NOT NULL,
        integration TEXT NOT NULL,
        quota_group TEXT NOT NULL,
        window TEXT NOT NULL,
        reserved_fraction REAL,
        exclusive INTEGER NOT NULL DEFAULT 0 CHECK (exclusive IN (0, 1)),
        status TEXT NOT NULL CHECK (status IN ('active','reconciled','released','human-resolved','superseded')),
        created_ts REAL NOT NULL,
        updated_ts REAL NOT NULL,
        evidence TEXT NOT NULL DEFAULT '{}',
        resolution TEXT,
        CHECK (reserved_fraction IS NULL OR (reserved_fraction > 0 AND reserved_fraction <= 1)),
        CHECK (exclusive = 1 OR reserved_fraction IS NOT NULL),
        UNIQUE (integration, quota_group, window, attempt_id),
        FOREIGN KEY (admission_id) REFERENCES capacity_admissions(id),
        FOREIGN KEY (task_id) REFERENCES tasks(id),
        FOREIGN KEY (attempt_id) REFERENCES attempts(id))""")
    db.execute("""CREATE INDEX capacity_reservations_group_idx
        ON capacity_reservations (integration, quota_group, window, status)""")
    db.execute("""CREATE TABLE quota_observations (
        id TEXT PRIMARY KEY,
        integration TEXT NOT NULL,
        quota_group TEXT NOT NULL,
        window TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('exhaustion','recovery','lift','human-resolution')),
        observed_ts REAL NOT NULL,
        reset_ts REAL,
        evidence TEXT NOT NULL,
        created_ts REAL NOT NULL)""")
    db.execute("""CREATE INDEX quota_observations_group_idx
        ON quota_observations (integration, quota_group, window, observed_ts)""")
    db.execute("""CREATE TABLE failover_lineage (
        id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL,
        phase TEXT NOT NULL,
        role TEXT NOT NULL,
        exhausted_attempt_id TEXT NOT NULL,
        replacement_attempt_id TEXT,
        failover_index INTEGER NOT NULL CHECK (failover_index >= 1),
        status TEXT NOT NULL CHECK (status IN ('pending','dispatched','deferred','exhausted','abandoned')),
        evidence TEXT NOT NULL,
        created_ts REAL NOT NULL,
        updated_ts REAL NOT NULL,
        UNIQUE (task_id, phase, failover_index),
        UNIQUE (exhausted_attempt_id),
        UNIQUE (replacement_attempt_id),
        CHECK (replacement_attempt_id IS NULL OR replacement_attempt_id != exhausted_attempt_id),
        FOREIGN KEY (task_id) REFERENCES tasks(id),
        FOREIGN KEY (exhausted_attempt_id) REFERENCES attempts(id),
        FOREIGN KEY (replacement_attempt_id) REFERENCES attempts(id))""")


def migrate_2_to_3(db):
    """Add provider usage observations: raw counters keyed by attempt/session."""
    db.execute("""CREATE TABLE usage_observations (
        id TEXT PRIMARY KEY,
        attempt_id TEXT NOT NULL,
        integration TEXT NOT NULL,
        quota_group TEXT,
        session_identity TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('partial','terminal-cumulative')),
        counters TEXT NOT NULL,
        conversion TEXT NOT NULL CHECK (conversion IN ('pending','normalized','unconverted')),
        normalized TEXT,
        observed_ts REAL NOT NULL,
        superseded_by TEXT,
        created_ts REAL NOT NULL,
        UNIQUE (attempt_id, session_identity, kind),
        CHECK (superseded_by IS NULL OR superseded_by != id),
        FOREIGN KEY (attempt_id) REFERENCES attempts(id))""")
    db.execute("""CREATE INDEX idx_usage_observations_attempt
        ON usage_observations(attempt_id)""")


def migrate_3_to_4(db):
    """Add review coverage records: machine-readable exact bindings of completed
    reviews, the chain substrate for frontier review conservation."""
    db.execute("""CREATE TABLE review_coverage (
        id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL,
        attempt_id TEXT NOT NULL,
        role TEXT NOT NULL,
        agent TEXT,
        model TEXT,
        family TEXT,
        revision TEXT NOT NULL,
        scope TEXT NOT NULL CHECK (scope IN ('full','focused-delta','lower-cost-independent')),
        files_reviewed TEXT NOT NULL,
        coverage TEXT,
        chain TEXT,
        blocking_findings TEXT,
        findings_count INTEGER NOT NULL DEFAULT 0,
        blocking_count INTEGER NOT NULL DEFAULT 0,
        created_ts REAL NOT NULL,
        FOREIGN KEY (attempt_id) REFERENCES attempts(id))""")
    db.execute("""CREATE INDEX idx_review_coverage_task
        ON review_coverage(task_id, created_ts)""")


def migrate_4_to_5(db):
    """Add orchestrator memory: scope hierarchy, canonical lesson rows,
    promotion records and configurable retention. Memory is advisory only —
    no row here ever authorizes actions, proves completion or replaces
    checkpoints."""
    db.execute("""CREATE TABLE workspaces (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL UNIQUE,
        created_ts REAL NOT NULL)""")
    # one workspace per repository at most: membership rows are insert-only
    # so the row itself is the recorded action (actor, rationale, timestamp)
    db.execute("""CREATE TABLE workspace_members (
        workspace_id TEXT NOT NULL,
        repo_id TEXT NOT NULL UNIQUE,
        actor TEXT,
        rationale TEXT,
        created_ts REAL NOT NULL,
        PRIMARY KEY (workspace_id, repo_id),
        FOREIGN KEY (workspace_id) REFERENCES workspaces(id),
        FOREIGN KEY (repo_id) REFERENCES repositories(id))""")
    db.execute("""CREATE TABLE lessons (
        id TEXT PRIMARY KEY,
        scope TEXT NOT NULL CHECK (scope IN ('task','repository','workspace','global')),
        scope_key TEXT NOT NULL,
        repo_id TEXT,
        task_id TEXT,
        phase TEXT,
        revision TEXT,
        kind TEXT NOT NULL,
        content TEXT NOT NULL,
        claim_key TEXT,
        claim_value TEXT,
        evidence_ref TEXT,
        status TEXT NOT NULL CHECK (status IN ('candidate','active','withdrawn','superseded')),
        supersedes TEXT CHECK (supersedes IS NULL OR supersedes != id),
        created_ts REAL NOT NULL,
        withdrawn_ts REAL,
        version INTEGER NOT NULL DEFAULT 1,
        FOREIGN KEY (repo_id) REFERENCES repositories(id),
        FOREIGN KEY (task_id) REFERENCES tasks(id),
        FOREIGN KEY (supersedes) REFERENCES lessons(id))""")
    db.execute("""CREATE INDEX idx_lessons_scope
        ON lessons(scope, scope_key, status)""")
    db.execute("""CREATE INDEX idx_lessons_task
        ON lessons(task_id, created_ts)""")
    # promotion rows are the complete decision record: proposals, approvals,
    # rejections (rejection memory — the same lesson is never re-proposed) and
    # withdrawals all live here with actor, rationale and timestamps
    db.execute("""CREATE TABLE promotions (
        id TEXT PRIMARY KEY,
        lesson_id TEXT NOT NULL,
        from_scope TEXT NOT NULL CHECK (from_scope IN ('task','repository','workspace','global')),
        to_scope TEXT NOT NULL CHECK (to_scope IN ('task','repository','workspace','global')),
        status TEXT NOT NULL CHECK (status IN ('proposed','approved','rejected','withdrawn')),
        actor TEXT,
        rationale TEXT,
        created_ts REAL NOT NULL,
        decided_ts REAL,
        FOREIGN KEY (lesson_id) REFERENCES lessons(id))""")
    db.execute("""CREATE INDEX idx_promotions_lesson
        ON promotions(lesson_id, created_ts)""")
    db.execute("""CREATE TABLE retention_config (
        scope TEXT NOT NULL,
        artifact_type TEXT NOT NULL,
        retention_days REAL CHECK (retention_days IS NULL OR retention_days >= 0),
        updated_ts REAL NOT NULL,
        PRIMARY KEY (scope, artifact_type))""")
    # seeded defaults: transient artifacts expire 30 days after archival per
    # the spec; the wildcard row is the fallback when no exact (scope, type)
    # row exists. retention_days NULL means never expires.
    db.execute("""INSERT INTO retention_config VALUES ('*', 'transient', 30, 0)""")



def migrate_5_to_6(db):
    """Clone associations are recorded actions: the spec requires every memory
    management action to carry timestamp and rationale, but repo_aliases
    predates the audit surface. v5 was hardened in place during pre-merge
    review, so databases stamped v5 before the hardening batch (verified to
    exist) lack these columns and the version short-circuit would never repair
    them — introspect rather than assume. Positional inserts into this table
    are broken-by-design from here: always name the columns.

    Asymmetry note: the v5 CHECK constraints (promotion scopes, supersedes
    self-reference, retention_days) exist only in databases created at the
    final v5 shape — sqlite cannot ALTER constraints onto existing tables
    without rebuilds, and the write paths validate regardless, so intermediate
    databases carry the deficit harmlessly."""
    cols = {r["name"] for r in db.execute("PRAGMA table_info(repo_aliases)").fetchall()}
    if "actor" not in cols:
        db.execute("ALTER TABLE repo_aliases ADD COLUMN actor TEXT")
    if "rationale" not in cols:
        db.execute("ALTER TABLE repo_aliases ADD COLUMN rationale TEXT")


def migrate_6_to_7(db):
    """Consolidation and retention machinery.

    artifacts: execution artifacts classified at archival time — transient
    intermediate output expires per retention policy; outcomes, decisions and
    evidence references never do. expires_at is stamped once at archival and
    never rewritten: retention policy changes apply only to future archives,
    so there is no update path for it anywhere in the write surface.

    consolidations: one row per task — the idempotency key. consolidation
    retried after a crash or invoked twice is a no-op success, because the
    marker row and all the work commit in the same transaction or not at all.

    Intermediate-state note: column additions introspect because v7 was amended
    during pre-merge review; table creations deliberately do not — an artifacts
    table stamped by an intermediate build could lack the final CHECK constraint,
    and IF NOT EXISTS would keep the wrong shape silently. a crash there is loud
    and correct: no such database is known to exist, and any that surfaces needs
    operator-attended repair, not silent shape drift.

    lessons.content_hash: rejection memory must survive re-retention, which
    mints a new lesson id by design — identity for "do not propose this again"
    is the content, not the row."""
    db.execute("""CREATE TABLE artifacts (
        id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL,
        repo_id TEXT NOT NULL,
        artifact_type TEXT NOT NULL CHECK (artifact_type IN ('transient','outcome','decision','evidence')),
        ref TEXT NOT NULL,
        scope TEXT NOT NULL CHECK (scope IN ('task','repository','workspace','global')),
        expires_at REAL CHECK (artifact_type = 'transient' OR expires_at IS NULL),
        archived_ts REAL NOT NULL,
        actor TEXT,
        created_ts REAL NOT NULL,
        FOREIGN KEY (task_id) REFERENCES tasks(id),
        FOREIGN KEY (repo_id) REFERENCES repositories(id))""")
    db.execute("""CREATE INDEX idx_artifacts_expiry
        ON artifacts(expires_at) WHERE expires_at IS NOT NULL""")
    db.execute("""CREATE INDEX idx_artifacts_task
        ON artifacts(task_id, created_ts)""")
    db.execute("""CREATE TABLE consolidations (
        task_id TEXT PRIMARY KEY,
        consolidated_ts REAL NOT NULL,
        actor TEXT,
        detail TEXT,
        FOREIGN KEY (task_id) REFERENCES tasks(id))""")
    # v7 was amended repeatedly during pre-merge review — introspect every
    # column addition rather than assume, so a database stamped v7 by ANY
    # intermediate build still receives what the final shape requires
    lesson_cols = {r["name"] for r in db.execute("PRAGMA table_info(lessons)").fetchall()}
    if "content_hash" not in lesson_cols:
        db.execute("ALTER TABLE lessons ADD COLUMN content_hash TEXT")
    # rows written before the column existed must not key rejection-memory joins
    # as NULL — NULL never equals NULL in SQL, so memory would silently fail open
    import hashlib as _hl  # local import: migrations stay dependency-free at module load
    for row in db.execute("SELECT id, content FROM lessons WHERE content_hash IS NULL").fetchall():
        db.execute("UPDATE lessons SET content_hash=? WHERE id=?",
                   (_hl.sha256(row["content"].encode("utf-8")).hexdigest(), row["id"]))
    if "withdrawn_actor" not in lesson_cols:
        db.execute("ALTER TABLE lessons ADD COLUMN withdrawn_actor TEXT")
    if "withdrawn_rationale" not in lesson_cols:
        db.execute("ALTER TABLE lessons ADD COLUMN withdrawn_rationale TEXT")
    # which target a promotion decision applied to — the workspace id or the
    # global literal. without it rejection memory cannot tell one workspace's
    # decision from another's, and isolation leaks across unrelated workspaces
    promo_cols = {r["name"] for r in db.execute("PRAGMA table_info(promotions)").fetchall()}
    if "target_key" not in promo_cols:
        db.execute("ALTER TABLE promotions ADD COLUMN target_key TEXT")
    if "actor" not in lesson_cols:
        db.execute("ALTER TABLE lessons ADD COLUMN actor TEXT")
    if "rationale" not in lesson_cols:
        db.execute("ALTER TABLE lessons ADD COLUMN rationale TEXT")
    # backfill target_key for rows written before the column existed: the
    # workspace a rejection targeted is derivable through the lesson's repo
    # membership in almost every real case, and an approximate target is
    # strictly better than NULL — NULL never matches the memory query, so
    # unkeyed rows fail open and forget the user's rejection entirely
    db.execute("""UPDATE promotions SET target_key = (
        SELECT CASE promotions.to_scope
            WHEN 'global' THEN 'global'
            WHEN 'repository' THEN COALESCE(lessons.repo_id,
                CASE WHEN lessons.scope='repository' THEN lessons.scope_key END)
            WHEN 'workspace' THEN (SELECT wm.workspace_id FROM workspace_members wm
                WHERE wm.repo_id = COALESCE(lessons.repo_id,
                    CASE WHEN lessons.scope='repository' THEN lessons.scope_key END) LIMIT 1)
            ELSE NULL END
        FROM lessons WHERE lessons.id = promotions.lesson_id)
        WHERE target_key IS NULL""")
    # false-positive exclusions are per-case recorded decisions: exact content
    # hash plus the exact pattern class that false-fired, with actor and
    # rationale. a matching row suppresses that finding for that content only —
    # never the pattern class broadly, never other content
    db.execute("""CREATE TABLE secret_exclusions (
        content_hash TEXT NOT NULL,
        pattern_class TEXT NOT NULL,
        actor TEXT,
        rationale TEXT,
        created_ts REAL NOT NULL,
        PRIMARY KEY (content_hash, pattern_class))""")



def migrate_7_to_8(db):
    """Recall indexing: the FTS5 derived index over lesson content.

    The index is NEVER canonical — lessons rows are — so shape drift is
    repaired by rebuild rather than preserved by IF NOT EXISTS: a virtual
    table stamped by any intermediate build is dropped and recreated, and
    every canonical row re-indexed. This is the v7 introspection lesson
    applied to a table whose derived nature makes the correct repair trivial.

    FTS5 itself is optional in sqlite builds. Where it is missing the chain
    still advances — recall degrades to scoped local records per the spec's
    fallback instead of bricking every database on that host."""
    row = db.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='lessons_fts'").fetchone()
    if row is not None:
        try:
            cols = {r["name"] for r in db.execute("PRAGMA table_info(lessons_fts)").fetchall()}
        except sqlite3.OperationalError:
            # an fts5 virtual table on a build WITHOUT fts5 cannot even be
            # introspected — the migration must degrade, not crash the chain:
            # treat as wrong shape, best-effort drop (which may itself fail
            # without the module), and let the create attempt below determine
            # the end state. queries against a surviving unusable table fail
            # into the scoped-records fallback either way
            cols = set()
        # the shape is everything recall depends on: the indexed columns, the
        # porter stemmer (a non-stemming index answers different matches than
        # recall promises) and the fts5 module itself — a plain table wearing
        # this name passes the column check but can never answer MATCH
        stemmed = bool(row["sql"] and "porter" in row["sql"].lower())
        is_fts = bool(row["sql"] and "using fts5" in row["sql"].lower())
        if not {"lesson_id", "content", "kind", "phase"} <= cols or not stemmed or not is_fts:
            # wrong shape: the index is derived — drop and rebuild, never
            # silently keep a shape recall cannot query
            try:
                db.execute("DROP TABLE lessons_fts")
                row = None
            except sqlite3.OperationalError:
                # undroppable without the module — leave it; recall degrades
                # through its own error handling and the create below no-ops
                return
    if row is None:
        try:
            db.execute("""CREATE VIRTUAL TABLE lessons_fts USING fts5(
                lesson_id UNINDEXED, content, kind, phase,
                tokenize='porter unicode61')""")
        except sqlite3.OperationalError:
            return  # no FTS5 in this build — the scoped-records fallback covers recall
    # backfill is idempotent-shaped: rows already indexed (by an intermediate
    # build with the correct shape) are not duplicated. content is immutable
    # per lesson id, so existence of the id is the whole question
    db.execute("""INSERT INTO lessons_fts (lesson_id, content, kind, phase)
        SELECT l.id, l.content, l.kind, COALESCE(l.phase, '') FROM lessons l
        WHERE NOT EXISTS (SELECT 1 FROM lessons_fts f WHERE f.lesson_id = l.id)""")


def migrate_8_to_9(db):
    """Optional Hindsight adapter bookkeeping: per-lesson remote publication state.

    The table is pure bookkeeping for the opt-in adapter — canonical truth
    stays in lessons rows exactly as before. One row per lesson the adapter
    has attempted to mirror, keyed by lesson id; the reconciliation pass
    derives work by diffing canonical state against these rows, so the rows
    themselves are never load-bearing for correctness, only for failure
    detail and audit. Introspecting guard per the v7 lesson: databases that
    passed through an intermediate build may carry a wrong-shaped table, and
    bookkeeping rows are safe to rebuild because reconciliation rederives
    every entry from canonical lessons state."""
    row = db.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='remote_publications'").fetchone()
    if row is not None:
        cols = {r["name"] for r in db.execute("PRAGMA table_info(remote_publications)").fetchall()}
        if not {"lesson_id", "bank", "state", "published_version", "detail",
                "created_ts", "updated_ts"} <= cols:
            # wrong shape from an intermediate build: the contents are
            # rederivable bookkeeping, so drop and recreate rather than
            # silently keeping a shape the adapter cannot write
            db.execute("DROP TABLE remote_publications")
            row = None
    if row is None:
        db.execute("""CREATE TABLE remote_publications (
            lesson_id TEXT PRIMARY KEY REFERENCES lessons(id),
            bank TEXT NOT NULL,
            state TEXT NOT NULL CHECK (state IN ('published','failed','withdrawn')),
            published_version INTEGER,
            detail TEXT,
            created_ts REAL NOT NULL,
            updated_ts REAL NOT NULL)""")


def migrate_9_to_10(db):
    """Structured claims on lessons: optional machine-checkable (claim_key,
    claim_value) metadata backing cross-scope conflict detection and stale
    provider-fact exclusion. Nullable and additive — free-text lessons carry
    no claims and behave exactly as before; the columns are the honest
    mechanism because contradiction detection over free text is NLP a
    deterministic coordinator cannot do, and a heuristic pretending otherwise
    would be theater. Guard per the v7 lesson: intermediate builds may already
    carry one or both columns."""
    cols = {r["name"] for r in db.execute("PRAGMA table_info(lessons)").fetchall()}
    if "claim_key" not in cols:
        db.execute("ALTER TABLE lessons ADD COLUMN claim_key TEXT")
    if "claim_value" not in cols:
        db.execute("ALTER TABLE lessons ADD COLUMN claim_value TEXT")


MIGRATIONS = {
    2: migrate_1_to_2,
    3: migrate_2_to_3,
    4: migrate_3_to_4,
    5: migrate_4_to_5,
    6: migrate_5_to_6,
    7: migrate_6_to_7,
    8: migrate_7_to_8,
    9: migrate_8_to_9,
    10: migrate_9_to_10,
}


def schema_version(db):
    row = db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    if row is None:
        raise RuntimeError("orchestrator schema meta row is missing")
    return int(row[0])


def schema_write(db, write):
    """Run schema DDL and its version update in one explicit transaction."""
    if db.in_transaction:
        raise RuntimeError("schema migration cannot run inside an outer transaction")
    try:
        db.execute("BEGIN IMMEDIATE")
        result = write(db)
        db.commit()
        return result
    except Exception:
        if db.in_transaction:
            db.rollback()
        raise


def _migration_step(db):
    """Apply at most one schema step after re-reading state inside the write lock."""
    row = db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='meta'").fetchone()
    if row is None:
        create_schema_v1(db)
        return "created"
    version = schema_version(db)
    if version == SCHEMA_VERSION:
        return "current"
    if version > SCHEMA_VERSION:
        raise RuntimeError(f"unsupported schema version {version}")
    migration = MIGRATIONS.get(version + 1)
    if migration is None:
        raise RuntimeError(f"unsupported schema version {version}; migration chain missing")
    migration(db)
    db.execute("UPDATE meta SET value=? WHERE key='schema_version'",
               (str(version + 1),))
    return "migrated"


def migrate(db):
    row = db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='meta'").fetchone()
    if row is not None:
        version = schema_version(db)
        if version == SCHEMA_VERSION:
            return
        if version > SCHEMA_VERSION:
            raise RuntimeError(f"unsupported schema version {version}")
    while True:
        outcome = schema_write(db, _migration_step)
        if outcome == "current":
            return

# --- repository identity ------------------------------------------------------

def git_common_dir(path):
    """The shared git common directory for a checkout, or None outside git."""
    if not isinstance(path, str) or "\x00" in path:
        # embedded NUL is never a valid path — fail soft rather than leak the
        # subprocess layer's raw ValueError to callers expecting a checkout-or-None
        return None
    try:
        out = subprocess.run(["git", "-C", path, "rev-parse", "--git-common-dir"],
                             capture_output=True, timeout=8)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    common = out.stdout.decode().strip()
    if not common:
        return None
    if not os.path.isabs(common):
        common = os.path.normpath(os.path.join(path, common))
    return os.path.realpath(common)


def resolve_repo(db, path, register=True):
    """Repository identity for a checkout: Orca repo id or a locally registered
    UUID bound to the shared git common directory. Read-only when register=False."""
    if not isinstance(path, str) or not path.strip() or "\x00" in path:
        # fail closed at the store boundary too, not just in memory entry
        # points: empty would implicitly resolve the cwd, non-strings and NUL
        # leak raw TypeError/ValueError out of the os.path layer below
        if register:
            raise ValueError("path must be a non-empty string without embedded NUL bytes")
        return None
    common = git_common_dir(path)
    host = platform.node()
    if common:
        alias = db.execute("SELECT repo_id FROM repo_aliases WHERE host=? AND common_dir=?",
                           (host, common)).fetchone()
        if alias:
            return alias["repo_id"]
        row = db.execute("SELECT id FROM repositories WHERE host=? AND common_dir=?",
                         (host, common)).fetchone()
        if row:
            return row["id"]
        if not register:
            return None
        with write_transaction(db):
            # re-check under the write lock: the outer SELECT raced any
            # concurrent registration of this same checkout, and duplicate
            # rows would split tasks and lessons across unstable identities —
            # the corruption class insert-only identity exists to prevent
            row = db.execute("SELECT id FROM repositories WHERE host=? AND common_dir=?",
                             (host, common)).fetchone()
            if row:
                return row["id"]
            rid = uuid.uuid4().hex[:12]
            db.execute("INSERT INTO repositories VALUES (?,?,?,?)",
                       (rid, host, common, time.time()))
            return rid
    # outside git: key by absolute path
    key = os.path.realpath(path)
    row = db.execute("SELECT id FROM repositories WHERE host=? AND common_dir=?",
                     (host, "path:" + key)).fetchone()
    if row:
        return row["id"]
    if not register:
        return None
    with write_transaction(db):
        # same serialized re-check as the git branch above
        row = db.execute("SELECT id FROM repositories WHERE host=? AND common_dir=?",
                         (host, "path:" + key)).fetchone()
        if row:
            return row["id"]
        rid = uuid.uuid4().hex[:12]
        db.execute("INSERT INTO repositories VALUES (?,?,?,?)",
                   (rid, host, "path:" + key, time.time()))
        return rid


# --- tasks --------------------------------------------------------------------

def new_task_id():
    return "task-" + uuid.uuid4().hex[:8]


def create_task(db, repo_id, request, level=None, base_revision=None):
    tid = new_task_id()
    now = time.time()
    with db:
        db.execute("""INSERT INTO tasks
            (id, repo_id, request, level, state, phase, owner, next_action,
             base_revision, working_revision, version, created_ts, updated_ts)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (tid, repo_id, request, level, "planned", "planned", None, "plan",
             base_revision, base_revision, 1, now, now))
        db.execute("INSERT INTO events (task_id, ts, kind, actor, data) VALUES (?,?,?,?,?)",
                   (tid, now, "created", "coordinator", json.dumps({"request": request})))
    return tid


class TransitionError(RuntimeError):
    pass


def transition(db, task_id, expected_version, actor, kind, data=None, **fields):
    """Atomically verify version, record the event and advance state.
    Raises TransitionError on stale version or missing task."""
    allowed = {"state", "phase", "owner", "next_action", "working_revision",
               "plan_revision", "approved_plan_revision", "corrections_total",
               "failure_counts", "post_diagnosis_used", "level", "return_phase"}
    updates = {k: v for k, v in fields.items() if k in allowed}
    now = time.time()

    def work():
        row = db.execute("SELECT version FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            raise TransitionError(f"unknown task {task_id}")
        if row["version"] != expected_version:
            raise TransitionError(
                f"stale version: expected {expected_version}, actual {row['version']}")
        sets = ", ".join(f"{k}=?" for k in list(updates) + ["version", "updated_ts"])
        vals = list(updates.values()) + [row["version"] + 1, now, task_id]
        db.execute(f"UPDATE tasks SET {sets} WHERE id=?", vals)
        db.execute("INSERT INTO events (task_id, ts, kind, actor, data) VALUES (?,?,?,?,?)",
                   (task_id, now, kind, actor, json.dumps(data or {})))

    with write_transaction(db):
        work()
    return expected_version + 1


def get_task(db, task_id):
    row = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if row is None:
        return None
    task = dict(row)
    task["failure_counts"] = json.loads(task.get("failure_counts") or "{}")
    return task


def list_tasks(db, include_terminal=False):
    q = "SELECT * FROM tasks"
    if not include_terminal:
        q += " WHERE state NOT IN ('complete','abandoned')"
    return [dict(r) for r in db.execute(q + " ORDER BY updated_ts DESC").fetchall()]


def record_attempt(db, task_id, attempt_id, phase, role, agent, model, evidence=None):
    """Persist the attempt id and dispatch evidence before any launcher is invoked."""
    with db:
        db.execute("""INSERT INTO attempts (id, task_id, phase, role, agent, model, started_ts, status, evidence)
                      VALUES (?,?,?,?,?,?,?,?,?)""",
                   (attempt_id, task_id, phase, role, agent, model, time.time(), "dispatched",
                    json.dumps(evidence or {}, sort_keys=True)))


def update_attempt_evidence(db, attempt_id, patch):
    """Merge evidence keys into an attempt without erasing prior evidence."""
    with write_transaction(db):
        row = db.execute("SELECT evidence FROM attempts WHERE id=?", (attempt_id,)).fetchone()
        if row is None:
            raise KeyError(f"unknown attempt {attempt_id}")
        try:
            evidence = json.loads(row["evidence"] or "{}")
        except json.JSONDecodeError:
            evidence = {"corrupt_prior_evidence": row["evidence"]}
        evidence.update(patch)
        # a terminal close is immutable: evidence enrichment racing a concurrent
        # close must never mutate the closed record — the close either merged
        # this write (write landed first) or the write is obsolete
        db.execute("UPDATE attempts SET evidence=? WHERE id=? AND ended_ts IS NULL",
                   (json.dumps(evidence, sort_keys=True), attempt_id))


def set_attempt_status(db, attempt_id, status):
    with write_transaction(db):
        db.execute("UPDATE attempts SET status=? WHERE id=?", (status, attempt_id))


def finish_attempt(db, attempt_id, status, usage=None, evidence=None):
    """Close an attempt. Never erases previously recorded dispatch evidence."""
    with write_transaction(db):
        db.execute("""UPDATE attempts SET ended_ts=?, status=?,
                      usage=COALESCE(?, usage), evidence=COALESCE(?, evidence) WHERE id=?""",
                   (time.time(), status,
                    json.dumps(usage) if usage else None,
                    json.dumps(evidence) if evidence else None, attempt_id))


# --- user interactions ---------------------------------------------------------

def capacity_approval_state(db, task_id):
    """Return the latest required/approved capacity-approval event pair.

    The approval is meaningful only when it occurs after the requirement and
    copies the exact role/instruction fingerprint that was presented.
    """
    rows = db.execute(
        "SELECT id, kind, data FROM events WHERE task_id=? "
        "AND kind IN ('capacity-approval-required','capacity-approved') "
        "ORDER BY id DESC", (task_id,)).fetchall()
    required = None
    approved = None
    for row in rows:
        data = json.loads(row["data"] or "{}")
        item = {"id": row["id"], "data": data}
        if row["kind"] == "capacity-approval-required" and required is None:
            required = item
        elif row["kind"] == "capacity-approved" and approved is None:
            approved = item
    if required is None:
        return None
    if approved is not None and approved["id"] < required["id"]:
        approved = None
    return {"required": required, "approved": approved}


def approve_capacity(db, task_id, actor="user"):
    """Approve one exact phase/cost/fingerprint capacity decision."""
    task = get_task(db, task_id)
    if task is None:
        raise TransitionError(f"unknown task {task_id}")
    if task["state"] != "waiting_user":
        raise TransitionError(f"task is {task['state']}, not waiting for approval")
    state = capacity_approval_state(db, task_id)
    if state is None:
        raise TransitionError("task is not waiting for capacity approval")
    if state["approved"] is not None:
        raise TransitionError("capacity approval is already recorded")
    required = state["required"]["data"]
    data = {
        "required_event": state["required"]["id"],
        "role": required.get("role"),
        "instruction_fingerprint": required.get("instruction_fingerprint"),
        "capacity_cost_fingerprint": required.get("capacity_cost_fingerprint"),
        "cost_class": required.get("cost_class"),
        "estimated_total_tokens": required.get("estimated_total_tokens"),
        "band": required.get("band"),
        "remaining_fraction": required.get("remaining_fraction"),
        "agent": required.get("agent"),
        "model": required.get("model"),
        "quota_group": required.get("quota_group"),
    }
    return transition(db, task_id, task["version"], actor, "capacity-approved", data)


def approve_plan(db, task_id, actor="user"):
    task = get_task(db, task_id)
    if task is None:
        raise TransitionError(f"unknown task {task_id}")
    if task["state"] != "waiting_user":
        raise TransitionError(f"task is {task['state']}, not waiting for approval")
    return transition(db, task_id, task["version"], actor, "plan-approved",
                      {"plan_revision": task["plan_revision"]},
                      approved_plan_revision=task["plan_revision"])


def abandon(db, task_id, actor="user", reason=None):
    task = get_task(db, task_id)
    if task is None:
        raise TransitionError(f"unknown task {task_id}")
    if task["state"] in TERMINAL_STATES:
        raise TransitionError(f"task already {task['state']}")
    # the state transition and the lineage flip commit atomically: open
    # failover chain links end with the task, whoever the caller is.
    # abandonment never releases active or ambiguous reservations and never
    # refunds the bounded failover count, but the lineage rows must not stay
    # open forever. Composes with any surrounding write transaction.
    with write_transaction(db):
        result = transition(db, task_id, task["version"], actor, "abandoned",
                            {"reason": reason}, state="abandoned", owner=None,
                            next_action="none")
        now = time.time()
        db.execute("""UPDATE failover_lineage SET status='abandoned', updated_ts=?
            WHERE task_id=? AND status IN ('pending','dispatched','deferred')""",
            (now, task_id))
    return result


def record_review_coverage(db, record):
    """Persist one machine-readable review coverage record. Called inside the
    close transaction so coverage and the close commit atomically. The record
    is immutable evidence: conservation only ever reads it."""
    with write_transaction(db):
        db.execute("""INSERT INTO review_coverage
            (id, task_id, attempt_id, role, agent, model, family, revision, scope,
             files_reviewed, coverage, chain, blocking_findings, findings_count,
             blocking_count, created_ts)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (record["id"], record["task_id"], record["attempt_id"], record["role"],
             record.get("agent"), record.get("model"), record.get("family"),
             json.dumps(record["revision"], sort_keys=True), record["scope"],
             json.dumps(record.get("files_reviewed") or [], sort_keys=True),
             json.dumps(record.get("coverage"), sort_keys=True)
             if record.get("coverage") is not None else None,
             json.dumps(record.get("chain") or [], sort_keys=True),
             json.dumps(record.get("blocking_findings") or [], sort_keys=True),
             int(record.get("findings_count") or 0),
             int(record.get("blocking_count") or 0),
             record.get("created_ts") or time.time()))


def review_coverage_for_task(db, task_id):
    """All coverage records for a task as decoded dicts, oldest first. Rows
    whose stored JSON is undecodable surface as malformed records — callers
    treat them as absent coverage and escalate rather than trust them."""
    rows = db.execute("""SELECT * FROM review_coverage WHERE task_id=?
        ORDER BY created_ts, id""", (task_id,)).fetchall()
    out = []
    for row in rows:
        rec = {"id": row["id"], "task_id": row["task_id"], "attempt_id": row["attempt_id"],
               "role": row["role"], "agent": row["agent"], "model": row["model"],
               "family": row["family"], "scope": row["scope"],
               "findings_count": row["findings_count"], "blocking_count": row["blocking_count"],
               "created_ts": row["created_ts"]}
        for key, col in (("revision", "revision"), ("files_reviewed", "files_reviewed"),
                         ("coverage", "coverage"), ("chain", "chain"),
                         ("blocking_findings", "blocking_findings")):
            try:
                rec[key] = json.loads(row[col]) if row[col] is not None else None
            except (TypeError, json.JSONDecodeError):
                rec[key] = None
        out.append(rec)
    return out


def answer(db, task_id, text, actor="user"):
    task = get_task(db, task_id)
    if task is None:
        raise TransitionError(f"unknown task {task_id}")
    if task["state"] != "waiting_user":
        raise TransitionError(f"task is {task['state']}, not waiting for input")
    return transition(db, task_id, task["version"], actor, "answer",
                      {"answer": text})
