"""Unit tests for window math + routing. Stdlib unittest only."""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from subr import router, store, windows as W


def burn(ts, tokens=1000, sub="claude", model="m"):
    return {"ts": ts, "tokens": tokens, "sub": sub, "model": model}


class TestRolling5h(unittest.TestCase):
    H5 = {"type": "rolling", "seconds": 18000, "limit": 5000}

    def test_empty_window_fully_available(self):
        st = W.window_state([], self.H5, now=100000.0)
        self.assertEqual(st["used"], 0)
        self.assertFalse(st["exhausted"])
        self.assertIsNone(st["frees_ts"])

    def test_burn_inside_window_counts(self):
        burns = [burn(99000.0, 2000)]  # 1000s ago, inside 5h
        st = W.window_state(burns, self.H5, now=100000.0)
        self.assertEqual(st["used"], 2000)
        self.assertFalse(st["exhausted"])

    def test_burn_older_than_5h_aged_out(self):
        burns = [burn(100000.0 - 18001, 2000)]  # 1s past the 5h edge
        st = W.window_state(burns, self.H5, now=100000.0)
        self.assertEqual(st["used"], 0)
        self.assertFalse(st["exhausted"])

    def test_expiry_is_when_oldest_burn_ages_out(self):
        burns = [burn(90000.0, 1000)]  # 10000s ago
        st = W.window_state(burns, self.H5, now=100000.0)
        self.assertAlmostEqual(st["reset_ts"], 90000.0 + 18000)
        # fully free when newest burn ages out
        self.assertAlmostEqual(st["frees_ts"], 108000.0)

    def test_exhaustion_and_partial_window(self):
        burns = [burn(99000.0, 3000), burn(95000.0, 2000)]
        st = W.window_state(burns, self.H5, now=100000.0)
        self.assertEqual(st["used"], 5000)
        self.assertTrue(st["exhausted"])
        self.assertEqual(st["remaining"], 0)
        self.assertAlmostEqual(st["reset_in_s"], 95000.0 + 18000 - 100000.0)


class TestWeeklyMonthly(unittest.TestCase):
    WEEK = {"type": "rolling", "seconds": 604800, "limit": 10000}
    MONTH = {"type": "monthly", "limit": 10000}

    def test_weekly_counts_7_days(self):
        burns = [burn(500000.0, 4000)]  # ~5.8 days ago
        st = W.window_state(burns, self.WEEK, now=1000000.0)
        self.assertEqual(st["used"], 4000)
        burns8d = [burn(1000000.0 - 8 * 86400, 4000)]
        st = W.window_state(burns8d, self.WEEK, now=1000000.0)
        self.assertEqual(st["used"], 0)

    def test_monthly_resets_on_month_boundary(self):
        # 2026-12-19 12:00 UTC
        import datetime as dt
        now = dt.datetime(2026, 12, 19, 12, 0, tzinfo=dt.timezone.utc).timestamp()
        burns = [burn(now - 86400, 7000)]  # yesterday, same month
        st = W.window_state(burns, self.MONTH, now=now)
        self.assertEqual(st["used"], 7000)
        # burn from November must NOT count in December
        nov = dt.datetime(2026, 11, 30, 12, 0, tzinfo=dt.timezone.utc).timestamp()
        st = W.window_state([burn(nov, 9000)], self.MONTH, now=now)
        self.assertEqual(st["used"], 0)
        # reset is Jan 1
        self.assertGreater(st["frees_ts"], now)
        self.assertTrue(W.window_state([burn(now, 10000)], self.MONTH, now=now)["exhausted"])


