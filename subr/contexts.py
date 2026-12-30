"""Context building: role briefs, token budgets, checkpoint fingerprints and
the worker result-artifact contract.

Token counting is a conservative chars-per-token estimate (no tokenizer in the
standard library); fingerprints come from git state, never file mtimes.
"""

import difflib
import hashlib
import json
import os
import stat
import subprocess

CHARS_PER_TOKEN = 4  # conservative for code+prose; overestimates tokens slightly
EPHEMERAL_PREFIXES = ("__pycache__/", ".pytest_cache/", "node_modules/",
                      "dist/", "build/", ".coverage", "coverage.xml", ".mypy_cache/")

RESULT_SCHEMA_VERSION = 1


def estimate_tokens(text):
    return max(1, len(text) // CHARS_PER_TOKEN + 1)


# --- checkpoints ---------------------------------------------------------------

def _git_bytes(path, *args):
    out = subprocess.run(["git", "-C", path] + list(args), capture_output=True, timeout=20)
    if out.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {out.stderr.decode(errors='replace')[:200]}")
    return out.stdout


def _git(path, *args):
    return _git_bytes(path, *args).decode(errors="surrogateescape")


def _ephemeral(relpath):
    parts = relpath.replace("\\", "/")
    return any(part in parts for part in EPHEMERAL_PREFIXES) or parts.endswith(".pyc")


def _display_relpath(relpath):
    """UTF-8-safe display form for a git path that may use surrogateescape."""
    return relpath.encode("utf-8", errors="surrogateescape").decode("utf-8", errors="replace")


def _has_prompt_unsafe_control_bytes(content):
    return any(byte < 32 and byte not in (9, 10, 13) for byte in content)


def canonical_checkout(path):
    """Resolve a checkout or any subdirectory to its real git worktree root.

    Checkout fingerprints and write boundaries are repository-wide. Running the
    CLI from a package subdirectory must not silently narrow either one.
    """
    top = _git(path, "rev-parse", "--show-toplevel").strip()
    real_top = os.path.realpath(top)
    if not os.path.isabs(top):
        raise RuntimeError(f"git checkout root is not absolute: {top!r}")
    return real_top


def git_write_paths(path):
    """Git metadata directories whose writes can mutate checkout semantics.

    Linked worktrees keep their gitdir and often their common object/ref store
    outside the visible checkout. Both must be inside a read-only write boundary.
    """
    root = canonical_checkout(path)
    gitdir = os.path.realpath(_git(root, "rev-parse", "--absolute-git-dir").strip())
    common = _git(root, "rev-parse", "--git-common-dir").strip()
    if not os.path.isabs(common):
        common = os.path.join(root, common)
    common = os.path.realpath(common)
    paths = []
    for item in (gitdir, common):
        if item not in paths:
            paths.append(item)
    return paths


def _untracked_paths(path):
    """NUL-delimited untracked paths, preserving whitespace and quotes exactly."""
    output = _git(path, "status", "--porcelain", "-z", "--untracked-files=all")
    return [entry[3:] for entry in output.split("\0") if entry.startswith("?? ")]


def checkpoint(path):
    """Fingerprint of a checkout: HEAD + staged/unstaged diff hashes + untracked
    non-ignored, non-ephemeral file contents, modes and symlink targets."""
    path = canonical_checkout(path)
    head = _git(path, "rev-parse", "HEAD").strip()
    unstaged = _git_bytes(path, "diff", "--no-ext-diff", "--no-textconv")
    staged = _git_bytes(path, "diff", "--cached", "--no-ext-diff", "--no-textconv")
    untracked = []
    for rel in _untracked_paths(path):
        if _ephemeral(rel):
            continue
        full = os.path.join(path, rel)
        try:
            info = os.lstat(full)
            if stat.S_ISLNK(info.st_mode):
                content = os.readlink(full).encode(errors="surrogateescape")
                kind = "symlink"
            elif stat.S_ISREG(info.st_mode):
                with open(full, "rb") as f:
                    content = f.read()
                kind = "file"
            else:
                content = b""
                kind = "special"
        except OSError as exc:
            raise RuntimeError(f"untracked checkout entry changed while fingerprinting: {rel}") from exc
        digest = hashlib.sha256(content).hexdigest()
        untracked.append((rel, digest, stat.S_IMODE(info.st_mode), kind))
    untracked.sort()
    h = hashlib.sha256()
    h.update(head.encode())
    h.update(b"\x00staged\x00")
    h.update(hashlib.sha256(staged).hexdigest().encode())
    h.update(b"\x00unstaged\x00")
    h.update(hashlib.sha256(unstaged).hexdigest().encode())
    for rel, digest, mode, kind in untracked:
        h.update(b"\x00file\x00" + rel.encode(errors="surrogateescape") + digest.encode() +
                 str(mode).encode() + kind.encode())
    return {
        "head": head,
        "fingerprint": h.hexdigest(),
        "staged_changes": bool(staged.strip()),
        "unstaged_changes": bool(unstaged.strip()),
        "untracked": [rel for rel, _, _, _ in untracked],
    }


def verify_checkpoint(path, expected):
    """Recompute and compare. Returns (ok, detail)."""
    try:
        current = checkpoint(path)
    except RuntimeError as exc:
        return False, f"cannot fingerprint checkout: {exc}"
    if current["head"] != expected.get("head"):
        return False, f"HEAD moved: expected {expected.get('head')}, found {current['head']}"
    if current["fingerprint"] != expected.get("fingerprint"):
        return False, "working tree differs from checkpoint"
    return True, "checkpoint matches"


def checkout_diff(path, base_rev=None):
    """Coordinator-computed review diff: tracked changes plus untracked files.

    Tracked changes are computed against base_rev (HEAD when omitted). Passing
    the task's initial head is essential for workers that commit their work:
    a clean checkout at the implementation head still has a reviewable diff
    from the task base. Review workers do not need shell access to reconstruct
    the diff. Binary or non-UTF8 content is lossily marked rather than trusted
    as clean.
    """
    path = canonical_checkout(path)
    base_rev = base_rev or "HEAD"
    out = subprocess.run(["git", "-C", path, "diff", "--no-ext-diff", "--no-textconv", "--find-renames", base_rev, "--"],
                         capture_output=True, timeout=30)
    if out.returncode != 0:
        raise RuntimeError(f"git diff failed: {out.stderr.decode(errors='replace')[:200]}")
    pieces = [out.stdout.decode(errors="replace")]
    for rel in _untracked_paths(path):
        if _ephemeral(rel):
            continue
        full = os.path.join(path, rel)
        display_rel = _display_relpath(rel)
        if os.path.islink(full):
            try:
                target = os.readlink(full)
            except OSError:
                continue
            pieces.append(f"diff --git a/dev/null b/{display_rel}\nnew file mode 120000\n"
                          f"symlink target: {target!r}\n")
            continue
        if not os.path.isfile(full):
            continue
        try:
            with open(full, "rb") as f:
                content = f.read()
        except OSError:
            continue
        if _has_prompt_unsafe_control_bytes(content):
            pieces.append(f"diff --git a/dev/null b/{display_rel}\nnew file\n"
                          f"(binary or control-character content, {len(content)} bytes; contents omitted)\n")
            continue
        text = content.decode(errors="replace")
        lines = text.splitlines(keepends=True)
        if lines:
            # normalized git-shaped header, matching the symlink/binary forms:
            # machine consumers key sections off diff --git boundaries
            pieces.append(f"diff --git a/dev/null b/{display_rel}\n" + "".join(
                difflib.unified_diff([], lines, fromfile="/dev/null",
                                     tofile="b/" + display_rel)))
        else:
            pieces.append(f"diff --git a/dev/null b/{display_rel}\nnew file\n(empty file)\n")
    diff = "\n".join(piece for piece in pieces if piece.strip())
    return diff or "(no diff: checkout matches HEAD)"


# --- briefs ---------------------------------------------------------------------

def brief_sections(task, role, evidence=None):
    """Ordered sections for a role brief. Each: (name, mandatory, text)."""
    evidence = evidence or {}
    sections = []
    sections.append(("task", True, f"Task: {task['request']}"))
    if task.get("level"):
        sections.append(("level", True, f"Complexity level: {task['level']}"))
    plan = evidence.get("plan")
    if plan and role in ("implement", "correct", "review"):
        sections.append(("plan", True, f"Accepted plan (revision {task.get('plan_revision', 0)}):\n{plan}"))
    decisions = evidence.get("decisions")
    if decisions:
        sections.append(("decisions", True, "Accepted decisions:\n" + decisions))
    failures = evidence.get("failures")
    if failures and role in ("research", "plan", "correct", "implement", "diagnose"):
        sections.append(("failed-attempts", True, "Previous failed attempts (do not repeat):\n" + failures))
    commands = evidence.get("validation_commands")
    if commands and role in ("implement", "correct"):
        sections.append(("validation", True, "Run these checks before claiming completion:\n" + commands))
    diff = evidence.get("diff")
    if diff and role == "review":
        sections.append(("diff", True, "Diff under review:\n" + diff))
    criteria = evidence.get("criteria")
    if criteria:
        sections.append(("criteria", True, "Acceptance criteria:\n" + criteria))
    checks = evidence.get("check_results")
    if checks and role == "review":
        sections.append(("check-results", True, "Validation results:\n" + checks))
    history = evidence.get("history")
    if history:
        # non-mandatory and last: every other section claims budget before
        # history, so overflow drops history first — bounded recall is the
        # lowest-priority brief content by spec, excluded entirely when the
        # budget cannot fit it rather than truncating mandatory context
        sections.append(("history", False, history))
    # reviewer independence: never include implementer self-assessment
    return sections


def assemble_brief(task, role, evidence=None, budget_tokens=14000, model_context=None,
                   output_reserve=4096):
    """Build a role brief within budget. Returns dict with text, tokens,
    omissions and fit status. Mandatory content is never truncated."""
    sections = brief_sections(task, role, evidence)
    budget = budget_tokens
    if model_context:
        budget = min(budget, model_context - output_reserve)
    included, omissions = [], []
    used = 0
    mandatory_overflow = False
    for name, mandatory, text in sections:
        cost = estimate_tokens(text)
        if used + cost <= budget:
            included.append((name, text))
            used += cost
        elif mandatory:
            # mandatory sections join anyway and flag overflow: caller reselects
            included.append((name, text))
            used += cost
            mandatory_overflow = True
        else:
            omissions.append(name)
    body = "\n\n".join(f"## {name}\n{text}" for name, text in included)
    return {
        "text": body, "tokens": used, "budget": budget,
        "omissions": omissions, "overflow": mandatory_overflow,
        "fit": not mandatory_overflow and used <= budget,
    }


# --- result artifacts -------------------------------------------------------------

REQUIRED_RESULT_FIELDS = {"schema_version", "task_id", "attempt_id", "phase",
                          "role", "status"}
RESULT_STATUSES = {"success", "failed", "blocked"}


def _blocking_finding(finding):
    if not isinstance(finding, dict):
        return False
    return (finding.get("blocking") is True or
            str(finding.get("severity", "")).lower() in {"blocker", "critical"})


def validate_result_artifact(data, task_id=None, attempt_id=None,
                             expected_phase=None, expected_role=None):
    """Validate a worker result artifact. Returns list of problems (empty = valid).

    Validation is deliberately strict about internal consistency: a worker may
    not claim success while reporting a failing mandatory check or a blocking
    finding.  Such artifacts are evidence of an unreliable result channel, not
    of completion.
    """
    problems = []
    if not isinstance(data, dict):
        return ["artifact is not a JSON object"]
    missing = REQUIRED_RESULT_FIELDS - set(data)
    if missing:
        problems.append(f"missing fields: {sorted(missing)}")
        return problems
    if data["schema_version"] != RESULT_SCHEMA_VERSION:
        problems.append(f"unsupported schema_version {data['schema_version']}")
    status = data.get("status")
    if not isinstance(status, str) or status not in RESULT_STATUSES:
        problems.append(f"status must be one of {sorted(RESULT_STATUSES)}")
    for key in ("task_id", "attempt_id", "phase", "role"):
        if not isinstance(data.get(key), str) or not data[key]:
            problems.append(f"{key} must be a non-empty string")
    if task_id and data["task_id"] != task_id:
        problems.append(f"task mismatch: artifact is for {data['task_id']}")
    if attempt_id and data["attempt_id"] != attempt_id:
        problems.append("attempt mismatch: artifact belongs to a different dispatch")
    if expected_phase and data["phase"] != expected_phase:
        problems.append(f"phase mismatch: expected {expected_phase}, artifact says {data['phase']}")
    if expected_role and data["role"] != expected_role:
        problems.append(f"role mismatch: expected {expected_role}, artifact says {data['role']}")
    list_fields = {}
    for key in ("decisions", "checks", "failures", "findings"):
        value = data.get(key, [])
        if not isinstance(value, list):
            problems.append(f"{key} must be a list")
            value = []
        list_fields[key] = value
    for check in list_fields["checks"]:
        if not isinstance(check, dict) or "name" not in check or "result" not in check:
            problems.append("each check needs name and result")
            break
        if check["result"] not in ("pass", "fail", "error", "skipped"):
            problems.append(f"check {check.get('name')}: invalid result")
            break
    if status == "success":
        failing = [str(c.get("name") or "unnamed") for c in list_fields["checks"]
                   if isinstance(c, dict) and c.get("result") in ("fail", "error")]
        if failing:
            problems.append("success contradicts failing check(s): " + ", ".join(failing))
        if any(_blocking_finding(f) for f in list_fields["findings"]):
            problems.append("success contradicts blocking finding(s)")
    return problems
