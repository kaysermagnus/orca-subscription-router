"""Frontier review conservation: deliberate review-scope selection.

Pure logic for binding reviews to exact revisions, computing deltas between
revisions, classifying the smallest review scope satisfying the assurance
floor, and validating worker-reported coverage manifests. Nothing here touches
the network, provider CLIs or the database; callers wire the decisions into
dispatch and close paths.

The assurance floor is conjunctive: required reviewer tier, family
independence and final-revision coverage. Scope reduction never skips
re-review of a changed revision and never weakens tier, independence,
evidence binding or blocking rules. Prior artifacts count only when
machine-readable and exactly bound; empty or excluded production selections
are not clean coverage.
"""

import hashlib
import os
import posixpath
import stat
import re

# tier ordering for floor enforcement: local < swe < frontier
TIER_RANK = {"local": 0, "swe": 1, "frontier": 2}

SCOPES = {"full", "focused-delta", "lower-cost-independent"}

# A production delta within these bounds is eligible for focused-delta review;
# larger deltas escalate to full. These are cost heuristics only — the
# fail-safe direction (larger scope) is always permitted.
FOCUSED_MAX_FILES = 5
FOCUSED_MAX_LINES = 400

# Effort target substituted for lower-cost-independent review when the tier
# floor permits reduction. Frontier targets never reduce: the floor forbids
# below-frontier reviewers for high/critical work regardless of scope.
DEFAULT_LOWER_COST_EFFORT = "medium"
SWE_EFFORTS = ["flash", "low", "medium", "high", "xhigh", "max"]

NO_DIFF_SENTINEL = "(no diff: checkout matches HEAD)"


def tier_of_target(target):
    """The assurance tier implied by a matrix review target."""
    if not isinstance(target, str):
        return "local"
    if target.startswith("frontier"):
        return "frontier"
    if target.startswith("swe:"):
        return "swe"
    return "local"


def floor_permits_candidate(required_target, candidate_tier, candidate_family=None,
                            planner_family=None, independent_required=False):
    """Conjunctive assurance floor: tier and family independence.

    Returns (ok, reason). A candidate below the required target's tier never
    satisfies the floor, whatever the scope; a same-family candidate never
    satisfies independence when independence is required.
    """
    required_tier = tier_of_target(required_target)
    if TIER_RANK.get(candidate_tier, 0) < TIER_RANK[required_tier]:
        return False, (f"candidate tier {candidate_tier} is below the required "
                       f"{required_tier} tier")
    if independent_required and planner_family and candidate_family == planner_family:
        return False, (f"candidate family {candidate_family} is the planner family; "
                       "critical review requires family independence")
    return True, None


def lower_cost_target(required_target, effort=None):
    """The reduced-effort review target for lower-cost-independent scope.

    None when the floor forbids reduction: frontier targets (high/critical)
    never reduce below frontier, whatever the scope. Within the swe tier the
    reduction is bounded by the configured effort and never exceeds the
    original effort.
    """
    if tier_of_target(required_target) != "swe":
        return None
    want = effort if effort in SWE_EFFORTS else DEFAULT_LOWER_COST_EFFORT
    try:
        original = SWE_EFFORTS.index(required_target.split(":", 1)[1])
    except ValueError:
        original = len(SWE_EFFORTS) - 1
    if SWE_EFFORTS.index(want) >= original:
        return None  # no reduction available; the original target stands
    return "swe:" + want


# --- revision binding ----------------------------------------------------------

def _unquote_git_path(token):
    """Decode one git-diff path token, handling C-style quoting."""
    if len(token) >= 2 and token.startswith('"') and token.endswith('"'):
        body = token[1:-1]
        out = []
        i = 0
        while i < len(body):
            ch = body[i]
            if ch == "\\" and i + 1 < len(body):
                nxt = body[i + 1]
                if nxt in "\\\"":
                    out.append(nxt)
                    i += 2
                    continue
                if nxt == "n":
                    out.append("\n")
                    i += 2
                    continue
                if nxt == "t":
                    out.append("\t")
                    i += 2
                    continue
                if nxt.isdigit() and i + 3 < len(body):
                    try:
                        out.append(chr(int(body[i + 1:i + 4], 8)))
                        i += 4
                        continue
                    except ValueError:
                        pass
                out.append(nxt)
                i += 2
                continue
            out.append(ch)
            i += 1
        return "".join(out)
    return token