class TestRouting(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        os.environ["SUBR_HOME"] = self.tmp
        self.cfg = {
            "local": {"enabled": True, "base_url": "", "capabilities": ["coding", "fast"]},
            "subscriptions": {
                "alpha": {
                    "enabled": True,
                    "windows": {"h5": {"type": "rolling", "seconds": 18000, "limit": 5000}},
                    "models": {
                        "big": {"capabilities": ["coding", "reasoning", "long-context"], "preference": 30},
                        "small": {"capabilities": ["fast"], "preference": 5},
                    },
                },
                "beta": {
                    "enabled": True,
                    "windows": {"monthly": {"type": "monthly", "limit": 100}},
                    "models": {"mid": {"capabilities": ["coding"], "preference": 10}},
                },
            },
        }

    def tearDown(self):
        os.environ.pop("SUBR_HOME", None)

    def test_capability_preference_picks_best_match(self):
        r = router.route(self.cfg, task="prove this lemma and design the architecture", now=100000.0)
        self.assertEqual((r["sub"], r["model"]), ("alpha", "big"))
        self.assertEqual(r["source"], "subscription")

    def test_exhausted_window_skips_subscription(self):
        store.append_burn({"ts": 99999.0, "sub": "alpha", "model": "big", "tokens": 5000})
        r = router.route(self.cfg, task="write code", now=100000.0)
        # alpha exhausted -> beta (monthly, not exhausted) wins
        self.assertEqual(r["sub"], "beta")

    def test_all_exhausted_falls_back_local_or_none(self):
        # route() consumes the cfg it is given; set limits there (store overrides
        # only apply through store.load_config()).
        self.cfg["subscriptions"]["alpha"]["windows"]["h5"]["limit"] = 1
        self.cfg["subscriptions"]["beta"]["windows"]["monthly"]["limit"] = 1
        store.append_burn({"ts": 99999.0, "sub": "alpha", "model": "big", "tokens": 1})
        store.append_burn({"ts": 99999.0, "sub": "beta", "model": "mid", "tokens": 1})
        r = router.route(self.cfg, task="write code", now=100000.0)
        # local base_url is "" -> unreachable -> source none, never a paid API
        self.assertEqual(r["source"], "none")
        self.assertIsNone(r["model"])
        self.assertIn("nothing was spent", r["reason"].lower())

    def test_disabled_subscription_ignored(self):
        self.cfg["subscriptions"]["alpha"]["enabled"] = False
        r = router.route(self.cfg, task="write code", now=100000.0)
        self.assertEqual(r["sub"], "beta")

    def test_classify_task_defaults_to_coding(self):
        self.assertEqual(router.classify_task("do the thing"), ["coding"])
        self.assertIn("vision", router.classify_task("check this screenshot"))
        self.assertIn("long-context", router.classify_task("refactor the whole codebase"))


    def test_local_fallback_when_endpoint_reachable(self):
        self.cfg["subscriptions"]["alpha"]["windows"]["h5"]["limit"] = 1
        self.cfg["subscriptions"]["beta"]["windows"]["monthly"]["limit"] = 1
        store.append_burn({"ts": 99999.0, "sub": "alpha", "model": "big", "tokens": 1})
        store.append_burn({"ts": 99999.0, "sub": "beta", "model": "mid", "tokens": 1})
        orig = router.list_local_models
        router.list_local_models = lambda cfg, timeout=4: ["local-7b-it"]
        try:
            r = router.route(self.cfg, task="write code", now=100000.0)
        finally:
            router.list_local_models = orig
        self.assertEqual(r["source"], "local")
        self.assertEqual(r["model"], "local-7b-it")
        self.assertTrue(r["local_fallback"])

    def test_unknown_capability_rejected(self):
        r = router.route(self.cfg, capability="big", now=100000.0)
        self.assertIsNone(r["sub"])
        self.assertIn("unknown capability", r["reason"])
        self.assertIn("coding", r["reason"])

    def test_classify_whole_words_not_substrings(self):
        # 'quick' contains 'ui' but must not trigger vision
        self.assertNotIn("vision", router.classify_task("fix a quick typo"))
        # 'report' contains 'repo' but must not trigger long-context
        self.assertNotIn("long-context", router.classify_task("explain this report"))
        # whole words still match
        self.assertIn("fast", router.classify_task("fix a quick typo"))
        self.assertIn("vision", router.classify_task("check the ui alignment"))


class TestSync(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        os.environ["SUBR_HOME"] = self.tmp
        self.claude_home = tempfile.mkdtemp()
        self.codex_home = tempfile.mkdtemp()
        self.cfg = {"subscriptions": {"claude": {}, "codex": {}}}

    def tearDown(self):
        os.environ.pop("SUBR_HOME", None)

    def _write_claude_log(self, name="session1.jsonl"):
        proj = os.path.join(self.claude_home, "projects", "proj")
        os.makedirs(proj, exist_ok=True)
        line = json.dumps({
            "type": "assistant", "timestamp": "2026-12-19T10:00:00.000Z",
            "message": {"id": "msg_1", "model": "claude-opus-4-5",
                        "usage": {"input_tokens": 100, "output_tokens": 50,
                                  "cache_creation_input_tokens": 10,
                                  "cache_read_input_tokens": 40}}})
        with open(os.path.join(proj, name), "w") as f:
            f.write(line + "\n")

    def _write_codex_rollout(self, total=300, fname="rollout-2026-12-19T10-00-00-abc.jsonl"):
        d = os.path.join(self.codex_home, "sessions", "2026", "12", "19")
        os.makedirs(d, exist_ok=True)
        lines = [
            json.dumps({"type": "session_meta",
                        "payload": {"id": "abc", "originator": "codex_cli_rs"}}),
            json.dumps({"type": "turn_context", "payload": {"model": "gpt-5.5"}}),
            json.dumps({"timestamp": "2026-12-19T10:30:00.000Z", "type": "event_msg",
                        "payload": {"type": "token_count",
                                    "info": {"total_token_usage": {"total_tokens": total,
                                                                   "input_tokens": total - 30,
                                                                   "output_tokens": 30}}}}),
        ]
        with open(os.path.join(d, fname), "w") as f:
            f.write("\n".join(lines) + "\n")

    def test_sync_imports_claude_and_codex_without_double_counting(self):
        from subr import sync as syncmod
        self._write_claude_log()
        self._write_codex_rollout(total=300)
        r1 = syncmod.sync(self.cfg, claude_home=self.claude_home, codex_home=self.codex_home)
        self.assertEqual(r1["imported"], 2)
        self.assertEqual(r1["tokens"], 200 + 300)
        # second run imports nothing
        r2 = syncmod.sync(self.cfg, claude_home=self.claude_home, codex_home=self.codex_home)
        self.assertEqual(r2["imported"], 0)
        subs = {b["sub"]: b["tokens"] for b in store.load_burns()}
        self.assertEqual(subs.get("claude"), 200)
        self.assertEqual(subs.get("codex"), 300)

    def test_sync_codex_delta_on_growing_session(self):
        from subr import sync as syncmod
        self._write_codex_rollout(total=300)
        syncmod.sync(self.cfg, claude_home=self.claude_home, codex_home=self.codex_home)
        self._write_codex_rollout(total=500)  # session grew
        r = syncmod.sync(self.cfg, claude_home=self.claude_home, codex_home=self.codex_home)
        self.assertEqual(r["imported"], 1)
        self.assertEqual(r["tokens"], 200)  # only the delta
        total = sum(b["tokens"] for b in store.load_burns(sub="codex"))
        self.assertEqual(total, 500)

    def test_sync_skips_unknown_models(self):
        from subr import sync as syncmod
        proj = os.path.join(self.claude_home, "projects", "proj")
        os.makedirs(proj, exist_ok=True)
        line = json.dumps({
            "type": "assistant", "timestamp": "2026-12-19T10:00:00Z",
            "message": {"id": "msg_x", "model": "some-other-model",
                        "usage": {"input_tokens": 5, "output_tokens": 5}}})
        with open(os.path.join(proj, "s.jsonl"), "w") as f:
            f.write(line + "\n")
        r = syncmod.sync(self.cfg, claude_home=self.claude_home, codex_home=self.codex_home)
        self.assertEqual(r["imported"], 0)
        self.assertEqual(r["skipped_unknown_model"], 1)

    def test_sync_no_logs_is_noop(self):
        from subr import sync as syncmod
        empty = tempfile.mkdtemp()
        r = syncmod.sync(self.cfg, claude_home=empty, codex_home=empty)
        self.assertEqual(r["imported"], 0)
        self.assertEqual(store.load_burns(), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)