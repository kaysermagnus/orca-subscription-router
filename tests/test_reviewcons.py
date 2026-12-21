"""Review conservation: pure-logic tests for binding, classification and
coverage validation. The spec scenarios for frontier review conservation are
mirrored here at the unit level; end-to-end regression lives in test_execute."""

import hashlib
import os
import tempfile
import stat
import unittest

from subr import reviewcons


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def entry(text):
    return {"sha256": sha(text)}


def revision(files):
    """A revision binding: {path: content-entry} plus a synthetic diff hash."""
    return {"diff_sha256": sha("diff" + repr(sorted(files))), "files": dict(files)}


def record(rec_id, rev, scope, reviewed, created_ts=1.0, blocking=None, findings=None,
           matrix_target="frontier"):
    """Chain records bind the matrix target tier they were dispatched under;
    frontier is the safe fixture default since it satisfies every required tier."""
    return {
        "id": rec_id,
        "revision": rev,
        "scope": scope,
        "files_reviewed": list(reviewed),
        "created_ts": created_ts,
        "blocking_findings": blocking or [],
        "findings_count": len(findings or []),
        "coverage": {"matrix_target": matrix_target},
    }


FULL_CONFIG = {
    "allow_focused_delta": True,
    "allow_lower_cost_independent": True,
    "require_exact_coverage_for_reduction": True,
}


class TestPathClassification(unittest.TestCase):
    def test_tests(self):
        for path in ("tests/test_execute.py", "test/unit/foo_test.go",
                     "subr/tests/helper.py", "src/foo.test.js", "test_widget.py",
                     "x/y_spec.rb"):
            self.assertEqual(reviewcons.classify_path(path), "tests", path)

    def test_docs(self):
        for path in ("README.md", "docs/design.md", "CHANGELOG", "guide.rst",
                     "doc/intro.md"):
            self.assertEqual(reviewcons.classify_path(path), "docs", path)

    def test_production_is_the_fail_safe_default(self):
        for path in ("subr/execute.py", "src/main.rs", ".github/workflows/ci.yml",
                     "pyproject.toml", "", "weird"):
            self.assertEqual(reviewcons.classify_path(path), "production", path)


class TestDotfileClassification(unittest.TestCase):
    def test_dotfiles_with_test_doc_prefixes_stay_production(self):
        for path in (".test_config.py", ".tests/run.sh", ".docs/deploy.py",
                     ".github/workflows/ci.yml"):
            self.assertEqual(reviewcons.classify_path(path), "production", path)

    def test_unparseable_sentinels_classify_production(self):
        evil = "(unparseable:diff --git a/subr/test_runner/deploy prod.py b/subr/test_run)"
        self.assertEqual(reviewcons.classify_path(evil), "production")


class TestSplitDiffSections(unittest.TestCase):
    def test_tracked_and_untracked(self):
        diff = ("diff --git a/subr/x.py b/subr/x.py\nindex 1..2 100644\n"
                "--- a/subr/x.py\n+++ b/subr/x.py\n@@ -1 +1 @@\n-a\n+b\n"
                "diff --git a/dev/null b/tests/test_y.py\nnew file mode 100644\n"
                "--- /dev/null\n+++ b/tests/test_y.py\n@@ -0,0 +1 @@\n+c\n")
        sections = reviewcons.split_diff_sections(diff)
        self.assertEqual(sorted(sections), ["subr/x.py", "tests/test_y.py"])
        self.assertIn("+b", sections["subr/x.py"])

    def test_unquoted_ascii_space_paths_parse(self):
        # git emits spaced paths UNQUOTED in diff --git headers; the key must
        # come from the section's own +++/--- file headers
        diff = ("diff --git a/my module.py b/my module.py\n"
                "index 1..2 100644\n"
                "--- a/my module.py\t\n"
                "+++ b/my module.py\t\n"
                "@@ -1 +1 @@\n-a\n+b\n")
        sections = reviewcons.split_diff_sections(diff)
        self.assertEqual(list(sections), ["my module.py"])

    def test_quoted_paths_with_spaces(self):
        diff = 'diff --git "a/my file.py" "b/my file.py"\nindex 1..2 100644\n'
        sections = reviewcons.split_diff_sections(diff)
        self.assertEqual(list(sections), ["my file.py"])

    def test_rename_uses_post_image(self):
        diff = ("diff --git a/old.py b/new.py\nsimilarity index 90%\n"
                "rename from old.py\nrename to new.py\n")
        sections = reviewcons.split_diff_sections(diff)
        self.assertEqual(list(sections), ["new.py"])


