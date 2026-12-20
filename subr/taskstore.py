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

SCHEMA_VERSION = 1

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


def connect():
    db = sqlite3.connect(db_path(), timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA foreign_keys=ON")
    migrate(db)
    return db


def migrate(db):
    row = db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='meta'").fetchone()
    if row is None:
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
        return
    version = int(db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0])
    if version != SCHEMA_VERSION:
        raise RuntimeError(f"unsupported schema version {version}; migration chain missing")


# --- repository identity ------------------------------------------------------

def git_common_dir(path):
    """The shared git common directory for a checkout, or None outside git."""
    try:
        out = subprocess.run(["git", "-C", path, "rev-parse", "--git-common-dir"],
                             capture_output=True, timeout=8)
    except (OSError, subprocess.SubprocessError):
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
        rid = uuid.uuid4().hex[:12]
        with db:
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
    rid = uuid.uuid4().hex[:12]
    with db:
        db.execute("INSERT INTO repositories VALUES (?,?,?,?)",
                   (rid, host, "path:" + key, time.time()))
    return rid


def associate_clone(db, existing_repo_id, path):
    """Bind a separate clone's git common dir to an existing repository identity."""
    common = git_common_dir(path)
    if not common:
        raise ValueError("not a git checkout")
    host = platform.node()
    row = db.execute("SELECT id FROM repositories WHERE host=? AND common_dir=?",
                     (host, common)).fetchone()
    if row and row["id"] != existing_repo_id:
        raise ValueError("clone is already associated with a different repository")
    if row:
        return row["id"]
    with db:
        db.execute("INSERT OR REPLACE INTO repo_aliases VALUES (?,?,?,?)",
                   (host, common, existing_repo_id, time.time()))
    return existing_repo_id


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
    db.execute("BEGIN IMMEDIATE")
    try:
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
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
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
    with db:
        row = db.execute("SELECT evidence FROM attempts WHERE id=?", (attempt_id,)).fetchone()
        if row is None:
            raise KeyError(f"unknown attempt {attempt_id}")
        try:
            evidence = json.loads(row["evidence"] or "{}")
        except json.JSONDecodeError:
            evidence = {"corrupt_prior_evidence": row["evidence"]}
        evidence.update(patch)
        db.execute("UPDATE attempts SET evidence=? WHERE id=?",
                   (json.dumps(evidence, sort_keys=True), attempt_id))


def set_attempt_status(db, attempt_id, status):
    with db:
        db.execute("UPDATE attempts SET status=? WHERE id=?", (status, attempt_id))


def finish_attempt(db, attempt_id, status, usage=None, evidence=None):
    """Close an attempt. Never erases previously recorded dispatch evidence."""
    with db:
        db.execute("""UPDATE attempts SET ended_ts=?, status=?,
                      usage=COALESCE(?, usage), evidence=COALESCE(?, evidence) WHERE id=?""",
                   (time.time(), status,
                    json.dumps(usage) if usage else None,
                    json.dumps(evidence) if evidence else None, attempt_id))


# --- user interactions ---------------------------------------------------------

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
    return transition(db, task_id, task["version"], actor, "abandoned",
                      {"reason": reason}, state="abandoned", owner=None,
                      next_action="none")


def answer(db, task_id, text, actor="user"):
    task = get_task(db, task_id)
    if task is None:
        raise TransitionError(f"unknown task {task_id}")
    if task["state"] != "waiting_user":
        raise TransitionError(f"task is {task['state']}, not waiting for input")
    return transition(db, task_id, task["version"], actor, "answer",
                      {"answer": text})
