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

from subr import cli, providers, store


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
        with patch("subr.providers.refresh"):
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