class TestComputeRevision(unittest.TestCase):
    def test_hashes_content_binds_deleted_and_absent(self):
        with tempfile.TemporaryDirectory() as tmp:
            x_path = os.path.join(tmp, "x.py")
            with open(x_path, "w") as f:
                f.write("print(1)\n")
            diff = ("diff --git a/x.py b/x.py\nindex 1..2 100644\n"
                    "--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-a\n+b\n"
                    "diff --git a/gone.py b/gone.py\ndeleted file mode 100644\n"
                    "--- a/gone.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-c\n")
            rev = reviewcons.compute_revision(diff, tmp)
            x_entry = entry("print(1)\n")
            x_entry["mode"] = stat.S_IMODE(os.lstat(x_path).st_mode)
            self.assertEqual(rev["files"]["x.py"], x_entry)
            self.assertEqual(rev["files"]["gone.py"], {"state": "absent"})
            self.assertEqual(rev["diff_sha256"], sha(diff))

    def test_empty_diff_sentinel_binds_no_files(self):
        rev = reviewcons.compute_revision(reviewcons.NO_DIFF_SENTINEL, "/nonexistent")
        self.assertEqual(rev["files"], {})


class TestDeltaAndCoverage(unittest.TestCase):
    def test_delta_kinds(self):
        base = {"a.py": entry("1"), "b.py": entry("2"), "c.py": entry("3")}
        cur = {"a.py": entry("1"), "b.py": entry("9"), "d.py": entry("4")}
        delta = reviewcons.compute_delta(base, cur)
        kinds = {e["path"]: e["kind"] for e in delta}
        self.assertEqual(kinds, {"b.py": "changed", "c.py": "removed", "d.py": "added"})

    def test_exact_coverage_requires_content_match(self):
        cur_entry = entry("new")
        rec = record("c1", revision({"x.py": entry("old")}), "full", ["x.py"])
        self.assertFalse(reviewcons.exactly_covered("x.py", cur_entry, [rec]))
        rec2 = record("c2", revision({"x.py": cur_entry}), "full", ["x.py"])
        self.assertTrue(reviewcons.exactly_covered("x.py", cur_entry, [rec, rec2]))

    def test_exact_coverage_requires_reviewed_listing(self):
        cur_entry = entry("same")
        # the revision binds the content but the file was not in files_reviewed
        rec = record("c1", revision({"x.py": cur_entry}), "focused-delta", ["other.py"])
        self.assertFalse(reviewcons.exactly_covered("x.py", cur_entry, [rec]))

    def test_unreadable_state_never_counts_as_covered(self):
        rec = record("c1", revision({"x.py": {"state": "unreadable"}}), "full", ["x.py"])
        self.assertFalse(reviewcons.exactly_covered("x.py", {"state": "unreadable"}, [rec]))

    def test_usable_record_strictness(self):
        good = record("c1", revision({"x.py": entry("1")}), "full", ["x.py"])
        self.assertTrue(reviewcons.usable_record(good))
        for break_key in ("revision", "scope", "files_reviewed"):
            bad = dict(good)
            bad[break_key] = None
            self.assertFalse(reviewcons.usable_record(bad), break_key)
        bad_scope = dict(good, scope="partial-peek")
        self.assertFalse(reviewcons.usable_record(bad_scope))
        no_diff = record("c2", {"diff_sha256": "", "files": {}}, "full", [])
        self.assertFalse(reviewcons.usable_record(no_diff))


class TestFloor(unittest.TestCase):
    def test_below_tier_never_satisfies_high_critical(self):
        # spec scenario: high/critical requires frontier; swe or local candidates
        # never satisfy the required reviewer tier
        for target in ("frontier", "frontier-independent"):
            for tier in ("swe", "local"):
                ok, reason = reviewcons.floor_permits_candidate(target, tier)
                self.assertFalse(ok, (target, tier))
                self.assertIn("below the required", reason)
        ok, _ = reviewcons.floor_permits_candidate("frontier", "frontier")
        self.assertTrue(ok)

    def test_same_family_never_satisfies_critical_independence(self):
        # spec scenario: a lower-cost candidate within the planner family does
        # not satisfy critical-review family independence
        ok, reason = reviewcons.floor_permits_candidate(
            "frontier-independent", "frontier", candidate_family="gemini",
            planner_family="gemini", independent_required=True)
        self.assertFalse(ok)
        self.assertIn("independence", reason)
        ok, _ = reviewcons.floor_permits_candidate(
            "frontier-independent", "frontier", candidate_family="claude",
            planner_family="gemini", independent_required=True)
        self.assertTrue(ok)

    def test_lower_cost_target_never_reduces_frontier(self):
        self.assertIsNone(reviewcons.lower_cost_target("frontier"))
        self.assertIsNone(reviewcons.lower_cost_target("frontier-independent"))

    def test_lower_cost_target_reduces_within_swe_bounded(self):
        self.assertEqual(reviewcons.lower_cost_target("swe:max", effort="medium"), "swe:medium")
        # never increases effort: a low original target yields no override
        self.assertIsNone(reviewcons.lower_cost_target("swe:low", effort="medium"))
        # unknown effort falls back to the documented default
        self.assertEqual(reviewcons.lower_cost_target("swe:max", effort="bogus"), "swe:medium")