def split_diff_sections(diff_text):
    """Split a coordinator-computed diff into {post-image path: section text}.

    The coordinator diff carries git-generated sections (``diff --git a/X b/Y``)
    and normalized untracked-file sections (``diff --git a/dev/null b/Y``).
    Sections are collected as a list and keyed only after each section's own
    metadata is parsed: merging on the provisional header token can collapse
    two different files into one entry and silently drop content. Unparseable
    section headers are keyed by their raw text so no content is silently
    lost; such keys never match real paths and therefore never count as bound
    coverage.
    """
    raw_sections = []
    current_lines = None

    header_re = re.compile(
        r'^diff --git ("(?:[^"\\]|\\.)*?"|"[^"]*"|\S+) ("(?:[^"\\]|\\.)*?"|"[^"]*"|\S+)$')
    for line in diff_text.splitlines(keepends=True):
        if line.startswith("diff --git "):
            if current_lines is not None:
                raw_sections.append("".join(current_lines))
            current_lines = [line]
        elif current_lines is not None:
            current_lines.append(line)
        # content before the first section header carries no binding and is dropped
    if current_lines is not None:
        raw_sections.append("".join(current_lines))

    def _clean_path_token(raw):
        """The path payload of a +++/---/rename line: strip the trailing newline
        and exactly one trailing tab delimiter git appends as an end-of-name
        marker. Never whitespace-strip: trailing spaces are legal filename
        bytes and stripping them corrupts the binding."""
        text = raw.rstrip("\n")
        if text.endswith("\t"):
            text = text[:-1]
        return text

    def _strip_prefix(token):
        unquoted = _unquote_git_path(token) if token.startswith('"') else token
        if unquoted.startswith("b/") or unquoted.startswith("a/"):
            return unquoted[2:]
        return unquoted

    def key_section(text, provisional):
        # the section's own file headers are authoritative: they carry the
        # path as the rest of the line and cannot truncate on ASCII spaces
        # the way the diff --git token parse does. The scan stops at the
        # first hunk header — added or deleted hunk lines can themselves
        # start with '+++ ' or '--- ' and must never overwrite the key.
        plus = minus = rename_to = copy_to = None
        for textline in text.splitlines()[:20]:
            if textline.startswith("@@ "):
                break
            if textline.startswith("+++ "):
                plus = _clean_path_token(textline[4:])
            elif textline.startswith("--- "):
                minus = _clean_path_token(textline[4:])
            elif textline.startswith("rename to "):
                rename_to = _clean_path_token(textline[len("rename to "):])
            elif textline.startswith("copy to "):
                copy_to = _clean_path_token(textline[len("copy to "):])
        for candidate in (plus, minus):
            if candidate and candidate != "/dev/null":
                return _strip_prefix(candidate)
        # headerless sections (pure renames/copies, mode-only changes, binary
        # content) carry no +++/--- lines; the rename/copy metadata is the
        # exact post-image path
        for candidate in (rename_to, copy_to):
            if candidate:
                # rename/copy metadata carries the bare post-image path with no
                # a/ or b/ prefix — stripping one would corrupt files literally
                # named b/x or a/x
                return _unquote_git_path(candidate) if candidate.startswith('"') else candidate
        # binary sections name both sides in the marker line:
        #   'Binary files a/P and b/P differ'     — modified binary
        #   'Binary files /dev/null and b/P differ' — added binary
        #   'Binary files a/P and /dev/null differ' — deleted binary
        # the modified shape is positional, not pattern-based: both sides are
        # the same path, so len(P) solves exactly. Names containing the
        # separator itself parse correctly, and non-conforming payloads cannot
        # produce a key at all.
        for textline in text.splitlines()[:20]:
            if not textline.startswith("Binary files ") or not textline.endswith(" differ"):
                continue
            payload = textline[len("Binary files "):-len(" differ")]
            sep = " and b/"
            if payload.startswith("/dev/null" + sep):
                # added binary, unquoted: the separator already consumed the
                # b/ prefix, so the rest of the line IS the post-image path.
                # quoted added binaries never reach here — '"b/P"' does not
                # match the unquoted separator, and header_re keys them first
                post = payload[len("/dev/null" + sep):]
                if post:
                    return post
                continue
            # modified shape first: payload = 'a/' + P + sep + P solves len(P)
            # exactly, and must precede the deleted branch so a path ending in
            # ' and /dev/null' cannot preempt correct symmetric parsing
            remainder = len(payload) - 2 - len(sep)
            if remainder > 0 and remainder % 2 == 0:
                plen = remainder // 2
                pre_raw = payload[2:2 + plen]
                sep_at = payload[2 + plen:2 + plen + len(sep)]
                post_raw = payload[2 + plen + len(sep):]
                if (payload.startswith("a/") and sep_at == sep
                        and len(post_raw) == plen and pre_raw == post_raw and pre_raw):
                    decoded = _unquote_git_path(post_raw) if post_raw.startswith('"') else post_raw
                    return decoded
            if payload.endswith(" and /dev/null"):
                # deleted binary — accept only the exact shapes git emits:
                # unquoted 'a/P' or C-quoted '"a/P"'. Foreign synthetic lines
                # without the a/ marker cannot fabricate keys here
                pre = payload[:-len(" and /dev/null")]
                if pre.startswith("a/") and len(pre) > 2:
                    return pre[2:]
                if pre.startswith('"a/') and pre.endswith('"') and len(pre) > 4:
                    return _strip_prefix(pre)
                continue
        return provisional

    sections = {}
    for text in raw_sections:
        first_line = text.splitlines()[0] if text.splitlines() else ""
        match = header_re.match(first_line)
        b_token = match.group(2) if match else None
        if first_line.startswith("diff --git a/dev/null b/"):
            # normalized untracked-file sections carry the post-image path as
            # the whole rest of the line, unquoted — truncating at spaces
            # would lose the file entirely, and unquoting would corrupt names
            # literally wrapped in double quotes
            rest = first_line[len("diff --git a/dev/null b/"):].rstrip("\n")
            if rest:
                provisional = rest
            else:
                provisional = "(unparseable:" + first_line.strip()[:60] + ")"
        elif b_token is not None and b_token.startswith('"'):
            unquoted = _unquote_git_path(b_token)
            provisional = unquoted[2:] if unquoted.startswith("b/") else unquoted
        elif b_token is not None and b_token.startswith("b/") and " " not in b_token:
            provisional = _unquote_git_path(b_token[2:])
        else:
            provisional = "(unparseable:" + first_line.strip()[:60] + ")"
        key = key_section(text, provisional)
        if key in sections:
            # identical final keys: concatenate rather than overwrite so no
            # reviewed content is silently dropped
            sections[key] += "\n" + text
        else:
            sections[key] = text
    return sections


