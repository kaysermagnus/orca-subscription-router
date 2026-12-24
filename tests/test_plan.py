"""Tests for phase planning: classification, rubric, matrix, bands, ordering."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from subr import plan as planmod
from subr import policy as P


def pol():
    return P.load_policy({"orchestration": {}})


def swe(model, effort, family="swe-2-1", caps=("coding", "reasoning", "long-context")):
    return {"sub": "devin", "model": model, "source": "swe", "verified_free": True,
            "effort": effort, "swe_family": family, "family": "swe", "tier": "swe",
            "capabilities": list(caps), "max_context_tokens": 262000}


def frontier(sub, model, family, frac, caps=("coding", "reasoning", "long-context", "vision"),
             ctx=200000, kind="rolling", ts=1000.0, manual=False, tier="frontier"):
    entry = {"sub": sub, "model": model, "source": "subscription", "family": family,
             "tier": tier, "capabilities": list(caps), "max_context_tokens": ctx,
             "frontier_fraction": frac, "conservation": {"kind": kind, "ts": ts},
             "manual_evidence": manual, "exhausted": frac <= 0}
    if sub == "antigravity":
        group = "Gemini Models" if model.startswith("gemini") else "Claude and GPT models"
        entry.update(quota_group=group, quota_probe_ts=ts, quota_windows={
            "5h": {"remaining_fraction": frac, "reset_ts": ts + 3600},
            "weekly": {"remaining_fraction": frac, "reset_ts": None},
        })
    return entry


def full_inventory():
    return [
        swe("swe-2-flash-medium", "medium", family="swe-2-flash", caps=("coding", "fast")),
        swe("swe-2-1-low", "low", caps=("coding", "fast")),
        swe("swe-2-1-medium", "medium"),
        swe("swe-2-1-high", "high"),
        swe("swe-2-1-max", "max"),
        frontier("claude", "claude-opus-4-5", "anthropic", 0.9),
        frontier("codex", "gpt-5.5", "openai", 0.9),
        frontier("antigravity", "gemini-4-neon", "google", 0.9, ctx=1000000),
        # Hosted frontier capacity is launchable through the antigravity
        # integration even when the standalone Claude/Codex integrations are not.
        frontier("antigravity", "claude-opus-5-5", "anthropic", 0.9),
    ]


class TestClassification(unittest.TestCase):
    def test_all_five_levels(self):
        cases = [
            ("fix typo in readme", "trivial"),
            ("add unit tests for the parser", "low"),
            ("implement a new endpoint for users", "medium"),
            ("refactor reporting across services", "high"),
            ("production payment authorization migration", "critical"),
        ]
        for task, want in cases:
            _, _, level, _, _ = planmod.classify(task)
            self.assertEqual(level, want, task)

    def test_unclear_scope_defaults_medium_with_reason(self):
        complexity, _, _, reasons, _ = planmod.classify("clean up the router")
        self.assertEqual(complexity, "medium")
        self.assertTrue(any("unclear scope" in r for r in reasons))

    def test_impact_dominates_complexity(self):
        complexity, impact, level, reasons, _ = planmod.classify("change production payment authorization")
        self.assertEqual(level, "critical")
        self.assertEqual(impact, "critical")
        self.assertTrue(any("impact override" in r for r in reasons))

    def test_cosmetic_is_trivial_regardless_of_file_count(self):
        _, impact, level, _, _ = planmod.classify("fix spelling typo in documentation wording")
        self.assertEqual(level, "trivial")

    def test_local_advice_raises_but_never_lowers(self):
        _, _, level, reasons, _ = planmod.classify("fix typo in readme", local_advice="high")
        self.assertEqual(level, "high")
        self.assertTrue(any("raised" in r for r in reasons))
        _, _, level, _, _ = planmod.classify("production payment migration", local_advice="low")
        self.assertEqual(level, "critical")

    def test_invalid_local_advice_ignored(self):
        _, _, level, _, _ = planmod.classify("fix typo", local_advice="banana")
        self.assertEqual(level, "trivial")


class TestMatrix(unittest.TestCase):
    def test_matrix_shape(self):
        shapes = {
            "trivial": ["implement", "checks"],
            "low": ["plan", "implement", "checks"],
            "medium": ["research", "plan", "implement", "checks", "review"],
            "high": ["research", "plan", "implement", "checks", "review"],
            "critical": ["research", "plan", "implement", "checks", "review"],
        }
        for level, roles in shapes.items():
            got = [p["role"] for p in planmod.phases_for(level)]
            self.assertEqual(got, roles, level)

    def test_critical_review_requires_independence(self):
        rev = [p for p in planmod.phases_for("critical") if p["role"] == "review"][0]
        self.assertTrue(rev["independent_family"])
        rev = [p for p in planmod.phases_for("high") if p["role"] == "review"][0]
        self.assertFalse(rev.get("independent_family", False))


class TestSweSelection(unittest.TestCase):
    def test_flash_family_for_trivial(self):
        m, err = planmod.select_swe(full_inventory(), "flash", "implement", {"coding"})
        self.assertIsNone(err)
        self.assertEqual(m["swe_family"], "swe-2-flash")

    def test_exact_effort_preferred(self):
        m, _ = planmod.select_swe(full_inventory(), "high", "implement", {"coding"})
        self.assertEqual(m["model"], "swe-2-1-high")

    def test_missing_effort_picks_nearest_higher(self):
        inv = [x for x in full_inventory() if x["model"] != "swe-2-1-high"]
        m, _ = planmod.select_swe(inv, "high", "implement", {"coding"})
        self.assertEqual(m["effort"], "max")

    def test_capability_gap_blocks(self):
        m, err = planmod.select_swe(full_inventory(), "high", "implement", {"coding", "vision"})
        self.assertIsNone(m)
        self.assertIn("vision", err)


class TestFrontierSelection(unittest.TestCase):
    def test_family_prior_preferred(self):
        m, err, _ = planmod.select_frontier(full_inventory(), "plan", "high", {"coding"}, pol(),
                                            prefer_family="anthropic")
        self.assertEqual(m["family"], "anthropic")

    def test_independence_excludes_planner_family(self):
        m, err, _ = planmod.select_frontier(full_inventory(), "review", "critical", {"coding"}, pol(),
                                            exclude_families={"anthropic"}, prefer_family="openai")
        self.assertEqual(m["family"], "openai")

    def test_no_independent_family_blocks(self):
        inv = [x for x in full_inventory() if x["family"] == "anthropic"]
        m, err, _ = planmod.select_frontier(inv, "review", "critical", {"coding"}, pol(),
                                            exclude_families={"anthropic"})
        self.assertIsNone(m)
        self.assertIn("no eligible frontier", err)

    def test_exhausted_band_never_eligible(self):
        m, err, _ = planmod.select_frontier(full_inventory(), "plan", "high", {"coding"}, pol())
        inv = [frontier("claude", "opus", "anthropic", 0.0)]
        m, err, _ = planmod.select_frontier(inv, "plan", "high", {"coding"}, pol())
        self.assertIsNone(m)

    def test_unrounded_boundary(self):
        # 79.96% must evaluate in the 50-80 band even though it displays as 80.0
        inv = [frontier("claude", "opus", "anthropic", 0.7996)]
        m, _, _ = planmod.select_frontier(inv, "plan", "high", {"coding"}, pol())
        self.assertIsNotNone(m)  # high work is allowed in the 50-80 band
        # but medium work is not
        m, err, _ = planmod.select_frontier(inv, "plan", "medium", {"coding"}, pol())
        self.assertIsNone(m)

    def test_critical_only_band(self):
        inv = [frontier("claude", "opus", "anthropic", 0.10)]
        m, _, _ = planmod.select_frontier(inv, "plan", "critical", {"coding"}, pol())
        self.assertIsNotNone(m)
        m, err, _ = planmod.select_frontier(inv, "plan", "high", {"coding"}, pol())
        self.assertIsNone(m)

    def test_opt_in_band_requires_confirmation(self):
        inv = [frontier("claude", "opus", "anthropic", 0.03)]
        m, err, _ = planmod.select_frontier(inv, "plan", "critical", {"coding"}, pol(), opt_in=False)
        self.assertIsNone(m)
        m, err, notes = planmod.select_frontier(inv, "plan", "critical", {"coding"}, pol(), opt_in=True)
        self.assertIsNotNone(m)
        self.assertTrue(any("opt-in" in n for n in notes))

    def test_conservation_fixed_expiring_first(self):
        inv = [
            frontier("claude", "opus", "anthropic", 0.9, kind="rolling", ts=5000.0),
            frontier("codex", "gpt", "openai", 0.9, kind="fixed", ts=2000.0),
        ]
        m, _, _ = planmod.select_frontier(inv, "plan", "high", {"coding"}, pol())
        self.assertEqual(m["sub"], "codex")  # fixed expiring first despite no family prior match

    def test_idle_rolling_before_unknown(self):
        inv = [
            frontier("a", "m1", "anthropic", 0.9, kind="unknown", ts=None),
            frontier("b", "m2", "anthropic", 0.9, kind="idle-rolling", ts=None),
        ]
        m, _, _ = planmod.select_frontier(inv, "plan", "high", {"coding"}, pol())
        self.assertEqual(m["sub"], "b")

    def test_manual_evidence_noted(self):
        inv = [frontier("copilot", "gpt-4.1", "openai", 0.9, manual=True)]
        m, _, notes = planmod.select_frontier(inv, "plan", "high", {"coding"}, pol())
        self.assertTrue(any("manual-evidence" in n for n in notes))

    def test_missing_family_ineligible_for_independence_roles(self):
        inv = [frontier("x", "m", None, 0.9)]
        m, err, _ = planmod.select_frontier(inv, "review", "critical", {"coding"}, pol())
        self.assertIsNone(m)

    def test_standard_tier_ineligible_for_frontier(self):
        inv = [frontier("x", "haiku", "anthropic", 0.9, tier="standard")]
        m, err, _ = planmod.select_frontier(inv, "plan", "high", {"coding"}, pol())
        self.assertIsNone(m)

    def test_small_context_ineligible(self):
        inv = [frontier("x", "tiny", "anthropic", 0.9, ctx=4096)]
        m, err, _ = planmod.select_frontier(inv, "plan", "high", {"coding"}, pol())
        self.assertIsNone(m)


class TestPreviewContract(unittest.TestCase):
    def test_critical_full_assignment(self):
        out = planmod.build_preview("production payment migration", full_inventory(), pol())
        self.assertFalse(out["blocked"])
        by_role = {p["role"]: p for p in out["phases"]}
        self.assertEqual(by_role["plan"]["model"], "claude-opus-4-5")
        self.assertEqual(by_role["implement"]["agent"], "devin")
        self.assertNotEqual(by_role["review"]["agent"], by_role["plan"]["agent"])
        fams = {"claude-opus-4-5": "anthropic", "gpt-5.5": "openai"}
        self.assertEqual(fams[by_role["review"]["model"]], "openai")

    def test_trivial_no_frontier(self):
        out = planmod.build_preview("fix typo", full_inventory(), pol())
        self.assertFalse(any(p["allocation"] == "frontier" for p in out["phases"]))

    def test_blocked_when_reviewer_unavailable(self):
        inv = [x for x in full_inventory() if x["source"] == "swe" or x["family"] == "anthropic"]
        out = planmod.build_preview("production payment migration", inv, pol())
        rev = [p for p in out["phases"] if p["role"] == "review"][0]
        self.assertIsNotNone(rev["blocker"])
        self.assertIsNone(rev["model"])
        self.assertTrue(out["blocked"])

    def test_null_ids_not_invented(self):
        out = planmod.build_preview("implement feature", [], pol())
        for p in out["phases"]:
            if p["role"] == "checks":
                continue
            if p["blocker"]:
                self.assertIsNone(p["model"])
                self.assertIsNone(p["agent"])

    def test_output_keys(self):
        out = planmod.build_preview("implement feature", full_inventory(), pol())
        for key in ("complexity", "impact", "level", "reasons", "phases"):
            self.assertIn(key, out)
        for p in out["phases"]:
            for key in ("purpose", "role", "required_capabilities", "agent", "model",
                        "allocation", "reason", "blocker"):
                self.assertIn(key, p, f"{p['role']}.{key}")


class TestPolicyValidation(unittest.TestCase):
    def test_valid_default(self):
        self.assertEqual(P.validate_policy(pol()), [])

    def test_overlapping_or_unordered_bands_rejected(self):
        p = pol()
        p["band_boundaries"] = [0.5, 0.2, 0.5, 0.8]
        self.assertTrue(P.validate_policy(p))

    def test_invalid_correction_limits(self):
        p = pol()
        p["corrections"]["total_attempts_cap"] = 0
        self.assertTrue(P.validate_policy(p))
        p = pol()
        p["corrections"]["post_diagnosis_limit"] = 9
        p["corrections"]["total_attempts_cap"] = 5
        self.assertTrue(P.validate_policy(p))

    def test_band_boundaries_exact(self):
        b = pol()["band_boundaries"]
        self.assertEqual(P.band_of(0.0, b), "never")
        self.assertEqual(P.band_of(0.04, b), "opt-in")
        self.assertEqual(P.band_of(0.05, b), "critical-only")
        self.assertEqual(P.band_of(0.20, b), "required")
        self.assertEqual(P.band_of(0.50, b), "high-work")
        self.assertEqual(P.band_of(0.80, b), "all")
        self.assertEqual(P.band_of(1.0, b), "all")


class TestPreviewImmutability(unittest.TestCase):
    """End-to-end: `subr plan` never mutates the ledger or creates state."""

    def setUp(self):
        import tempfile
        self.tmp = tempfile.mkdtemp()
        self._old = os.environ.get("SUBR_HOME")
        os.environ["SUBR_HOME"] = self.tmp
        os.environ["CLAUDE_HOME"] = self.tmp
        os.environ["CODEX_HOME"] = self.tmp

    def tearDown(self):
        if self._old is None:
            os.environ.pop("SUBR_HOME", None)
        else:
            os.environ["SUBR_HOME"] = self._old

    def test_ledger_byte_identical_and_no_state_created(self):
        import io
        from contextlib import redirect_stdout, redirect_stderr
        from unittest.mock import patch
        from subr import cli, store
        # seed the ledger so "unchanged" is meaningful
        store.append_burn({"ts": 100.0, "sub": "claude", "model": "m", "tokens": 5})
        with open(store.burns_path(), "rb") as f:
            before = f.read()
        out = io.StringIO()
        with patch("subr.inventory.providers.refresh", return_value={}),              patch("subr.inventory.providers.discover_devin"),              patch("subr.inventory.providers.sync_devin", return_value={"imported": 0}),              redirect_stdout(out), redirect_stderr(io.StringIO()):
            code = cli.main(["plan", "--task", "implement a small feature", "--json"])
        with open(store.burns_path(), "rb") as f:
            after = f.read()
        self.assertEqual(before, after)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "orchestrator")))
        import json as J
        preview = J.loads(out.getvalue())  # pure JSON parses
        self.assertIn("phases", preview)
        self.assertIn(code, (0, 2))

    def test_preview_quota_probe_evidence_remains_memory_only(self):
        import io
        from contextlib import redirect_stdout, redirect_stderr
        from unittest.mock import patch
        from subr import cli, store
        store.append_burn({"ts": 100.0, "sub": "claude", "model": "m", "tokens": 5})

        def state_tree():
            tree = {}
            for dirpath, _, names in os.walk(self.tmp):
                for name in names:
                    path = os.path.join(dirpath, name)
                    with open(path, "rb") as f:
                        tree[os.path.relpath(path, self.tmp)] = f.read()
            return tree

        def probing_refresh(cfg, installed_only=False):
            # Simulate a live Antigravity probe populating shared-quota evidence.
            cfg["subscriptions"]["antigravity"]["live"] = {
                "groups": {"Claude and GPT models": {
                    "5h": {"remaining_fraction": 0.5, "reset_ts": 2000.0},
                    "weekly": {"remaining_fraction": 0.8, "reset_ts": None}}},
                "models": {"claude-opus-5-5": "Claude and GPT models"},
                "unmapped_models": {}, "catalog_models": {"claude-opus-5-5": "Claude Opus"},
            }
            return {}

        before = state_tree()
        out = io.StringIO()
        with patch("subr.inventory.providers.refresh", side_effect=probing_refresh), \
             patch("subr.inventory.providers.discover_devin"), \
             patch("subr.inventory.providers.sync_devin", return_value={"imported": 0}), \
             patch("subr.inventory.unimported_usage", return_value={}), \
             redirect_stdout(out), redirect_stderr(io.StringIO()):
            cli.main(["plan", "--task", "implement a small feature", "--json"])
        self.assertEqual(before, state_tree())
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "orchestrator")))

    def test_exit_codes(self):
        import io
        from contextlib import redirect_stdout, redirect_stderr
        from unittest.mock import patch
        from subr import cli
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["plan", "--task", ""]), 2)  # invalid input
        out = io.StringIO()
        from subr import policy as PM
        empty_pol = PM.load_policy({"orchestration": {}})
        with patch("subr.cli.invmod.assemble", return_value=([], empty_pol, [], {})),              redirect_stdout(out), redirect_stderr(io.StringIO()):
            # empty inventory -> blocked -> 2
            code = cli.main(["plan", "--task", "implement feature", "--json"])
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
