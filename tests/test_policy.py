"""Policy-shape regression tests."""
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from subr import policy as P
from subr import store


class ValidationCommandPolicyTests(unittest.TestCase):
    def load(self, raw):
        return P.load_policy({"orchestration": {"validation_commands": raw}})

    def test_commands_load_as_strings(self):
        pol = self.load(["pnpm build", "pnpm test"])
        self.assertEqual(pol["validation_commands"], ["pnpm build", "pnpm test"])
        self.assertEqual(P.validate_policy(pol), [])

    def test_machine_overlay_replaces_validation_commands(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = os.path.join(tmp, "base.json")
            with open(base, "w") as f:
                json.dump({"subscriptions": {},
                           "orchestration": {"validation_commands": []}}, f)
            state = os.path.join(tmp, "state")
            os.makedirs(state)
            with open(os.path.join(state, "limits.json"), "w") as f:
                json.dump({"config_overlay": {"orchestration": {
                    "validation_commands": ["pnpm build", "pnpm lint", "pnpm test"]}}}, f)
            with patch.dict(os.environ, SUBR_CONFIG_PATH=base, SUBR_HOME=state):
                cfg = store.load_config()
        self.assertEqual(cfg["orchestration"]["validation_commands"],
                         ["pnpm build", "pnpm lint", "pnpm test"])
        pol = P.load_policy(cfg)
        self.assertEqual(pol["validation_commands"],
                         ["pnpm build", "pnpm lint", "pnpm test"])
        self.assertEqual(P.validate_policy(pol), [])

    def test_absent_commands_default_to_empty_list(self):
        pol = P.load_policy({"orchestration": {}})
        self.assertEqual(pol["validation_commands"], [])
        self.assertEqual(P.validate_policy(pol), [])

    def test_string_is_malformed_not_coerced_to_characters(self):
        pol = self.load("pnpm test")
        problems = P.validate_policy(pol)
        self.assertTrue(any("validation_commands" in problem for problem in problems), problems)

    def test_empty_and_non_string_entries_are_malformed(self):
        for raw in ([""], ["  "], [None], [42], "pnpm test", None):
            with self.subTest(raw=raw):
                pol = self.load(raw)
                problems = P.validate_policy(pol)
                self.assertTrue(any("validation_commands" in problem for problem in problems),
                                (raw, problems))


if __name__ == "__main__":
    unittest.main()