def _hash_file(checkout, relpath):
    """Content+mode binding of the file's current state, or a state marker dict.

    The permission mode is part of the binding: a mode-only change on a
    production script (chmod +x) is a production change, and content-only
    hashing would render it invisible to the delta. Symlink targets hash as
    bytes so surrogateescape names cannot raise."""
    full = os.path.join(checkout, relpath)
    try:
        if os.path.islink(full):
            try:
                target = os.readlink(full)
            except OSError:
                return {"state": "unreadable"}
            return {"sha256": hashlib.sha256(b"symlink:" + os.fsencode(target)).hexdigest()}
        if not os.path.isfile(full):
            return {"state": "absent"}
        mode = stat.S_IMODE(os.lstat(full).st_mode)
        with open(full, "rb") as f:
            content = f.read()
        digest = hashlib.sha256(content).hexdigest()
        return {"sha256": digest, "mode": mode}
    except OSError:
        return {"state": "unreadable"}


def compute_revision(diff_text, checkout):
    """Bind a review dispatch to the exact revision under review.

    Returns {"diff_sha256": ..., "files": {path: {"sha256": ...}|{"state": ...}}}.
    The file manifest keys are the post-image paths in the diff; values are
    content hashes read from the checkout at dispatch time. Files absent from
    the checkout (deletions) carry a state marker, as do unreadable files —
    both fail closed in coverage exactness.
    """
    sections = split_diff_sections(diff_text) if diff_text != NO_DIFF_SENTINEL else {}
    files = {}
    for path in sections:
        if path.startswith("(unparseable:"):
            # never silently drop a section: an unbindable path is evidence
            # something changed that cannot be exactly reviewed, and the state
            # marker fails closed — exactly_covered never matches it, the delta
            # always carries it, and classification treats it as production
            files[path] = {"state": "unparseable-section"}
            continue
        files[path] = _hash_file(checkout, path)
    return {
        "diff_sha256": hashlib.sha256(diff_text.encode()).hexdigest(),
        "files": files,
    }


# --- path classification -------------------------------------------------------

def classify_path(path):
    """production | tests | docs. Unknown shapes are production: misclassifying
    a document as production costs scope, misclassifying production as tests
    would skip required review — the fail-safe direction is production."""
    if not isinstance(path, str) or not path:
        return "production"
    if path.startswith("(unparseable:"):
        # sentinel keys are truncated header lines, not paths — classifying
        # their content can land in tests/docs and silently unscope production
        return "production"
    # strip only navigation './' prefixes — never bare leading dots, which are
    # part of dotfile NAMES (.github/... must not become github/...)
    norm = path.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    base = norm.rsplit("/", 1)[-1].lower()
    parts = norm.lower().split("/")
    if parts[0] in ("tests", "test", "testing", "spec", "specs", "fixtures"):
        return "tests"
    if "tests" in parts[:-1] or "test" in parts[:-1]:
        return "tests"
    if base.startswith("test_") or base.endswith(("_test.py", "_test.go", "_test.rs",
                                                 ".test.js", ".test.ts", ".test.jsx",
                                                 ".test.tsx", "_spec.rb", ".spec.js",
                                                 ".spec.ts")):
        return "tests"
    if base.endswith((".md", ".rst", ".adoc")) or parts[0] in ("docs", "doc"):
        return "docs"
    if base in ("readme", "license", "licence", "changelog", "notice", "authors"):
        return "docs"
    return "production"