class TestTierGate(unittest.TestCase):
    """O7: chain evidence is only as strong as the reviewer that produced it."""

    def test_swe_record_never_satisfies_frontier_requirement(self):
        rec = record("r1", {"diff_sha256": "x", "files": {}}, "full", ["a.py"],
                     matrix_target="swe:max")
        self.assertFalse(reviewcons.record_tier_satisfies(rec, "frontier"))
        self.assertFalse(reviewcons.record_tier_satisfies(rec, "frontier-independent"))
        self.assertTrue(reviewcons.record_tier_satisfies(rec, "swe:max"))

    def test_missing_binding_fails_closed(self):
        rec = record("r1", {"diff_sha256": "x", "files": {}}, "full", ["a.py"])
        del rec["coverage"]
        self.assertFalse(reviewcons.record_tier_satisfies(rec, "swe:max"))

    def test_frontier_record_satisfies_lower_tier(self):
        rec = record("r1", {"diff_sha256": "x", "files": {}}, "full", ["a.py"],
                     matrix_target="frontier")
        self.assertTrue(reviewcons.record_tier_satisfies(rec, "swe:max"))

    def test_plain_frontier_never_satisfies_frontier_independent(self):
        # independence is conjunctive with tier: a review dispatched under the
        # plain frontier target may share the planner's family
        rec = record("r1", {"diff_sha256": "x", "files": {}}, "full", ["a.py"],
                     matrix_target="frontier")
        self.assertFalse(reviewcons.record_tier_satisfies(rec, "frontier-independent"))
        rec_ind = record("r2", {"diff_sha256": "x", "files": {}}, "full", ["a.py"],
                         matrix_target="frontier-independent")
        self.assertTrue(reviewcons.record_tier_satisfies(rec_ind, "frontier-independent"))


class TestSplitDiffSectionsRound2(unittest.TestCase):
    """R2-1 regression: section keys must survive adversarial diff shapes."""

    def test_provisional_key_collision_drops_nothing(self):
        # two spaced files sharing a long prefix must produce two sections
        p1 = "averylongsharedprefixdirectory/aaaaaaaaaaaaaaaaaaaaaaaaaa/my module one.py"
        p2 = "averylongsharedprefixdirectory/aaaaaaaaaaaaaaaaaaaaaaaaaa/my module two.py"
        diff = (f"diff --git a/{p1} b/{p1}\nindex 1..2 100644\n--- a/{p1}\t\n+++ b/{p1}\t\n@@ -1 +1 @@\n-a\n+b\n"
                f"diff --git a/{p2} b/{p2}\nindex 1..2 100644\n--- a/{p2}\t\n+++ b/{p2}\t\n@@ -1 +1 @@\n-c\n+d\n")
        sections = reviewcons.split_diff_sections(diff)
        self.assertEqual(len(sections), 2)
        self.assertIn(p1, sections)
        self.assertIn(p2, sections)

    def test_hunk_content_cannot_hijack_the_key(self):
        # an added line whose content starts with '++ ' appears as '+++ ' in
        # the diff; the key must still come from the file headers
        diff = ("diff --git a/fixtures.md b/fixtures.md\n"
                "index 1..2 100644\n"
                "--- a/fixtures.md\n"
                "+++ b/fixtures.md\n"
                "@@ -1,2 +1,3 @@\n"
                " line1\n"
                "+++ this is added content that began with '++ '\n"
                " line2\n")
        sections = reviewcons.split_diff_sections(diff)
        self.assertEqual(list(sections), ["fixtures.md"])

    def test_pure_rename_spaced_path_uses_rename_to(self):
        diff = ("diff --git a/old name.py b/new name.py\n"
                "similarity index 95%\n"
                "rename from old name.py\n"
                "rename to new name.py\n")
        sections = reviewcons.split_diff_sections(diff)
        self.assertEqual(list(sections), ["new name.py"])

    def test_trailing_space_path_preserved_exactly(self):
        diff = ("diff --git a/trail.py  b/trail.py \n"
                "index 1..2 100644\n"
                "--- a/trail.py \t\n"
                "+++ b/trail.py \t\n"
                "@@ -1 +1 @@\n-a\n+b\n")
        sections = reviewcons.split_diff_sections(diff)
        self.assertEqual(list(sections), ["trail.py "])


