"""Orchestrator memory: scoped long-term knowledge with strict isolation.

Memory is advisory only — no lesson row ever authorizes actions, proves
completion or replaces checkpoints. The local SQLite row is canonical;
everything else (FTS5 indexes, optional Hindsight banks) is a derived copy.

Scopes: task < repository < workspace < global. Narrower scopes control
within their boundary. Workspace scope is shared only across explicitly
associated repositories; cross-workspace isolation is structural, never
conventional. Repository identity follows the shared git common directory,
so a repository and its worktrees share tasks and lessons automatically;
separate clones bind to one identity only through an explicit recorded alias.
"""

import os
import platform
import time
import uuid

from .taskstore import git_common_dir, resolve_repo, write_transaction

SCOPES = ("task", "repository", "workspace", "global")
SCOPE_RANK = {scope: index for index, scope in enumerate(SCOPES)}


class MemoryError(RuntimeError):
    """Memory operation refused: malformed input, isolation violation or
    conflicting durable evidence. Memory failures never degrade silently."""


def _nonempty_str(value):
    return isinstance(value, str) and bool(value.strip())


def _check_path(path):
    """Path entry-point validation: embedded NUL is never valid in any path
    and the os/subprocess layers leak raw ValueError for it — fail closed with
    MemoryError before any of that machinery engages."""
    if not _nonempty_str(path):
        raise MemoryError("path must be a non-empty string")
    if "\x00" in path:
        raise MemoryError("path contains an embedded NUL byte — never valid in any filesystem path")


def new_lesson_id():
    """Stable lesson ids are minted once and never reused — re-retention after
    withdrawal mints a fresh id rather than resurrecting the old one."""
    return "les-" + uuid.uuid4().hex[:16]


def new_promotion_id():
    return "pro-" + uuid.uuid4().hex[:16]


def resolve_workspace(db, repo_id):
    """The workspace a repository is explicitly associated with, or None.
    Workspace sharing never happens without this recorded membership."""
    row = db.execute("""SELECT w.* FROM workspaces w
        JOIN workspace_members m ON m.workspace_id = w.id
        WHERE m.repo_id=?""", (repo_id,)).fetchone()
    return row


def get_or_create_workspace(db, name, now=None):
    """Workspaces are user-level repository groupings keyed by name.

    Self-transacting so direct callers get the same atomicity as the
    association path; composes as a savepoint when nested. A concurrent
    same-name creation surfaces as the unique constraint, never a duplicate."""
    now = time.time() if now is None else now
    if not _nonempty_str(name):
        raise MemoryError("workspace name must be a non-empty string")
    with write_transaction(db):
        row = db.execute("SELECT * FROM workspaces WHERE name=?", (name.strip(),)).fetchone()
        if row is not None:
            return row["id"], False
        wid = "wsp-" + uuid.uuid4().hex[:12]
        db.execute("INSERT INTO workspaces VALUES (?,?,?)", (wid, name.strip(), now))
        return wid, True


def associate_workspace(db, repo_id, name, actor=None, rationale=None, now=None):
    """Bind a repository to a workspace, recorded with actor and rationale.

    Insert-only membership: re-associating the same workspace is an idempotent
    success, but binding to a different workspace is refused — silent rebinds
    would rewrite isolation boundaries without a recorded decision. There is
    no unbind path in this surface by design; cross-workspace sharing must
    never become casual."""
    now = time.time() if now is None else now

    def work():
        if not _nonempty_str(repo_id):
            raise MemoryError("repo_id must be a non-empty string")
        repo = db.execute("SELECT id FROM repositories WHERE id=?", (repo_id,)).fetchone()
        if repo is None:
            raise MemoryError(f"unknown repository {repo_id!r}; resolve it through a checkout first")
        wid, _created = get_or_create_workspace(db, name, now=now)
        existing = db.execute(
            "SELECT * FROM workspace_members WHERE repo_id=?", (repo_id,)).fetchone()
        if existing is not None:
            if existing["workspace_id"] == wid:
                return {"workspace_id": wid, "changed": False,
                        "detail": "already associated; idempotent re-association"}
            raise MemoryError(
                f"repository is already associated with workspace {existing['workspace_id']!r}; "
                "rebinding across workspaces is refused because it would rewrite an isolation "
                "boundary without an explicit withdrawal path")
        db.execute("INSERT INTO workspace_members VALUES (?,?,?,?,?)",
                   (wid, repo_id, actor, rationale, now))
        return {"workspace_id": wid, "changed": True,
                "detail": f"repository associated with workspace {name.strip()!r}"}

    with write_transaction(db):
        return work()