# --- deltas and coverage -------------------------------------------------------

def compute_delta(base_files, current_files):
    """Entries {path, kind} for paths whose state differs between two revision
    file manifests. kind is added | removed | changed. Malformed inputs yield
    no entries — callers treat missing data as escalation, never as coverage."""
    entries = []
    if not isinstance(base_files, dict) or not isinstance(current_files, dict):
        return entries
    for path in sorted(set(base_files) | set(current_files)):
        in_base = path in base_files
        in_current = path in current_files
        if in_base and not in_current:
            entries.append({"path": path, "kind": "removed"})
        elif in_current and not in_base:
            entries.append({"path": path, "kind": "added"})
        elif base_files[path] != current_files[path]:
            entries.append({"path": path, "kind": "changed"})
    return entries


def file_content_key(entry):
    """The comparable content key of one manifest entry; state markers included.

    Entries carrying a mode bind it conjunctively; entries written before modes
    were bound simply never match mode-carrying keys, which fails closed toward
    full review exactly once per upgrade."""
    if not isinstance(entry, dict):
        return None
    if "sha256" in entry:
        key = "sha256:" + entry["sha256"]
        if isinstance(entry.get("mode"), int) and not isinstance(entry.get("mode"), bool):
            key += "+mode:" + format(entry["mode"], "o")
        return key
    if isinstance(entry.get("state"), str):
        return "state:" + entry["state"]
    return None


def exactly_covered(path, current_entry, records):
    """True when some machine-readable coverage record reviewed this path at
    exactly its current content. Content-exactness is conjunctive: the record
    must list the path among its reviewed files AND bind the same content key.
    Unreadable/unhashable entries never match — they fail closed."""
    key = file_content_key(current_entry)
    if key is None or key.startswith("state:"):
        return False
    for rec in records:
        if not usable_record(rec):
            continue
        reviewed = rec.get("files_reviewed") or []
        if path not in reviewed:
            continue
        rec_files = (rec.get("revision") or {}).get("files") or {}
        if file_content_key(rec_files.get(path)) == key:
            return True
    return False


def record_tier_satisfies(rec, required_target):
    """Whether a coverage record's reviewer tier satisfies the required target.

    Chain evidence is only as strong as the reviewer that produced it: files
    reviewed by a lower tier never satisfy a higher-tier review requirement.
    The record binds the matrix target it was dispatched under; missing or
    malformed bindings fail closed — the record is not usable for reduction.
    """
    coverage = rec.get("coverage") if isinstance(rec.get("coverage"), dict) else {}
    bound = coverage.get("matrix_target")
    if not isinstance(bound, str) or not bound:
        return False
    if required_target == "frontier-independent" and bound != "frontier-independent":
        # independence is conjunctive with tier: a review dispatched under the
        # plain frontier target may share the planner's family, and tier rank
        # says nothing about it. Only evidence produced under the independent
        # target itself satisfies the independent requirement.
        return False
    try:
        return TIER_RANK.get(tier_of_target(bound), 0) >= TIER_RANK[tier_of_target(required_target)]
    except KeyError:
        return False


def usable_record(rec):
    """Machine-readable exact binding, or nothing. A record missing its
    revision binding, file manifest, scope or reviewed-files list is not
    coverage — the spec escalates rather than trusts it."""
    if not isinstance(rec, dict):
        return False
    revision = rec.get("revision")
    if not isinstance(revision, dict):
        return False
    if not isinstance(revision.get("diff_sha256"), str) or not revision["diff_sha256"]:
        return False
    if not isinstance(revision.get("files"), dict):
        return False
    if rec.get("scope") not in SCOPES:
        return False
    if not isinstance(rec.get("files_reviewed"), list):
        return False
    return True


def is_blocking_finding(finding):
    """Blocking semantics consistent with contexts._blocking_finding: the boolean
    or a blocker/critical severity. Anything weaker drops critical findings out
    of carry-forward and coverage validation — a silent weakening of blocking
    rules across correction cycles."""
    if not isinstance(finding, dict):
        return False
    return (finding.get("blocking") is True or
            str(finding.get("severity", "")).lower() in {"blocker", "critical"})


# --- scope classification ------------------------------------------------------