class TestParserRound3(unittest.TestCase):
    """R3-1/R3-2 regression: adversarial path shapes must key exactly."""

    def test_untracked_empty_spaced_file_keys_full_path(self):
        diff = "diff --git a/dev/null b/my empty.py\nnew file\n(empty file)\n"
        self.assertEqual(list(reviewcons.split_diff_sections(diff)), ["my empty.py"])

    def test_rename_to_prefixed_name_not_stripped(self):
        # a file literally named b/x.py must survive: rename metadata carries
        # no a/ or b/ prefix to strip
        diff = ("diff --git a/x.py b/b/x.py\nsimilarity index 90%\n"
                "rename from x.py\nrename to b/x.py\n")
        self.assertEqual(list(reviewcons.split_diff_sections(diff)), ["b/x.py"])

    def test_binary_section_keys_from_marker_line(self):
        diff = ("diff --git a/logo.png b/logo.png\nindex 1..2 100644\n"
                "Binary files a/logo.png and b/logo.png differ\n")
        self.assertEqual(list(reviewcons.split_diff_sections(diff)), ["logo.png"])


class TestNormalizeManifestPath(unittest.TestCase):
    def test_dotfiles_survive(self):
        self.assertEqual(reviewcons.normalize_manifest_path(".github/workflows/ci.yml"),
                         ".github/workflows/ci.yml")
        self.assertEqual(reviewcons.normalize_manifest_path(".pre-commit-config.yaml"),
                         ".pre-commit-config.yaml")

    def test_redundant_segments_collapse(self):
        self.assertEqual(reviewcons.normalize_manifest_path("subr//alpha.py"), "subr/alpha.py")
        self.assertEqual(reviewcons.normalize_manifest_path("subr/./x.py"), "subr/x.py")
        self.assertEqual(reviewcons.normalize_manifest_path("./alpha.py"), "alpha.py")

    def test_navigation_only_normalizes_to_empty(self):
        for p in (".", "./", "", "/", "//"):
            self.assertEqual(reviewcons.normalize_manifest_path(p), "")

    def test_whitespace_only_path_counts_unbound_in_classification(self):
        base = record("r1", {"diff_sha256": "x", "files": {"alpha.py": {"sha256": "a"}}},
                      "full", ["alpha.py"], matrix_target="swe:max",
                      blocking=[{"blocking": True, "summary": "vague", "path": "  "}])
        revision = {"diff_sha256": "y", "files": {"alpha.py": {"sha256": "a"},
                                                  "tests/test_alpha.py": {"sha256": "t"}}}
        decision = reviewcons.classify_review_scope(
            "swe:max", [base], revision, True,
            {"allow_focused_delta": True, "allow_lower_cost_independent": True})
        self.assertEqual(decision["scope"], "full",
                         "a whitespace-only finding path is unbound and must escalate")


class TestParserRound4(unittest.TestCase):
    """R4-1/R4-3 regression: binary midpoint parsing and untracked edge shapes."""

    def test_binary_separator_in_name_parses_exactly(self):
        evil = "x and b/y.png"
        diff = (f"diff --git a/{evil} b/{evil}\nindex 1..2 100644\n"
                f"Binary files a/{evil} and b/{evil} differ\n")
        self.assertEqual(list(reviewcons.split_diff_sections(diff)), [evil])

    def test_binary_spaced_name_parses(self):
        diff = ("diff --git a/my logo.png b/my logo.png\nindex 1..2 100644\n"
                "Binary files a/my logo.png and b/my logo.png differ\n")
        self.assertEqual(list(reviewcons.split_diff_sections(diff)), ["my logo.png"])

    def test_binary_new_and_deleted_shapes(self):
        # spaced names: header_re cannot resolve these, so the marker-line
        # parse is the only possible key source — the test discriminates
        added = ("diff --git a/my new.bin b/my new.bin\nnew file mode 100644\nindex 0..1\n"
                 "Binary files /dev/null and b/my new.bin differ\n")
        self.assertEqual(list(reviewcons.split_diff_sections(added)), ["my new.bin"])
        deleted = ("diff --git a/my old.bin b/my old.bin\ndeleted file mode 100644\nindex 1..0\n"
                   "Binary files a/my old.bin and /dev/null differ\n")
        self.assertEqual(list(reviewcons.split_diff_sections(deleted)), ["my old.bin"])

    def test_binary_deleted_cquoted_strips_prefix(self):
        # git C-quotes the whole token ('"a/P"') — the prefix must not leak
        diff = ('diff --git "a/my \\"old\\".bin" "b/my \\"old\\".bin"\n'
                'deleted file mode 100644\nindex 1..0\n'
                'Binary files "a/my \\"old\\".bin" and /dev/null differ\n')
        keys = list(reviewcons.split_diff_sections(diff))
        self.assertEqual(keys, ['my "old".bin'], keys)

    def test_quote_wrapped_untracked_name_survives(self):
        # checkout_diff emits raw unquoted paths — a name literally wrapped in
        # double quotes must not be unquoted away
        diff = 'diff --git a/dev/null b/"quoted.py"\nnew file\ncontent\n'
        self.assertEqual(list(reviewcons.split_diff_sections(diff)), ['"quoted.py"'])

    def test_empty_untracked_path_fails_closed(self):
        diff = "diff --git a/dev/null b/\nnew file\n"
        keys = list(reviewcons.split_diff_sections(diff))
        self.assertTrue(keys[0].startswith("(unparseable:"), keys)


