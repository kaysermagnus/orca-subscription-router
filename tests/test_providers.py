import io
import json
import os
import shlex
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from unittest.mock import patch

from subr import cli, inventory as invmod, providers, router, store


class ProviderTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "sessions.db")
        env = patch.dict(os.environ, SUBR_HOME=tmp.name, SUBR_DEVIN_DB=self.path,
                         ORCA_CLI_COMMAND="orca-test")
        env.start()
        self.addCleanup(env.stop)

    def invoke(self, *args, code=0):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(args), code)
        return json.loads(out.getvalue()) if out.getvalue() else None

    def test_devin_preview_delta_and_manual_acus(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("CREATE TABLE sessions(id TEXT, last_activity_at INTEGER, metadata TEXT)")
            db.execute("INSERT INTO sessions VALUES (?,?,?)", ("s", int(time.time()), '{"total_acu_cost":1.25}'))
            db.commit()
            self.invoke("burn", "devin", "--tokens", "100", code=2)
            self.assertEqual(store.load_burns(), [])
            cfg = store.load_config()
            providers.preview_devin(cfg)
            self.assertEqual(cfg["subscriptions"]["devin"]["snapshot"][0]["acus"], 1.25)
            self.assertEqual(store.load_burns(), [])
            self.assertEqual(providers.sync_devin()["acus"], 1.25)
            self.assertEqual(providers.sync_devin()["imported"], 0)
            db.execute("UPDATE sessions SET metadata = '{\"total_acu_cost\":1.75}'")
            db.commit()
            self.assertEqual(providers.sync_devin()["acus"], 0.5)
            burn = self.invoke("burn", "devin", "--acus", "0.25", "--json")
            self.assertEqual(burn["windows"]["monthly"]["used"], 2)
            self.assertNotIn("tokens", burn["burn"])

    @patch("subr.cli.subprocess.run")
    @patch("subr.providers.probe")
    def test_launch_skips_exhausted_group_and_stale_models(self, probe, run):
        run.return_value.returncode = 0
        models = [{"id": "gemini-4-neon", "label": "Neon"},
                  {"id": "claude-opus-5-5", "label": "Opus"}]
        groups = [{"name": label, "description": "Models: " + label, "buckets": [
            {"window": "weekly", "remaining_fraction": 1},
            {"window": "5h", "remaining_fraction": remaining}
        ]} for label, remaining in [("Neon", .6), ("Opus", 0)]]
        probe.side_effect = [
            {"result": {"agents": [{"id": "antigravity"}]}},
            {"result": [{"agent": "antigravity", "models": models}]},
            {"command": {"data": {"groups": groups}}},
        ]
        self.invoke("route", "--launch", "--task", "review it", "--json")
        run.assert_called_once_with(["orca-test", "agent", "launch", "--agent", "antigravity",
                                     "--model", "gemini-4-neon", "--prompt", "review it", "--json"])

    @patch("subr.cli.subprocess.run")
    @patch("subr.providers.probe", return_value={"result": {"agents": [{"id": "devin"}]}})
    def test_devin_free_and_explicit_launch_only(self, probe, run):
        run.return_value.stdout = json.dumps({"families": [{"family_uid": "swe-2-1", "variants": [
            {"model_uid": "swe-2-1-high", "cost_tier": "Free", "max_context_tokens": 262144},
        ]}]})
        store.append_burn({"sub": "devin", "ts": time.time(), "acus": 250})
        task = "review it's $(example)"
        args = ["route", "--orca", "--task", task, "--json"]
        result = self.invoke(*args)
        self.assertEqual(result["cost_tier"], "Free")
        self.assertEqual(result["windows"], {})
        self.assertEqual(result["max_context_tokens"], 262144)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.args[0][:3], ["devin", "models", "list"])
        run.return_value.returncode = 0
        self.invoke(*args, "--launch")
        command = run.call_args.args[0]
        self.assertEqual(command[:4], ["orca-test", "terminal", "create", "--command"])
        self.assertEqual(shlex.split(command[4]), ["devin", "--model", "swe-2-1-high", "--", task])

    @patch("subr.providers.subprocess.run")
    def test_only_verified_standalone_models(self, run):
        run.return_value.stdout = json.dumps({"families": [{"family_uid": "swe-2-1", "variants": [
            {"model_uid": "swe-2-1-medium", "cost_summary": "$1"},
            {"model_uid": "swe-2-1-high-priority", "cost_tier": "Free"},
            {"model_uid": "swe-2-1-high-lightning", "cost_tier": "Free"},
            {"model_uid": "fusion-sidekick-swe-2-1-medium", "cost_tier": "Free"},
            {"model_uid": "swe-2-1-max", "cost_tier": "Free"},
        ]}]})
        self.assertEqual(list(providers.free_swe_models()), ["swe-2-1-max"])

    @patch("subr.providers.free_swe_models")
    def test_task_fit_and_specialist_fallback(self, catalog):
        catalog.return_value = {
            model: {"family": family, "level": level, "capabilities": ["coding", "fast", "reasoning", "long-context"],
                    "max_context_tokens": 262144, "cost_tier": "Free"}
            for family, level in [("swe-2-1", "medium"), ("swe-2-1", "max"), ("swe-2-flash", "medium")]
            for model in [family + "-" + level]
        }
        # devin_model_families is the live CLI probe; without this patch the
        # test silently depends on a machine-local devin installation and
        # diverges on CLI-less hosts (CI), where discovery fails closed.
        with patch("subr.providers.refresh"), \
                patch("subr.providers.devin_model_families", return_value=[]):
            for task, expected in [("quick typo", "swe-2-flash-medium"), ("fix a bug", "swe-2-1-medium"),
                                   ("refactor the repo", "swe-2-1-max")]:
                self.assertEqual(self.invoke("route", "--task", task, "--json")["model"], expected)
            self.assertNotEqual(self.invoke("route", "--task", "review screenshot", "--json")["sub"], "devin")
            catalog.side_effect = OSError("offline")
            self.assertNotEqual(self.invoke("route", "--task", "fix a bug", "--json")["sub"], "devin")

    @patch("subr.router.list_local_models", return_value=["local"])
    @patch("subr.cli.subprocess.run")
    @patch("subr.providers.probe", side_effect=[
        {"result": {"agents": [{"id": "antigravity"}]}}, OSError("offline")])
    def test_offline_never_launches_local_as_orca_agent(self, probe, run, models):
        self.invoke("route", "--launch", "--task", "review it", code=2)
        run.assert_not_called()