def classify_review_scope(level_review_target, records, current_revision,
                          validation_ok, config, current_diff_text=None,
                          independent_required=False):
    """Select the smallest review scope satisfying the assurance floor.

    level_review_target: the matrix review target for the task level
    ("frontier", "frontier-independent", "swe:max", ...).
    records: coverage records for the task, any order; malformed ones are ignored.
    current_revision: compute_revision output for the dispatch under consideration.
    validation_ok: execution evidence validating the current revision exists.
    config: the review_conservation policy object.
    current_diff_text: the exact diff under review, for delta sizing.
    independent_required: the matrix independence flag for this level.

    Never returns a scope weaker than the floor permits; every reduction path
    is gated on exact machine-readable coverage, and any doubt escalates.
    """
    config = config if isinstance(config, dict) else {}
    allow_focused = config.get("allow_focused_delta", True)
    allow_lower = config.get("allow_lower_cost_independent", True)
    current_files = (current_revision or {}).get("files") or {}

    decision = {
        "scope": "full",
        "rationale": "no usable prior coverage",
        "base_coverage_id": None,
        "review_files": sorted(current_files),
        "delta_kinds": {},
        "chain_carried_files": [],
        "open_findings": [],
        "target_override": None,
    }

    usable = [r for r in (records or [])
              if usable_record(r) and record_tier_satisfies(r, level_review_target)]
    if not usable:
        return decision
    usable.sort(key=lambda r: r.get("created_ts") or 0)
    base = usable[-1]
    decision["base_coverage_id"] = base.get("id")
    decision["contributing_coverage_ids"] = [r.get("id") for r in usable if r.get("id")]

    # open blocking findings the next review must verify resolved; carrying
    # them is what prevents scope reduction from weakening blocking rules
    open_findings = []
    for rec in usable:
        for finding in rec.get("blocking_findings") or []:
            # records store only blocking findings by construction — trusting
            # the record's own judgment is the design, and re-filtering would
            # silently drop obligations whose markers aged or vary in shape
            # a blocking obligation must never drop for malformed content: an
            # empty summary carries as a placeholder, because weakening
            # blocking rules is exactly what conservation exists to prevent
            if isinstance(finding, dict):
                summary = finding.get("summary")
                if not (isinstance(summary, str) and summary.strip()):
                    summary = "(blocking finding without a summary)"
                open_findings.append({
                    "summary": str(summary)[:300],
                    "path": finding.get("path"),
                    "coverage_id": rec.get("id"),
                })
    decision["open_findings"] = open_findings

    base_files = (base.get("revision") or {}).get("files") or {}
    delta = compute_delta(base_files, current_files)
    decision["delta_kinds"] = {e["path"]: e["kind"] for e in delta}

    # coverage exactness for unchanged production files: anything the chain
    # does not exactly cover escalates the review — zero comments on excluded
    # or never-reviewed production files are not coverage
    delta_paths = {e["path"] for e in delta}
    production_current = sorted(p for p in current_files if classify_path(p) == "production")
    uncovered = [p for p in production_current
                 if p not in delta_paths and not exactly_covered(p, current_files[p], usable)]
    if uncovered:
        decision["rationale"] = ("prior coverage does not exactly cover production files: "
                                 + ", ".join(uncovered[:5]))
        return decision

    production_delta = [e for e in delta if classify_path(e["path"]) == "production"]
    other_delta = [e for e in delta if classify_path(e["path"]) != "production"]
    finding_paths = sorted({normalize_manifest_path(f["path"]) for f in open_findings
                            if isinstance(f.get("path"), str) and f["path"].strip()
                            and normalize_manifest_path(f["path"])})
    has_unbound_findings = any(
        not (isinstance(f.get("path"), str) and f["path"].strip()
             and normalize_manifest_path(f["path"]))
        for f in open_findings)
    if has_unbound_findings:
        # a blocking finding that cannot bind to a file means the resolution
        # verification target is unknown — narrowing scope would mark production
        # files chain-carried precisely when the chain cannot prove they are
        # clean. Full review is the only honest scope.
        decision["rationale"] = ("unbound blocking finding in the chain: resolution "
                                 "verification target unknown, full review required")
        return decision
    production_finding_paths = sorted(p for p in finding_paths
                                      if classify_path(p) == "production")
    # a file whose review raised an unresolved blocking finding is coverage
    # plus an obligation, never "do not re-review": verifying the resolution
    # requires examining that file again, so it leaves the carried set and
    # re-enters scope below
    carried = sorted(p for p in production_current
                     if p not in delta_paths and p not in finding_paths)
    decision["chain_carried_files"] = carried

    if production_delta:
        if not allow_focused:
            decision["rationale"] = "focused-delta review disabled by policy"
            return decision
        if len(production_delta) > FOCUSED_MAX_FILES:
            decision["rationale"] = (f"production delta spans {len(production_delta)} files "
                                     f"(>{FOCUSED_MAX_FILES}); full review required")
            return decision
        lines = 0
        if current_diff_text:
            sections = split_diff_sections(current_diff_text)
            lines = sum(sections[e["path"]].count("\n") for e in delta if e["path"] in sections)
        if lines > FOCUSED_MAX_LINES:
            decision["rationale"] = (f"production delta spans {lines} diff lines "
                                     f"(>{FOCUSED_MAX_LINES}); full review required")
            return decision
        decision.update(
            scope="focused-delta",
            rationale=(f"small production delta ({len(production_delta)} files) after exact "
                       "prior coverage; review the delta and its interactions"),
            review_files=sorted({e["path"] for e in delta} | set(finding_paths)),
        )
        return decision

    # no production delta: non-production amendments or a byte-identical revision
    if not validation_ok:
        decision["rationale"] = ("no execution evidence validates the amended tests; "
                                 "escalating to full review")
        return decision
    if not allow_lower:
        decision["rationale"] = "lower-cost independent review disabled by policy"
        return decision
    review_files = sorted({e["path"] for e in other_delta} | set(finding_paths))
    override = lower_cost_target(
        level_review_target, effort=config.get("lower_cost_effort"))
    if production_finding_paths:
        # resolution verification on production findings is production review
        # work and stays at the matrix tier
        override = None
    if override is not None:
        # the conjunctive floor is structural, not advisory: whatever
        # lower_cost_target returns, a candidate below the required tier or
        # violating required family independence never reaches dispatch
        floor_ok, _ = floor_permits_candidate(
            level_review_target, tier_of_target(override),
            independent_required=independent_required)
        if not floor_ok:
            override = None
    rationale = ("no production delta after exact coverage; targeted independent "
                 "evidence over the amendment suffices with validation evidence")
    if override is None and tier_of_target(level_review_target) != "swe":
        rationale += "; tier floor forbids cost reduction — scope narrows, tier holds"
    decision.update(
        scope="lower-cost-independent",
        rationale=rationale,
        review_files=review_files,
        target_override=override,
    )
    return decision