class TestNormalizeRejections(unittest.TestCase):
    def test_parent_escaping_is_unbound(self):
        for p in ("..", "../..", "../tests/test_x.py", "../../etc/passwd",
                  "/../x", "/subr/../../tests/test_x.py"):
            self.assertEqual(reviewcons.normalize_manifest_path(p), "", p)

    def test_whitespace_only_is_unbound(self):
        self.assertEqual(reviewcons.normalize_manifest_path("./   "), "")

    def test_parent_path_finding_escalates_full(self):
        base = record("r1", {"diff_sha256": "x", "files": {"alpha.py": {"sha256": "a"}}},
                      "full", ["alpha.py"], matrix_target="swe:max",
                      blocking=[{"blocking": True, "summary": "vague", "path": "../x.py"}])
        revision = {"diff_sha256": "y", "files": {"alpha.py": {"sha256": "a"},
                                                  "tests/test_alpha.py": {"sha256": "t"}}}
        decision = reviewcons.classify_review_scope(
            "swe:max", [base], revision, True,
            {"allow_focused_delta": True, "allow_lower_cost_independent": True})
        self.assertEqual(decision["scope"], "full")


class TestNoneSummaryRoundTrip(unittest.TestCase):
    def test_none_summary_stores_empty_and_regenerates_placeholder(self):
        artifact = {"coverage": {"files": ["alpha.py"], "excluded": []},
                    "findings": [{"blocking": True, "summary": None, "path": "alpha.py"}]}
        revision = {"diff_sha256": "x", "files": {"alpha.py": {"sha256": "a", "mode": 420}}}
        evidence = {"review_revision": revision, "matrix_target": "swe:max"}
        decision = {"scope": "full", "matrix_target": "swe:max", "chain_carried_files": []}
        rec = reviewcons.coverage_record_for_close(artifact, evidence, decision, 1000,
                                                   task_id="t", attempt_id="a")
        self.assertEqual(rec["blocking_findings"][0]["summary"], "",
                         "non-string summaries must not stringify to 'None'")
        base = dict(rec)
        base["created_ts"] = 1
        rev2 = {"diff_sha256": "y", "files": {"alpha.py": {"sha256": "a", "mode": 420},
                                              "tests/t.py": {"sha256": "t", "mode": 420}}}
        d = reviewcons.classify_review_scope(
            "swe:max", [base], rev2, True,
            {"allow_focused_delta": True, "allow_lower_cost_independent": True})
        self.assertTrue(d["open_findings"])
        self.assertEqual(d["open_findings"][0]["summary"],
                         "(blocking finding without a summary)")
        self.assertNotIn("alpha.py", d["chain_carried_files"])


class TestEmptySummaryFindings(unittest.TestCase):
    def test_empty_summary_blocking_finding_carries_forward(self):
        base = record("r1", {"diff_sha256": "x", "files": {"alpha.py": {"sha256": "a"}}},
                      "full", ["alpha.py"], matrix_target="swe:max",
                      blocking=[{"blocking": True, "summary": "", "path": "alpha.py"}])
        revision = {"diff_sha256": "y", "files": {"alpha.py": {"sha256": "a"},
                                                  "tests/test_alpha.py": {"sha256": "t"}}}
        decision = reviewcons.classify_review_scope(
            "swe:max", [base], revision, True,
            {"allow_focused_delta": True, "allow_lower_cost_independent": True})
        self.assertTrue(decision["open_findings"],
                        "an empty-summary blocking finding must never vanish")
        self.assertNotIn("alpha.py", decision["chain_carried_files"],
                         "the target file must re-enter scope, not chain-carry")


class TestUnboundFindings(unittest.TestCase):
    """R2-3: unbound blocking findings escalate to full scope."""

    def test_unbound_finding_forces_full_scope(self):
        base = record("r1", {"diff_sha256": "x", "files": {"alpha.py": {"sha256": "a"}}},
                      "full", ["alpha.py"], matrix_target="swe:max",
                      blocking=[{"blocking": True, "summary": "cross-module invariant broken",
                                 "path": None}])
        revision = {"diff_sha256": "y", "files": {"alpha.py": {"sha256": "a"},
                                                  "tests/test_alpha.py": {"sha256": "t"}}}
        decision = reviewcons.classify_review_scope(
            "swe:max", [base], revision, True,
            {"allow_focused_delta": True, "allow_lower_cost_independent": True})
        self.assertEqual(decision["scope"], "full",
                         "unbound findings must never narrow scope")
        self.assertEqual(decision["chain_carried_files"], [])
        self.assertIsNone(decision["target_override"])

    def test_bound_test_finding_still_narrows(self):
        base = record("r1", {"diff_sha256": "x", "files": {"alpha.py": {"sha256": "a"}}},
                      "full", ["alpha.py"], matrix_target="swe:max",
                      blocking=[{"blocking": True, "summary": "test coverage insufficient",
                                 "path": "tests/test_alpha.py"}])
        revision = {"diff_sha256": "y", "files": {"alpha.py": {"sha256": "a"},
                                                  "tests/test_alpha.py": {"sha256": "t"}}}
        decision = reviewcons.classify_review_scope(
            "swe:max", [base], revision, True,
            {"allow_focused_delta": True, "allow_lower_cost_independent": True,
             "lower_cost_effort": "medium"})
        self.assertEqual(decision["scope"], "lower-cost-independent")