def associate_clone(db, path, repo_id, actor=None, rationale=None, now=None):
    """Bind a separate clone's git common directory to an existing repository
    identity, so both checkouts share tasks and lessons.

    Records a repo_aliases row — insert-only, so the row itself is the
    recorded action. Conflicts fail closed: a common directory already bound
    to a different identity is never silently rebound, and a directory that
    already resolves to this same identity (worktree or redundant alias) is
    reported as a no-op rather than duplicated."""
    now = time.time() if now is None else now
    if not _nonempty_str(repo_id):
        raise MemoryError("repo_id must be a non-empty string")
    repo = db.execute("SELECT * FROM repositories WHERE id=?", (repo_id,)).fetchone()
    if repo is None:
        raise MemoryError(f"unknown repository {repo_id!r}")
    if not repo["common_dir"] or repo["common_dir"].startswith("path:"):
        raise MemoryError(
            f"repository {repo_id!r} is not git-backed — binding a git clone to a non-git "
            "identity is meaningless, and the insert-only alias could never be undone")
    _check_path(path)
    common = git_common_dir(path) if os.path.isdir(path) else None
    if not common:
        raise MemoryError(f"{path!r} is not a git checkout; clone association needs the shared "
                          "git common directory")
    host = platform.node()

    def work():
        if host == repo["host"] and common == repo["common_dir"]:
            return {"changed": False, "common_dir": common,
                    "detail": "already the repository's own common directory; worktrees share "
                              "identity without an alias"}
        direct = db.execute("SELECT id FROM repositories WHERE host=? AND common_dir=?",
                            (host, common)).fetchone()
        if direct is not None:
            if direct["id"] == repo_id:
                return {"changed": False, "common_dir": common,
                        "detail": "clone already resolves to this identity"}
            raise MemoryError(
                f"{common!r} is already registered as repository {direct['id']!r}; "
                "refusing to rebind durable identity — task and lesson history would merge "
                "across what may be unrelated repositories")
        alias = db.execute("SELECT * FROM repo_aliases WHERE host=? AND common_dir=?",
                           (host, common)).fetchone()
        if alias is not None:
            if alias["repo_id"] == repo_id:
                return {"changed": False, "common_dir": common,
                        "detail": "alias already recorded; idempotent re-association"}
            raise MemoryError(
                f"{common!r} is already aliased to repository {alias['repo_id']!r}; "
                "refusing to rebind durable identity")
        db.execute("INSERT INTO repo_aliases (host, common_dir, repo_id, created_ts, actor, rationale)"
                   " VALUES (?,?,?,?,?,?)",
                   (host, common, repo_id, now, actor, rationale))
        return {"changed": True, "common_dir": common,
                "detail": f"clone bound to repository identity {repo_id!r}"}

    # conflict validation and the insert must serialize together: a concurrent
    # binder must never slip between the check and the write
    with write_transaction(db):
        return work()


def scope_rank(scope):
    """Narrower scopes rank lower and control within their boundary."""
    if not isinstance(scope, str) or scope not in SCOPE_RANK:
        raise MemoryError(f"unknown memory scope {scope!r}")
    return SCOPE_RANK[scope]


def validate_scope_key(db, scope, scope_key):
    """Scope keys must resolve to real durable entities — a lesson in a scope
    that identifies nothing is corruption, never a weakly-scoped lesson."""
    if scope == "global":
        if scope_key != "global":
            raise MemoryError("global scope has exactly one identity: 'global'")
        return
    if not _nonempty_str(scope_key):
        raise MemoryError(f"{scope} scope key must be a non-empty string")
    if scope == "task":
        row = db.execute("SELECT id FROM tasks WHERE id=?", (scope_key,)).fetchone()
        if row is None:
            raise MemoryError(f"task scope key {scope_key!r} does not resolve to a task")
        return
    if scope == "repository":
        row = db.execute("SELECT id FROM repositories WHERE id=?", (scope_key,)).fetchone()
        if row is None:
            raise MemoryError(f"repository scope key {scope_key!r} does not resolve to a repository")
        return
    if scope == "workspace":
        row = db.execute("SELECT id FROM workspaces WHERE id=?", (scope_key,)).fetchone()
        if row is None:
            raise MemoryError(f"workspace scope key {scope_key!r} does not resolve to a workspace")
        return
    raise MemoryError(f"unknown memory scope {scope!r}")


def identity_report(db, path):
    """How a checkout resolves through the memory identity chain: repository
    identity (direct or through a recorded alias), workspace membership, and
    lesson counts per scope. Purely advisory — reads never mutate."""
    _check_path(path)
    repo_id = resolve_repo(db, path, register=False)
    report = {"path": os.path.realpath(path),
              "common_dir": git_common_dir(path),
              "repo_id": repo_id, "resolution": None, "workspace": None, "lessons": {}}
    if repo_id is None:
        report["resolution"] = "unregistered"
        return report
    repo = db.execute("SELECT * FROM repositories WHERE id=?", (repo_id,)).fetchone()
    if report["common_dir"] is None:
        # outside git there are no aliases — clone association requires the
        # shared git common directory — so registration is always direct
        report["resolution"] = "direct"
    elif (repo is not None and repo["host"] == platform.node()
          and repo["common_dir"] == report["common_dir"]):
        report["resolution"] = "direct"
    else:
        report["resolution"] = "alias"
    workspace = resolve_workspace(db, repo_id)
    if workspace is not None:
        members = db.execute(
            "SELECT COUNT(*) c FROM workspace_members WHERE workspace_id=?",
            (workspace["id"],)).fetchone()["c"]
        report["workspace"] = {"id": workspace["id"], "name": workspace["name"],
                               "member_count": members}
    rows = db.execute("""SELECT scope, status, COUNT(*) c FROM lessons
        WHERE (scope='repository' AND scope_key=?)
           OR (scope='workspace' AND scope_key=?)
           OR scope='global'
        GROUP BY scope, status""",
        (repo_id, workspace["id"] if workspace else None)).fetchall()
    for row in rows:
        report["lessons"][f"{row['scope']}:{row['status']}"] = row["c"]
    return report