# --- coverage manifest validation ----------------------------------------------

def normalize_manifest_path(path):
    """Canonical spelling for manifest comparison: forward slashes, no leading
    or redundant segments. Leading dots that are part of the NAME survive —
    dotfiles like .github/workflows/ci.yml are production files, and stripping
    their leading dot misbinds findings and coverage to files that do not
    exist. Trailing whitespace is significant filename bytes and survives too.
    """
    if not isinstance(path, str):
        return ""
    # checkout-relative comparison never carries leading slashes — strip them
    # BEFORE normpath, because POSIX treats '/..' as '/' and normalizing first
    # would silently swallow leading-slash traversal ('/../x' -> '/x' -> 'x')
    text = path.replace("\\", "/").lstrip("/")
    if not text:
        return ""
    # posixpath.normpath collapses '//', '/./' and resolves '..' segments
    # lexically; leading './' prefixes disappear. Dotfiles survive because the
    # dot is part of the segment name, not a navigation segment.
    normalized = posixpath.normpath(text)
    # parent-escaping spellings and whitespace-only results cannot name a
    # checkout file — treating them as bound would claim a verification target
    # that does not exist, so they normalize to unbound
    if (normalized in (".", "..", "") or normalized.startswith("../")
            or not normalized.strip()):
        return ""
    return normalized


def coverage_problems(coverage):
    """Shape validation of a worker-reported coverage manifest. Returns a list
    of problems; empty means the manifest is machine-readable."""
    problems = []
    if not isinstance(coverage, dict):
        return ["coverage manifest missing or not an object"]
    files = coverage.get("files")
    if not isinstance(files, list) or not all(isinstance(f, str) for f in files):
        problems.append("coverage.files must be a list of path strings")
    excluded = coverage.get("excluded")
    if excluded is not None and not isinstance(excluded, list):
        problems.append("coverage.excluded must be a list when present")
    elif isinstance(excluded, list):
        for entry in excluded:
            if isinstance(entry, str):
                continue
            if isinstance(entry, dict) and isinstance(entry.get("path"), str):
                continue
            problems.append("coverage.excluded entries must be paths or {path, reason} objects")
            break
    return problems