class TestClassification(unittest.TestCase):
    def current(self, files):
        return {"diff_sha256": sha("current"), "files": dict(files)}

    def test_no_prior_coverage_is_full(self):
        cur = self.current({"subr/x.py": entry("1")})
        d = reviewcons.classify_review_scope("frontier", [], cur, True, FULL_CONFIG)
        self.assertEqual(d["scope"], "full")
        self.assertIsNone(d["target_override"])

    def test_malformed_prior_coverage_escalates(self):
        # spec scenario: malformed or unbound prior artifacts escalate rather
        # than being trusted
        cur = self.current({"subr/x.py": entry("1")})
        bad_records = [
            {"id": "c1"},  # no revision at all
            record("c2", {"diff_sha256": "", "files": {}}, "full", ["subr/x.py"]),
            record("c3", revision({"subr/x.py": entry("1")}), "partial-peek", ["subr/x.py"]),
        ]
        for bad in bad_records:
            d = reviewcons.classify_review_scope("frontier", [bad], cur, True, FULL_CONFIG)
            self.assertEqual(d["scope"], "full", bad)

    def test_uncovered_production_escalates(self):
        # spec scenario: prior coverage not extending to relevant production
        # files escalates instead of treating zero comments as approval
        base_rev = revision({"subr/x.py": entry("1")})
        rec = record("c1", base_rev, "full", ["subr/x.py"])
        # a new production file appears unchanged-in-name but was never in any review
        cur = self.current({"subr/x.py": entry("1"), "subr/new.py": entry("2")})
        d = reviewcons.classify_review_scope("frontier", [rec], cur, True, FULL_CONFIG)
        # the new file IS in the delta (added) — production delta — focused or full,
        # never silent acceptance; and an unchanged-but-never-covered file escalates
        self.assertIn(d["scope"], ("focused-delta", "full"))
        cur2 = self.current({"subr/x.py": entry("1")})
        rec_narrow = record("c4", revision({"subr/x.py": entry("1"), "subr/y.py": entry("y")}),
                            "focused-delta", ["subr/x.py"])
        cur3 = self.current({"subr/x.py": entry("1"), "subr/y.py": entry("y")})
        d = reviewcons.classify_review_scope("frontier", [rec_narrow], cur3, True, FULL_CONFIG)
        self.assertEqual(d["scope"], "full")
        self.assertIn("does not exactly cover", d["rationale"])

    def test_small_production_delta_is_focused(self):
        base_rev = revision({"subr/x.py": entry("1"), "tests/test_x.py": entry("t")})
        rec = record("c1", base_rev, "full", ["subr/x.py", "tests/test_x.py"])
        cur = self.current({"subr/x.py": entry("2"), "tests/test_x.py": entry("t")})
        diff = ("diff --git a/subr/x.py b/subr/x.py\nindex 1..2 100644\n"
                "--- a/subr/x.py\n+++ b/subr/x.py\n@@ -1 +1 @@\n-a\n+b\n")
        d = reviewcons.classify_review_scope("frontier", [rec], cur, True, FULL_CONFIG,
                                             current_diff_text=diff)
        self.assertEqual(d["scope"], "focused-delta")
        self.assertEqual(d["review_files"], ["subr/x.py"])
        # focused delta never reduces the reviewer tier
        self.assertIsNone(d["target_override"])
        self.assertEqual(d["base_coverage_id"], "c1")

    def test_large_production_delta_escalates(self):
        files = {f"subr/f{i}.py": entry(str(i)) for i in range(8)}
        base_rev = revision(files)
        rec = record("c1", base_rev, "full", sorted(files))
        cur_files = {f"subr/f{i}.py": entry(str(i) + "x") for i in range(8)}
        cur = self.current(cur_files)
        d = reviewcons.classify_review_scope("frontier", [rec], cur, True, FULL_CONFIG)
        self.assertEqual(d["scope"], "full")
        self.assertIn("files", d["rationale"])

    def test_tests_only_amendment_is_lower_cost_targeted(self):
        # spec scenario: tests-only amendment after exact architectural review
        # plus validation evidence relies on the chain plus targeted evidence
        base_rev = revision({"subr/x.py": entry("1"), "tests/test_x.py": entry("t1")})
        rec = record("c1", base_rev, "full", ["subr/x.py", "tests/test_x.py"])
        cur = self.current({"subr/x.py": entry("1"), "tests/test_x.py": entry("t2")})
        d = reviewcons.classify_review_scope("frontier", [rec], cur, True, FULL_CONFIG)
        self.assertEqual(d["scope"], "lower-cost-independent")
        self.assertEqual(d["review_files"], ["tests/test_x.py"])
        # high/critical floor: the tier never reduces, only the scope does
        self.assertIsNone(d["target_override"])
        self.assertEqual(d["chain_carried_files"], ["subr/x.py"])

    def test_tests_only_medium_reduces_effort_within_tier(self):
        base_rev = revision({"subr/x.py": entry("1"), "tests/test_x.py": entry("t1")})
        rec = record("c1", base_rev, "full", ["subr/x.py", "tests/test_x.py"])
        cur = self.current({"subr/x.py": entry("1"), "tests/test_x.py": entry("t2")})
        d = reviewcons.classify_review_scope("swe:max", [rec], cur, True, FULL_CONFIG)
        self.assertEqual(d["scope"], "lower-cost-independent")
        self.assertEqual(d["target_override"], "swe:medium")

    def test_tests_only_without_validation_escalates(self):
        base_rev = revision({"subr/x.py": entry("1"), "tests/test_x.py": entry("t1")})
        rec = record("c1", base_rev, "full", ["subr/x.py", "tests/test_x.py"])
        cur = self.current({"subr/x.py": entry("1"), "tests/test_x.py": entry("t2")})
        d = reviewcons.classify_review_scope("frontier", [rec], cur, False, FULL_CONFIG)
        self.assertEqual(d["scope"], "full")
        self.assertIn("execution evidence", d["rationale"])

    def test_policy_disables_escalate(self):
        base_rev = revision({"subr/x.py": entry("1"), "tests/test_x.py": entry("t1")})
        rec = record("c1", base_rev, "full", ["subr/x.py", "tests/test_x.py"])
        cur = self.current({"subr/x.py": entry("2"), "tests/test_x.py": entry("t2")})
        no_focused = dict(FULL_CONFIG, allow_focused_delta=False)
        d = reviewcons.classify_review_scope("frontier", [rec], cur, True, no_focused)
        self.assertEqual(d["scope"], "full")
        cur2 = self.current({"subr/x.py": entry("1"), "tests/test_x.py": entry("t2")})
        no_lower = dict(FULL_CONFIG, allow_lower_cost_independent=False)
        d = reviewcons.classify_review_scope("frontier", [rec], cur2, True, no_lower)
        self.assertEqual(d["scope"], "full")

    def test_open_blocking_findings_ride_the_brief(self):
        base_rev = revision({"subr/x.py": entry("1"), "tests/test_x.py": entry("t1")})
        rec = record("c1", base_rev, "full", ["subr/x.py", "tests/test_x.py"],
                     blocking=[{"summary": "race in close path", "path": "subr/x.py",
                                "blocking": True}])
        cur = self.current({"subr/x.py": entry("1"), "tests/test_x.py": entry("t2")})
        d = reviewcons.classify_review_scope("frontier", [rec], cur, True, FULL_CONFIG)
        self.assertEqual(len(d["open_findings"]), 1)
        self.assertIn("race", d["open_findings"][0]["summary"])
        # the finding's file joins the targeted review scope even without a delta there
        self.assertIn("subr/x.py", d["review_files"])

    def test_empty_delta_with_clean_chain_is_targeted_zero_file(self):
        # a byte-identical revision after a clean exact review: nothing new to
        # examine; classification must not invent production scope
        base_rev = revision({"subr/x.py": entry("1")})
        rec = record("c1", base_rev, "full", ["subr/x.py"])
        cur = self.current({"subr/x.py": entry("1")})
        d = reviewcons.classify_review_scope("frontier", [rec], cur, True, FULL_CONFIG)
        self.assertEqual(d["scope"], "lower-cost-independent")
        self.assertEqual(d["review_files"], [])

    def test_content_reversion_is_conservatively_reviewed(self):
        # file changed then reverted byte-identically: the delta mechanism sees
        # no change, which is sound because coverage is content-exact
        base_rev = revision({"subr/x.py": entry("original")})
        rec = record("c1", base_rev, "full", ["subr/x.py"])
        cur = self.current({"subr/x.py": entry("original")})
        self.assertTrue(reviewcons.exactly_covered("subr/x.py", entry("original"), [rec]))


