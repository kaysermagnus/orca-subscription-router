"""Launcher contract tests. All Orca calls are fake runners; no live workers."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from subr import integrations
from subr import launch as launchmod


def completed(payload, returncode=0):
    return SimpleNamespace(returncode=returncode,
                           stdout=json.dumps(payload), stderr="")


def catalog_ok(agent, model):
    return {"method": "fake-catalog", "agent": agent, "model": model}


def capabilities_ok():
    return None


class LaunchCase(unittest.TestCase):
    def setUp(self):
        self.checkout = tempfile.mkdtemp()
        self._old_db = os.environ.get("SUBR_DEVIN_DB")
        os.environ["SUBR_DEVIN_DB"] = os.path.join(self.checkout, "absent-devin.db")
        self.commands = []

    def tearDown(self):
        if self._old_db is None:
            os.environ.pop("SUBR_DEVIN_DB", None)
        else:
            os.environ["SUBR_DEVIN_DB"] = self._old_db

    def runner(self, payload, returncode=0):
        def fake(cmd, **kwargs):
            self.commands.append((list(cmd), kwargs))
            return completed(payload, returncode)
        return fake

    def agent_success(self, operation_id="op-1", prompt_outcome="handed-to-terminal"):
        return {"ok": True, "result": {
            "outcome": {"kind": "terminal", "handle": "agent-handle-1"},
            "operationId": operation_id,
            "worktreeId": "worktree-1",
            "receipt": {"detail": "launched in existing worktree"},
            "prompt": {"outcome": prompt_outcome},
        }}

    def terminal_success(self, title="subr-att-1"):
        return {"ok": True, "result": {"terminal": {
            "handle": "term-1", "title": title, "worktreePath": self.checkout,
        }}}


class TestEnforcementMatrix(unittest.TestCase):
    def test_matrix_is_fail_closed_and_artifact_compatible(self):
        for agent in ("devin", "antigravity"):
            self.assertTrue(integrations.launch_supported(agent))
            self.assertEqual(integrations.readonly_mode(agent), integrations.SUPERVISED)
            evidence = integrations.readonly_enforcement_evidence(agent)
            self.assertEqual(evidence["enforcement_flags"], [])
            self.assertEqual(evidence["fingerprint"], "required")
            self.assertTrue(evidence["supervised_flags"])
        for agent in ("claude", "codex", "copilot", "unknown"):
            self.assertFalse(integrations.launch_supported(agent))
            self.assertEqual(integrations.readonly_mode(agent), integrations.UNSUPPORTED)

    def test_matrix_documentation_names_receipt_recovery(self):
        text = integrations.matrix_markdown()
        self.assertIn("--retry-launch", text)
        self.assertIn("terminal title", text)
        self.assertIn("none verified; fingerprint mandatory", text)


class TestLauncherReceipts(LaunchCase):
    def test_devin_launch_pins_exact_cli_model_and_focuses_supervised_terminal(self):
        receipt = launchmod.orca_launcher(
            "devin", "swe-2-1-high", "inspect the diff", self.checkout,
            attempt_id="att-1", read_only=True, supervised=True,
            catalog_verifier=catalog_ok, runner=self.runner(self.terminal_success()))
        cmd, kwargs = self.commands[0]
        self.assertEqual(cmd[:3], ["orca", "terminal", "create"])
        self.assertIn("--json", cmd)
        self.assertIn("--keep-open", cmd)
        self.assertIn("--focus", cmd)
        self.assertIn("--title", cmd)
        self.assertEqual(kwargs.get("cwd"), self.checkout)
        shell_command = cmd[cmd.index("--command") + 1]
        self.assertIn("devin --model swe-2-1-high", shell_command)
        self.assertIn("--permission-mode normal", shell_command)
        self.assertEqual(receipt["handle"], "term-1")
        self.assertEqual(receipt["model_verification"]["model"], "swe-2-1-high")
        self.assertEqual(receipt["recovery"]["kind"], "terminal-title")

    def test_antigravity_launch_records_handle_operation_and_prompt_delivery(self):
        receipt = launchmod.orca_launcher(
            "antigravity", "gemini-4-neon", "review this", self.checkout,
            attempt_id="att-2", catalog_verifier=catalog_ok,
            capability_verifier=capabilities_ok,
            runner=self.runner(self.agent_success(operation_id="op-42")))
        cmd, _ = self.commands[0]
        self.assertEqual(cmd[:4], ["orca", "agent", "launch", "--agent"])
        self.assertEqual(cmd[cmd.index("--model") + 1], "gemini-4-neon")
        self.assertIn("--json", cmd)
        self.assertEqual(receipt["handle"], "agent-handle-1")
        self.assertEqual(receipt["operationId"], "op-42")
        self.assertEqual(receipt["prompt"]["outcome"], "handed-to-terminal")
        self.assertEqual(receipt["recovery"]["operationId"], "op-42")

    def test_unknown_agent_launch_error_preserves_operation_id_for_replay(self):
        payload = {"ok": False, "error": {
            "code": "agent_session_operation_unknown",
            "message": "the launch outcome was lost",
            "data": {"launchOutcome": "unknown", "retrySafe": True,
                     "operationId": "op-lost"},
        }}
        with self.assertRaises(launchmod.AmbiguousLaunch) as cm:
            launchmod.orca_launcher(
                "antigravity", "gemini-4-neon", "do work", self.checkout,
                catalog_verifier=catalog_ok, capability_verifier=capabilities_ok,
                runner=self.runner(payload, returncode=1))
        self.assertEqual(cm.exception.recovery["operationId"], "op-lost")
        self.assertEqual(cm.exception.recovery["kind"], "orca-agent-retry")

    def test_pre_effect_error_is_definite_not_ambiguous(self):
        payload = {"ok": False, "error": {
            "code": "invalid_argument", "message": "bad model",
            "data": {"effectsApplied": False},
        }}
        with self.assertRaises(launchmod.LaunchError):
            launchmod.orca_launcher(
                "antigravity", "bad-model", "do work", self.checkout,
                catalog_verifier=catalog_ok, capability_verifier=capabilities_ok,
                runner=self.runner(payload, returncode=1))

    def test_unconfirmed_prompt_delivery_is_ambiguous(self):
        payload = self.agent_success(operation_id="op-unconfirmed", prompt_outcome="unconfirmed")
        with self.assertRaises(launchmod.AmbiguousLaunch) as cm:
            launchmod.orca_launcher(
                "antigravity", "gemini-4-neon", "do work", self.checkout,
                catalog_verifier=catalog_ok, capability_verifier=capabilities_ok,
                runner=self.runner(payload))
        self.assertEqual(cm.exception.recovery["operationId"], "op-unconfirmed")

    def test_receipt_model_echo_mismatch_is_hard_failure(self):
        payload = self.agent_success()
        payload["result"]["model"] = "wrong-model"
        with self.assertRaises(launchmod.PinMismatchError):
            launchmod.orca_launcher(
                "antigravity", "gemini-4-neon", "do work", self.checkout,
                catalog_verifier=catalog_ok, capability_verifier=capabilities_ok,
                runner=self.runner(payload))

    def test_timeout_is_ambiguous_and_does_not_retry_inside_launcher(self):
        def timeout_runner(cmd, **kwargs):
            self.commands.append((list(cmd), kwargs))
            raise subprocess.TimeoutExpired(cmd, 60)
        with self.assertRaises(launchmod.AmbiguousLaunch):
            launchmod.orca_launcher(
                "antigravity", "gemini-4-neon", "do work", self.checkout,
                catalog_verifier=catalog_ok, capability_verifier=capabilities_ok,
                runner=timeout_runner)
        self.assertEqual(len(self.commands), 1)


class TestRecovery(LaunchCase):
    def test_agent_replay_reissues_exact_command_with_operation_id(self):
        base = ["orca", "agent", "launch", "--agent", "antigravity", "--model", "gemini-4-neon",
                "--prompt", "do work", "--json"]
        recovery = {"kind": "orca-agent-retry", "command": base, "operationId": "op-42"}
        receipt = launchmod.orca_recovery(recovery, self.checkout,
                                          runner=self.runner(self.agent_success("op-42")))
        cmd, kwargs = self.commands[0]
        self.assertEqual(cmd[:-2], base)
        self.assertEqual(cmd[-2:], ["--retry-launch", "op-42"])
        self.assertEqual(kwargs.get("cwd"), self.checkout)
        self.assertEqual(receipt["operationId"], "op-42")

    def test_agent_replay_without_operation_id_refuses_duplicate_launch(self):
        recovery = {"kind": "orca-agent-retry",
                    "command": ["orca", "agent", "launch", "--prompt", "x"]}
        with self.assertRaises(launchmod.AmbiguousLaunch):
            launchmod.orca_recovery(recovery, self.checkout, runner=self.runner({}))
        self.assertEqual(self.commands, [])

    def test_terminal_title_reconciliation_recovers_unique_handle(self):
        payload = {"ok": True, "result": {"terminals": [
            {"handle": "wrong-checkout", "title": "subr-att-9", "worktreePath": "/elsewhere"},
            {"handle": "term-9", "title": "subr-att-9", "worktreePath": self.checkout},
        ]}}
        receipt = launchmod.orca_recovery({"kind": "terminal-title", "title": "subr-att-9"},
                                          self.checkout, runner=self.runner(payload))
        cmd, _ = self.commands[0]
        self.assertEqual(cmd[:3], ["orca", "terminal", "list"])
        self.assertEqual(receipt["handle"], "term-9")
        self.assertTrue(receipt["recovered"])

    def test_terminal_title_conflict_or_absence_remains_ambiguous(self):
        for terminals in ([], [
                {"handle": "a", "title": "subr-att-9", "worktreePath": self.checkout},
                {"handle": "b", "title": "subr-att-9", "worktreePath": self.checkout}]):
            self.commands.clear()
            payload = {"ok": True, "result": {"terminals": terminals}}
            with self.assertRaises(launchmod.AmbiguousLaunch):
                launchmod.orca_recovery({"kind": "terminal-title", "title": "subr-att-9"},
                                        self.checkout, runner=self.runner(payload))
            self.assertEqual(len(self.commands), 1)  # inventory only; no fresh create


if __name__ == "__main__":
    unittest.main()