def scope_review_diff(decision, diff_text):
    """The diff evidence for a reduced-scope review: an explicit scope statement
    followed by exactly the delta sections under review. Full scope returns the
    coordinator diff unchanged.

    The statement binds the review to what it must and must not claim: the
    files under review, the chain-carried files it does not re-cover, and the
    open findings whose resolution it must verify. Focused reviews never claim
    full coverage.
    """
    if not isinstance(decision, dict) or decision.get("scope") == "full":
        return diff_text
    sections = split_diff_sections(diff_text)
    review_files = decision.get("review_files") or []
    carried = decision.get("chain_carried_files") or []
    findings = decision.get("open_findings") or []
    lines = [
        "=== REVIEW SCOPE: %s ===" % decision.get("scope"),
        "This is a deliberately scoped review, not a full architectural review.",
        "Examine the delta sections below plus their interactions with the rest of",
        "the checkout (readable in the tree). Do not claim coverage beyond them.",
        "",
        "Files under review in this delta:",
    ]
    if review_files:
        lines.extend("  " + p for p in review_files)
    else:
        lines.append("  (none)")
    if carried:
        lines.append("")
        lines.append("Files already covered by exact prior review evidence "
                     "(chain-carried; do not re-review):")
        lines.extend("  " + p for p in carried[:50])
    if findings:
        lines.append("")
        lines.append("Open blocking findings from the review chain whose resolution "
                     "you MUST verify:")
        for finding in findings[:20]:
            where = (" [%s]" % finding["path"]) if finding.get("path") else ""
            lines.append("  - %s%s" % (finding.get("summary"), where))
    contributing = decision.get("contributing_coverage_ids") or []
    if decision.get("base_coverage_id") or contributing:
        lines.append("")
        ids = contributing or [decision.get("base_coverage_id")]
        lines.append("Prior exact review evidence this scope relies on: coverage records "
                     + ", ".join(str(x) for x in ids if x))
    lines.append("")
    lines.append("In your result artifact's coverage object, list exactly the files you "
                 "reviewed in 'files', any files you could not review in 'excluded' with "
                 "reasons, and everything this review does not cover in 'limitations'.")
    lines.append("")
    lines.append("=== DELTA UNDER REVIEW ===")
    lines.append("")
    body = []
    for path in review_files:
        if path in sections:
            body.append(sections[path].rstrip("\n"))
    if not body:
        lines.append("(no diff sections for the targeted files; verify the amendment "
                     "and validation evidence against the checkout directly)")
    return "\n".join(lines) + "\n" + "\n\n".join(body) + "\n"


# --- coverage-manifest validation (close side) -----------------------------------

def validate_review_coverage(artifact, scope_files):
    """Validate a review artifact's coverage manifest against the review scope.

    Returns (ok, problems). The spec floor (6.3) with exact accounting
    semantics:

    - the manifest must be machine-readable in shape (coverage_problems)
    - a zero-finding review with an empty file selection over a non-empty
      scope is not clean coverage — whatever the file types involved
    - every in-scope PRODUCTION file must appear in the reviewed-files
      list, and production exclusions void coverage whatever the rationale
      (spec 6.3 verbatim)
    - every other in-scope file must be ACCOUNTED — reviewed, or excluded
      with a non-empty rationale. Silence is rubber-stamping by omission;
      a rationale-less exclusion is indistinguishable from silence
    - path comparison is normalized on both sides; equivalent spellings
      cannot smuggle an exclusion past the intersection

    Reviews carrying blocking findings evidence engagement — the correction
    loop continues regardless — so the completeness floors apply only to
    clean reviews. Production-exclusion violations always void coverage.
    """
    problems = []
    coverage = artifact.get("coverage") if isinstance(artifact, dict) else None
    shape = coverage_problems(coverage)
    if shape:
        problems.extend(shape)
    coverage = coverage if isinstance(coverage, dict) else {}

    raw_files = coverage.get("files")
    files = sorted({normalize_manifest_path(p) for p in raw_files
                    if isinstance(p, str) and p.strip()}) \
        if isinstance(raw_files, list) else []
    files = sorted(f for f in files if f)
    excluded_paths = set()
    excluded_with_reason = set()
    raw_excluded = coverage.get("excluded")
    if isinstance(raw_excluded, list):
        for entry in raw_excluded:
            reason = None
            if isinstance(entry, dict) and isinstance(entry.get("path"), str):
                normalized = normalize_manifest_path(entry["path"])
                if isinstance(entry.get("reason"), str) and entry["reason"].strip():
                    reason = entry["reason"]
            elif isinstance(entry, str):
                normalized = normalize_manifest_path(entry)
            else:
                continue
            if normalized:
                excluded_paths.add(normalized)
                if reason:
                    excluded_with_reason.add(normalized)

    blocking = [f for f in (artifact.get("findings") or [])
                if is_blocking_finding(f)]
    scope_normalized = sorted({normalize_manifest_path(p) for p in (scope_files or [])
                               if isinstance(p, str) and p.strip()})
    in_scope = sorted(p for p in scope_normalized if p)
    in_scope_production = sorted(p for p in in_scope if classify_path(p) == "production")
    if not blocking:
        if not files and in_scope:
            # the floor bites only when there was something to review: an empty
            # scope (no diff at dispatch) makes coverage vacuously exact, while
            # a non-empty scope rubber-stamped without reading anything is the
            # evidence the spec rejects — whatever the file types involved
            problems.append("zero-finding review with an empty file selection")
        else:
            missing_production = sorted(set(in_scope_production) - set(files))
            if missing_production:
                problems.append("in-scope production files absent from reviewed files: "
                                + ", ".join(missing_production[:10]))
            # non-production accounting: silence is rubber-stamping by omission
            unaccounted = sorted(p for p in in_scope
                                 if p not in in_scope_production
                                 and p not in files and p not in excluded_paths)
            if unaccounted:
                problems.append("in-scope files neither reviewed nor excluded: "
                                + ", ".join(unaccounted[:10]))
            # non-production exclusions require a rationale; one without is
            # indistinguishable from silence
            vacuous = sorted(p for p in in_scope
                             if p not in in_scope_production
                             and p in excluded_paths and p not in excluded_with_reason)
            if vacuous:
                problems.append("in-scope files excluded without a rationale: "
                                + ", ".join(vacuous[:10]))
    # production exclusions void coverage whatever the rationale — spec 6.3
    voided = sorted(set(in_scope_production) & excluded_paths)
    if voided:
        problems.append("in-scope production files excluded from review: "
                        + ", ".join(voided[:10]))
    # a file in both lists is internally contradictory evidence: the reviewer
    # claims and disclaims the same file, and exactly_covered would trust the
    # claim — exclusion must dominate, so the contradiction voids coverage
    contradictory = sorted(set(files) & excluded_paths)
    if contradictory:
        problems.append("files both reviewed and excluded (contradictory evidence): "
                        + ", ".join(contradictory[:10]))
    return (not problems, problems)