def agy_group(name, labels, five_hour=0.6, weekly=0.8):
    return {"name": name,
            "description": "Models within this group: " + ", ".join(labels),
            "buckets": [
                {"window": "weekly", "remaining_fraction": weekly,
                 "reset_time": "2026-12-27T00:00:00Z"},
                {"window": "5h", "remaining_fraction": five_hour,
                 "reset_time": "2026-12-20T20:00:00Z"},
            ]}


def orca_model(model_id, label):
    return {"id": model_id, "label": label}


class AntigravityQuotaNormalizationTests(unittest.TestCase):
    def models(self):
        return [orca_model("gemini-4-neon", "Gemini Neon"),
                orca_model("claude-opus-5-5", "Claude Opus 5.5"),
                orca_model("gpt-5.5", "GPT 5.5")]

    def test_claude_and_gpt_share_one_group_while_gemini_is_separate(self):
        normalized = providers.normalize_antigravity_usage(self.models(), [
            agy_group("Gemini Models", ["Gemini Neon"]),
            agy_group("Claude and GPT models", ["Claude Opus 5.5", "GPT 5.5"]),
        ])
        self.assertEqual(normalized["models"]["claude-opus-5-5"], "Claude and GPT models")
        self.assertEqual(normalized["models"]["gpt-5.5"], "Claude and GPT models")
        self.assertEqual(normalized["models"]["gemini-4-neon"], "Gemini Models")
        self.assertNotEqual(normalized["models"]["claude-opus-5-5"],
                            normalized["models"]["gemini-4-neon"])
        self.assertIn("reset_ts", normalized["groups"]["Gemini Models"]["5h"])

    def test_malformed_fraction_invalidates_only_that_shared_group(self):
        malformed = agy_group("Claude and GPT models", ["Claude Opus 5.5", "GPT 5.5"])
        malformed["buckets"][1]["remaining_fraction"] = 1.2
        normalized = providers.normalize_antigravity_usage(self.models(), [
            agy_group("Gemini Models", ["Gemini Neon"]), malformed])
        self.assertIn("gemini-4-neon", normalized["models"])
        self.assertNotIn("claude-opus-5-5", normalized["models"])
        self.assertIn("claude-opus-5-5", normalized["unmapped_models"])
        self.assertTrue(any("remaining_fraction" in p for p in normalized["problems"]))

    def test_missing_or_unmapped_groups_fail_closed_without_model_scoped_fallback(self):
        normalized = providers.normalize_antigravity_usage(self.models(), [
            agy_group("Gemini Models", ["Gemini Neon"])])
        self.assertIn("claude-opus-5-5", normalized["unmapped_models"])
        self.assertIn("gpt-5.5", normalized["unmapped_models"])
        self.assertNotIn("claude-opus-5-5", normalized["models"])
        self.assertNotIn("gpt-5.5", normalized["models"])

    def test_ambiguous_shared_group_label_is_unverifiable(self):
        normalized = providers.normalize_antigravity_usage(self.models(), [
            agy_group("Gemini Models", ["Gemini Neon", "Claude Opus 5.5"]),
            agy_group("Claude and GPT models", ["Claude Opus 5.5", "GPT 5.5"]),
        ])
        self.assertIn("claude-opus-5-5", normalized["unmapped_models"])
        self.assertNotIn("claude-opus-5-5", normalized["models"])
        self.assertTrue(any("ambiguous" in p for p in normalized["problems"]))

    def test_inventory_leaves_unmapped_model_unverifiable(self):
        cfg = {"subscriptions": {"antigravity": {
            "enabled": True, "windows": {},
            "models": {
                "gemini-4-neon": {"capabilities": ["reasoning"], "family": "google",
                                  "tier": "frontier", "max_context_tokens": 1000000},
                "claude-opus-5-5": {"capabilities": ["reasoning"], "family": "anthropic",
                                    "tier": "frontier", "max_context_tokens": 200000},
            },
        }}}

        def fake_refresh(cfg, installed_only=False):
            cfg["subscriptions"]["antigravity"]["live"] = {
                "groups": {"Gemini Models": {
                    "5h": {"remaining_fraction": 0.4},
                    "weekly": {"remaining_fraction": 0.8},
                }},
                "models": {"gemini-4-neon": "Gemini Models"},
                "unmapped_models": {"claude-opus-5-5": "no resolvable shared quota group"},
                "catalog_models": {"gemini-4-neon": "Gemini Neon",
                                   "claude-opus-5-5": "Claude Opus 5.5"},
            }
            return {}

        with patch("subr.inventory.providers.refresh", side_effect=fake_refresh), \
             patch("subr.inventory.unimported_usage", return_value={}):
            inventory, pol, problems, meta = invmod.assemble(cfg)
        rows = {m["model"]: m for m in inventory}
        self.assertEqual(rows["gemini-4-neon"]["frontier_fraction"], 0.4)
        self.assertEqual(rows["gemini-4-neon"]["quota_group"], "Gemini Models")
        self.assertIsNone(rows["claude-opus-5-5"]["frontier_fraction"])
        self.assertIsNone(rows["claude-opus-5-5"]["quota_group"])
        self.assertTrue(rows["claude-opus-5-5"]["capacity_unmapped"])

    def test_live_bound_inventory_ignores_stale_manual_exhaustion(self):
        now = time.time()
        manual_burns = [{"ts": now - 3600, "sub": "antigravity",
                         "model": "gemini-4-neon", "tokens": 250000}]
        cfg = {"subscriptions": {"antigravity": {
            "enabled": True,
            "windows": {"weekly": {"type": "rolling", "seconds": 604800, "limit": 200000}},
            "models": {"gemini-4-neon": {"capabilities": ["reasoning"], "family": "google",
                                          "tier": "frontier", "max_context_tokens": 1000000}},
        }}}

        def fake_refresh(cfg, installed_only=False):
            cfg["subscriptions"]["antigravity"]["live"] = {
                "groups": {"Gemini Models": {
                    "5h": {"remaining_fraction": 1.0, "reset_time": now + 1800},
                    "weekly": {"remaining_fraction": 1.0, "reset_time": now + 604800},
                }},
                "models": {"gemini-4-neon": "Gemini Models"},
                "unmapped_models": {},
                "catalog_models": {"gemini-4-neon": "Gemini Neon"},
            }
            return {}

        with patch("subr.inventory.providers.refresh", side_effect=fake_refresh), \
             patch("subr.inventory.store.load_burns",
                   side_effect=lambda sub=None: [b for b in manual_burns if sub is None or b.get("sub") == sub]), \
             patch("subr.inventory.unimported_usage", return_value={}):
            inventory, pol, problems, meta = invmod.assemble(cfg)
        row = next(m for m in inventory if m["model"] == "gemini-4-neon")
        self.assertEqual(row["frontier_fraction"], 1.0)
        self.assertFalse(row["exhausted"])
        self.assertEqual(row["quota_group"], "Gemini Models")
        self.assertEqual(row["conservation"]["kind"], "fixed")

    def test_live_bound_inventory_exhaustion_not_diluted_by_manual_headroom(self):
        cfg = {"subscriptions": {"antigravity": {
            "enabled": True,
            "windows": {"weekly": {"type": "rolling", "seconds": 604800, "limit": 200000}},
            "models": {"gemini-4-neon": {"capabilities": ["reasoning"], "family": "google",
                                          "tier": "frontier", "max_context_tokens": 1000000}},
        }}}

        def fake_refresh(cfg, installed_only=False):
            cfg["subscriptions"]["antigravity"]["live"] = {
                "groups": {"Gemini Models": {
                    "5h": {"remaining_fraction": 0.0},
                    "weekly": {"remaining_fraction": 0.8},
                }},
                "models": {"gemini-4-neon": "Gemini Models"},
                "unmapped_models": {},
                "catalog_models": {"gemini-4-neon": "Gemini Neon"},
            }
            return {}

        with patch("subr.inventory.providers.refresh", side_effect=fake_refresh), \
             patch("subr.inventory.unimported_usage", return_value={}):
            inventory, pol, problems, meta = invmod.assemble(cfg)
        row = next(m for m in inventory if m["model"] == "gemini-4-neon")
        self.assertEqual(row["frontier_fraction"], 0.0)
        self.assertTrue(row["exhausted"])

    def test_unmapped_inventory_does_not_infer_capacity_from_manual_headroom(self):
        cfg = {"subscriptions": {"antigravity": {
            "enabled": True,
            "windows": {"weekly": {"type": "rolling", "seconds": 604800, "limit": 200000}},
            "models": {"gemini-4-neon": {"capabilities": ["reasoning"], "family": "google",
                                          "tier": "frontier", "max_context_tokens": 1000000}},
        }}}

        def fake_refresh(cfg, installed_only=False):
            cfg["subscriptions"]["antigravity"]["live"] = {
                "groups": {},
                "models": {},
                "unmapped_models": {"gemini-4-neon": "no resolvable shared quota group"},
                "catalog_models": {"gemini-4-neon": "Gemini Neon"},
            }
            return {}

        with patch("subr.inventory.providers.refresh", side_effect=fake_refresh), \
             patch("subr.inventory.unimported_usage", return_value={}):
            inventory, pol, problems, meta = invmod.assemble(cfg)
        row = next(m for m in inventory if m["model"] == "gemini-4-neon")
        self.assertIsNone(row["frontier_fraction"])
        self.assertTrue(row["capacity_unmapped"])

    def test_direct_advisory_route_still_enforces_manual_window(self):
        now = time.time()
        manual_burns = [{"ts": now - 3600, "sub": "antigravity",
                         "model": "gemini-4-neon", "tokens": 250000}]
        cfg = {"local": {"enabled": False}, "subscriptions": {"antigravity": {
            "enabled": True,
            "windows": {"weekly": {"type": "rolling", "seconds": 604800, "limit": 200000}},
            "models": {"gemini-4-neon": {"capabilities": ["reasoning"], "family": "google",
                                          "tier": "frontier", "max_context_tokens": 1000000}},
            "live": {
                "groups": {"Gemini Models": {
                    "5h": {"remaining_fraction": 1.0},
                    "weekly": {"remaining_fraction": 1.0},
                }},
                "models": {"gemini-4-neon": "Gemini Models"},
            },
        }}}
        with patch("subr.router.store.load_burns",
                   side_effect=lambda sub=None: [b for b in manual_burns if sub is None or b.get("sub") == sub]):
            result = router.route(cfg, "review the architectural change", now=now)
        self.assertIsNone(result["sub"])
        self.assertEqual(result["source"], "none")

    def test_advisory_route_skips_unmapped_model_without_key_error(self):
        cfg = {"local": {"enabled": False}, "subscriptions": {"antigravity": {
            "enabled": True, "windows": {},
            "models": {"claude-opus-5-5": {
                "capabilities": ["reasoning"], "preference": 1, "family": "anthropic",
                "tier": "frontier", "max_context_tokens": 200000}},
            "live": {"models": {}, "groups": {},
                     "catalog_models": {"claude-opus-5-5": "Claude Opus 5.5"},
                     "unmapped_models": {"claude-opus-5-5": "no resolvable shared quota group"}},
        }}}
        result = router.route(cfg, "review the architectural change")
        self.assertIsNone(result["sub"])

    def test_refresh_retains_cataloged_unmapped_models_as_fail_closed_entries(self):
        cfg = {"subscriptions": {"antigravity": {"enabled": True, "models": {
            "gemini-4-neon": {}, "claude-opus-5-5": {}, "gpt-5.5": {}}}}}
        catalog = self.models()
        with patch("subr.providers.probe", side_effect=[
                {"result": [{"agent": "antigravity", "models": catalog}]},
                {"command": {"data": {"groups": [agy_group("Gemini Models", ["Gemini Neon"])]}}}]):
            providers.refresh(cfg)
        live = cfg["subscriptions"]["antigravity"]["live"]
        self.assertEqual(set(cfg["subscriptions"]["antigravity"]["models"]),
                         {"gemini-4-neon", "claude-opus-5-5", "gpt-5.5"})
        self.assertEqual(live["models"], {"gemini-4-neon": "Gemini Models"})
        self.assertIn("claude-opus-5-5", live["unmapped_models"])
        self.assertIn("gpt-5.5", live["unmapped_models"])