class TestCoverageValidation(unittest.TestCase):
    def test_contradictory_files_and_excluded_voids(self):
        artifact = {"coverage": {"files": ["tests/x.py"],
                                 "excluded": [{"path": "tests/x.py", "reason": "generated"}]},
                    "findings": []}
        ok, problems = reviewcons.validate_review_coverage(artifact, ["tests/x.py"])
        self.assertFalse(ok)
        self.assertTrue(any("contradictory" in p for p in problems))

    def test_contradiction_voids_even_with_findings(self):
        # a NON-production contradictory entry: production-exclusion voiding
        # cannot fire, so only the contradiction logic discriminates here
        artifact = {"coverage": {"files": ["alpha.py", "tests/x.py"],
                                 "excluded": [{"path": "tests/x.py", "reason": "generated"}]},
                    "findings": [{"blocking": True, "summary": "x", "path": "alpha.py"}]}
        ok, problems = reviewcons.validate_review_coverage(artifact, ["alpha.py", "tests/x.py"])
        self.assertFalse(ok)
        self.assertTrue(any("contradictory" in p for p in problems), problems)
        # and the same shape WITHOUT the contradiction must pass, proving the
        # test isolates contradiction rather than some unrelated floor
        clean = {"coverage": {"files": ["alpha.py", "tests/x.py"], "excluded": []},
                 "findings": [{"blocking": True, "summary": "x", "path": "alpha.py"}]}
        ok2, problems2 = reviewcons.validate_review_coverage(clean, ["alpha.py", "tests/x.py"])
        self.assertTrue(ok2, problems2)

    def test_redundant_segment_exclusion_smuggling_fails(self):
        # 'subr//x.py' normalizes to 'subr/x.py' — the smuggle must register
        artifact = {"coverage": {"files": [],
                                 "excluded": [{"path": "subr//x.py", "reason": "no rationale needed?"}]},
                    "findings": []}
        ok, problems = reviewcons.validate_review_coverage(artifact, ["subr/x.py"])
        self.assertFalse(ok)
        self.assertTrue(any("excluded" in p for p in problems))

    def test_missing_or_malformed(self):
        self.assertTrue(reviewcons.coverage_problems(None))
        self.assertTrue(reviewcons.coverage_problems({"files": "x.py"}))
        self.assertTrue(reviewcons.coverage_problems({"files": [], "excluded": "x"}))
        self.assertFalse(reviewcons.coverage_problems({"files": ["x.py"], "excluded": []}))

    def _validate(self, coverage, scope, findings=None):
        artifact = {"coverage": coverage, "findings": findings or []}
        return reviewcons.validate_review_coverage(artifact, scope)[1]

    def test_empty_selection_is_not_clean_coverage(self):
        # spec: zero comments with empty selection are not clean coverage —
        # whatever the file types involved
        problems = self._validate({"files": []}, ["subr/x.py"])
        self.assertTrue(any("empty" in p for p in problems))
        problems = self._validate({"files": []}, ["tests/test_x.py"])
        self.assertTrue(any("empty" in p for p in problems),
                        "tests-only scope rubber-stamped empty must not pass either")

    def test_excluded_production_in_scope_is_not_clean(self):
        # spec: excluded production files of the scope are not clean coverage,
        # whatever the rationale
        coverage = {"files": ["tests/test_x.py"], "excluded": [{"path": "subr/x.py",
                                                                "reason": "too large"}]}
        problems = self._validate(coverage, ["subr/x.py", "tests/test_x.py"])
        self.assertTrue(any("excluded" in p for p in problems))

    def test_excluded_tests_with_rationale_do_not_invalidate(self):
        coverage = {"files": ["subr/x.py"],
                    "excluded": [{"path": "tests/test_x.py", "reason": "generated fixture"}]}
        problems = self._validate(coverage, ["subr/x.py", "tests/test_x.py"])
        self.assertEqual(problems, [])

    def test_excluded_tests_without_rationale_invalidate(self):
        coverage = {"files": ["subr/x.py"], "excluded": ["tests/test_x.py"]}
        problems = self._validate(coverage, ["subr/x.py", "tests/test_x.py"])
        self.assertTrue(any("rationale" in p for p in problems),
                        "a rationale-less exclusion is indistinguishable from silence")

    def test_unaccounted_tests_invalidate(self):
        coverage = {"files": ["subr/x.py"], "excluded": []}
        problems = self._validate(coverage, ["subr/x.py", "tests/test_x.py"])
        self.assertTrue(any("neither reviewed nor excluded" in p for p in problems),
                        "silence about an in-scope file is rubber-stamping by omission")

    def test_out_of_scope_production_exclusion_is_noise(self):
        # chain-carried production files are outside the assigned scope; their
        # exclusion from the focused review is expected and not invalidating
        coverage = {"files": ["subr/delta.py"], "excluded": ["subr/carried.py"]}
        problems = self._validate(coverage, ["subr/delta.py"])
        self.assertEqual(problems, [])


if __name__ == "__main__":
    unittest.main()