def coverage_record_for_close(artifact, attempt_evidence, decision_scope, now,
                              task_id=None, attempt_id=None, role="review",
                              agent=None, model=None, family=None, record_id=None):
    """Build the machine-readable review_coverage row for a closed review attempt,
    in exactly the shape taskstore.record_review_coverage persists.

    None when the attempt carries no revision binding (pre-ws6 dispatches) —
    coverage records must be exact, and an unbound review cannot seed the chain.
    """
    revision = (attempt_evidence or {}).get("review_revision")
    if not isinstance(revision, dict) or not revision.get("diff_sha256"):
        return None
    blocking = [f for f in (artifact.get("findings") or []) if is_blocking_finding(f)]
    findings = [f for f in (artifact.get("findings") or []) if isinstance(f, dict)]
    coverage = artifact.get("coverage") if isinstance(artifact.get("coverage"), dict) else {}
    raw_files = coverage.get("files") if isinstance(coverage.get("files"), list) else []
    # store canonical spellings: validation compares normalized sets, and a
    # record carrying './x.py' would never chain against canonical revision
    # keys — fail-closed in effect but inconsistent bookkeeping
    files_reviewed = sorted({normalize_manifest_path(p) for p in raw_files
                             if normalize_manifest_path(p)})
    scope = (decision_scope or {}).get("scope") or "full"
    carried = (decision_scope or {}).get("chain_carried_files") or []
    return {
        "id": record_id or ("rc-" + hashlib.sha256(
            (str(attempt_id) + revision["diff_sha256"]).encode()).hexdigest()[:16]),
        "task_id": task_id,
        "attempt_id": attempt_id,
        "role": role,
        "agent": agent or (attempt_evidence or {}).get("agent"),
        "model": model or (attempt_evidence or {}).get("model"),
        "family": family or (attempt_evidence or {}).get("family"),
        "revision": revision,
        "scope": scope,
        "files_reviewed": files_reviewed,
        "coverage": {
            "files": files_reviewed,
            "excluded": coverage.get("excluded") if isinstance(coverage.get("excluded"), list) else [],
            "limitations": coverage.get("limitations"),
            "matrix_target": (decision_scope or {}).get("matrix_target"),
        },
        "chain": sorted(carried),
        "blocking_findings": [
            {"summary": str(f["summary"])[:300] if isinstance(f.get("summary"), str) else "",
             "path": f.get("path"),
             "blocking": True,
             **({"severity": f["severity"]} if isinstance(f.get("severity"), str) else {})}
            for f in blocking
        ],
        "findings_count": len(findings),
        "blocking_count": len(blocking),
        "created_ts": now,
    }
