"""Launcher contract tests. All Orca calls are fake runners; no live workers."""
import hashlib
import json
import os
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from subr import integrations
from subr import launch as launchmod


def completed(payload, returncode=0):
    return SimpleNamespace(returncode=returncode,
                           stdout=json.dumps(payload), stderr="")


def catalog_ok(agent, model):
    verification = {"method": "fake-catalog", "agent": agent, "model": model}
    if agent == "devin":
        verification["devin_path"] = "/test/bin/devin"
    if agent == "antigravity":
        verification.update(cli_model=model + "-high", cli_label="Fake Model (High)",
                            effort="high", resolution="test-default-effort",
                            agy_path="/test/bin/agy")
    return verification


TERMINAL_EXIT_SUFFIX = "; subr_status=$?; exit $subr_status; }"


def unwrap_terminal_command(command):
    if not command.startswith("{ ") or not command.endswith(TERMINAL_EXIT_SUFFIX):
        raise AssertionError("worker command is not wrapped for terminal exit liveness: " + command)
    return command[len("{ "):-len(TERMINAL_EXIT_SUFFIX)]


class LaunchCase(unittest.TestCase):
    def setUp(self):
        self.checkout = tempfile.mkdtemp()
        subprocess.run(["git", "init", "-q", self.checkout], check=True)
        self.evidence = tempfile.mkdtemp()
        self.artifact = os.path.join(self.evidence, "att-1.result.json")
        self.instructions = os.path.join(self.evidence, "att-1.instructions.md")
        self.pin_evidence = os.path.join(self.evidence, "att-1.pin.json")
        self._old_db = os.environ.get("SUBR_DEVIN_DB")
        os.environ["SUBR_DEVIN_DB"] = os.path.join(self.checkout, "absent-devin.db")
        self.commands = []
        self._sandbox_patch = patch(
            "subr.integrations.write_sandbox_available", return_value=True)
        self._sandbox_patch.start()
        self._orca_patch = patch("subr.launch.providers.orca", return_value="orca")
        self._orca_patch.start()

    def tearDown(self):
        self._orca_patch.stop()
        self._sandbox_patch.stop()
        if self._old_db is None:
            os.environ.pop("SUBR_DEVIN_DB", None)
        else:
            os.environ["SUBR_DEVIN_DB"] = self._old_db

    def metadata(self, attempt="att-1"):
        return {"attempt_id": attempt,
                "artifact_path": self.artifact.replace("att-1", attempt),
                "evidence_dir": self.evidence,
                "instructions_path": self.instructions.replace("att-1", attempt),
                "pin_evidence_path": self.pin_evidence.replace("att-1", attempt)}

    def runner(self, payload, returncode=0):
        def fake(cmd, **kwargs):
            self.commands.append((list(cmd), kwargs))
            return completed(payload, returncode)
        return fake

    def terminal_success(self, title="subr-att-1"):
        # Orca 1.x terminal-create receipts carry the canonical worktreeId but
        # omit the denormalized worktreePath present in terminal show/list.
        return {"ok": True, "result": {"terminal": {
            "handle": "term-1", "title": title,
            "worktreeId": "repo-test::" + self.checkout,
        }}}

    def capacity_admission(self, model, prompt, attempt="att-1", version=2):
        fingerprint = hashlib.sha256(prompt.encode()).hexdigest()
        return {
            "id": "adm-launch-test", "lineage_id": "adl-launch-test", "version": version,
            "task_id": "task-launch-test", "attempt_id": attempt, "role": "review",
            "agent": "antigravity", "model": model, "family": "google",
            "integration": "antigravity", "quota_group": "Gemini Models",
            "windows": {
                "5h": {"remaining_fraction": 0.8, "reset_ts": None},
                "weekly": {"remaining_fraction": 0.9, "reset_ts": None},
            },
            "probe_ts": 100.0,
            "cost_estimate": {
                "instruction_tokens": 100, "context_tokens": 0, "diff_tokens": 0,
                "output_reserve_tokens": 4096, "cost_class": "small",
                "quota_conversion": "unknown",
                "estimated_quota_fractions": {"5h": 0.1, "weekly": 0.02},
                "weights": {"input_token": 1.0},
            },
            "alternatives": [], "blockers": [],
            "instruction_fingerprint": fingerprint, "status": "final",
        }

    def antigravity_metadata(self, model, prompt, attempt="att-1"):
        metadata = self.metadata(attempt)
        metadata["capacity_admission"] = self.capacity_admission(model, prompt, attempt)
        return metadata


class TestEnforcementMatrix(unittest.TestCase):
    def test_matrix_is_fail_closed_and_artifact_compatible(self):
        with patch("subr.integrations.write_sandbox_available", return_value=True):
            self.assertEqual(integrations.readonly_mode("devin"), integrations.ENFORCED)
            self.assertEqual(integrations.readonly_mode("antigravity"), integrations.ENFORCED)
            agy = integrations.readonly_enforcement_evidence("antigravity")
            devin = integrations.readonly_enforcement_evidence("devin")
        flags = "\n".join(agy["enforcement_flags"])
        self.assertIn("write_file(<checkout>)", flags)
        self.assertIn("command(*)", flags)
        self.assertIn("mcp(*)", flags)
        self.assertIn("write_file/read_file(<result-artifact>)", "\n".join(agy["enforcement_flags"]))
        self.assertIn("read_file(<coordinator-input-references>)", "\n".join(agy["enforcement_flags"]))
        self.assertIn("agy --no-server --settings", flags)
        self.assertIn("agentMode default", flags)
        self.assertIn("sandbox-exec", flags)
        self.assertEqual(agy["fingerprint"], "required")
        self.assertIn("sandbox-exec", "\n".join(devin["enforcement_flags"]))
        self.assertEqual(devin["supervised_flags"], [])
        for agent in ("claude", "codex", "copilot", "unknown"):
            self.assertFalse(integrations.launch_supported(agent))
            self.assertEqual(integrations.readonly_mode(agent), integrations.UNSUPPORTED)

    def test_cli_enforcement_requires_a_verified_os_write_sandbox(self):
        with patch("subr.integrations.write_sandbox_available", return_value=False):
            self.assertEqual(integrations.readonly_mode("antigravity"), integrations.SUPERVISED)
            self.assertEqual(integrations.readonly_mode("devin"), integrations.SUPERVISED)
            evidence = integrations.readonly_enforcement_evidence("antigravity")
        self.assertEqual(evidence["mode"], integrations.SUPERVISED)
        self.assertTrue(evidence["supervised_flags"])

    def test_matrix_documentation_names_receipt_recovery(self):
        with patch("subr.integrations.write_sandbox_available", return_value=True):
            text = integrations.matrix_markdown()
        self.assertIn("terminal title", text)
        self.assertIn("write_file(<checkout>)", text)
        self.assertIn("stream-json init", text)
        self.assertIn("devin --process-model in-process", text)
        with patch("subr.integrations.write_sandbox_available", return_value=False):
            fallback_text = integrations.matrix_markdown()
        self.assertIn("unavailable on this host; fingerprint mandatory", fallback_text)


class TestModelPinResolution(unittest.TestCase):
    def setUp(self):
        self._devin_patch = patch("subr.launch.devin_executable", return_value="/test/bin/devin")
        self._agy_patch = patch("subr.launch.antigravity_executable", return_value="/test/bin/agy")
        self._devin_patch.start()
        self._agy_patch.start()

    def tearDown(self):
        self._agy_patch.stop()
        self._devin_patch.stop()

    def test_devin_capability_probe_requires_in_process_headless_flags(self):
        help_text = "--permission-mode --model --print --respect-workspace-trust"
        with patch("subr.launch.subprocess.run",
                   return_value=SimpleNamespace(returncode=0, stdout=help_text, stderr="")):
            with self.assertRaises(launchmod.PinVerificationError) as cm:
                launchmod._require_devin_launch_capabilities()
        self.assertIn("--process-model", str(cm.exception))

    def orca_catalog(self, models):
        return {"result": {"origin": "test", "fetchedAt": "now", "models": models}}

    def agy_models(self):
        return {
            "gemini-4-neon-high": "Gemini Neon (High)",
            "gemini-4-neon-medium": "Gemini Neon (Medium)",
            "gemini-4-neon-low": "Gemini Neon (Low)",
            "claude-opus-5-5-high": "Claude Opus 5.5 (High)",
            "gemini-pro-orchestrator": "Orchestrator (Carbon)",
        }

    def test_base_orca_model_resolves_to_exact_declared_agy_slug(self):
        entry = {"id": "gemini-4-neon", "label": "Gemini Neon", "defaultEffort": "high",
                 "efforts": [{"value": "low"}, {"value": "medium"}, {"value": "high"}]}
        with patch("subr.launch.providers.probe", return_value=self.orca_catalog([entry])), \
             patch("subr.launch.antigravity_cli_models", return_value=self.agy_models()):
            verification = launchmod.verify_model_pin("antigravity", "gemini-4-neon")
        self.assertEqual(verification["model"], "gemini-4-neon")
        self.assertEqual(verification["cli_model"], "gemini-4-neon-high")
        self.assertEqual(verification["effort"], "high")
        self.assertEqual(verification["resolution"], "provider-default-effort")

    def test_provider_declared_effort_wins_over_contextual_default(self):
        entry = {"id": "gemini-4-neon", "label": "Gemini Neon",
                 "defaultEffort": "low", "declaredDefaultEffort": "medium",
                 "efforts": [{"value": "low"}, {"value": "medium"}, {"value": "high"}]}
        with patch("subr.launch.providers.probe", return_value=self.orca_catalog([entry])), \
             patch("subr.launch.antigravity_cli_models", return_value=self.agy_models()):
            verification = launchmod.verify_model_pin("antigravity", "gemini-4-neon")
        self.assertEqual(verification["cli_model"], "gemini-4-neon-medium")
        self.assertEqual(verification["resolution"], "provider-default-effort")

    def test_missing_declared_default_uses_deterministic_high_effort(self):
        entry = {"id": "claude-opus-5-5", "label": "Claude Opus 5.5", "defaultEffort": None,
                 "efforts": [{"value": "low"}, {"value": "medium"}, {"value": "high"}]}
        with patch("subr.launch.providers.probe", return_value=self.orca_catalog([entry])), \
             patch("subr.launch.antigravity_cli_models", return_value=self.agy_models()):
            verification = launchmod.verify_model_pin("antigravity", "claude-opus-5-5")
        self.assertEqual(verification["cli_model"], "claude-opus-5-5-high")
        self.assertEqual(verification["resolution"], "subr-default-high-effort")

    def test_exact_orchestrator_slug_is_used_without_inventing_an_effort(self):
        entry = {"id": "gemini-pro-orchestrator", "label": "Orchestrator (Carbon)", "efforts": []}
        with patch("subr.launch.providers.probe", return_value=self.orca_catalog([entry])), \
             patch("subr.launch.antigravity_cli_models", return_value=self.agy_models()):
            verification = launchmod.verify_model_pin("antigravity", "gemini-pro-orchestrator")
        self.assertEqual(verification["cli_model"], "gemini-pro-orchestrator")
        self.assertEqual(verification["resolution"], "exact-cli-slug")

    def test_no_exact_agy_slug_fails_closed(self):
        entry = {"id": "gemini-4-neon", "label": "Gemini Neon", "defaultEffort": "xhigh",
                 "efforts": [{"value": "xhigh"}]}
        with patch("subr.launch.providers.probe", return_value=self.orca_catalog([entry])), \
             patch("subr.launch.antigravity_cli_models", return_value=self.agy_models()):
            with self.assertRaises(launchmod.PinVerificationError):
                launchmod.verify_model_pin("antigravity", "gemini-4-neon")

    def test_agy_catalog_requires_the_enforced_launch_capability_flags(self):
        def fake_run(cmd, **kwargs):
            if cmd[:2] == ["/test/bin/agy", "--help"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="--settings\n--print\nstream-json\n", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="slug\tLabel\n", stderr="")
        with patch("subr.launch.antigravity_executable", return_value="/test/bin/agy"), \
             patch("subr.launch.subprocess.run", side_effect=fake_run):
            with self.assertRaises(launchmod.PinVerificationError) as cm:
                launchmod.antigravity_cli_models()
        self.assertIn("--no-server", str(cm.exception))


class TestDevinRuntimePreflight(unittest.TestCase):
    def fake_completed(self, stdout, returncode=0, stderr=""):
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)

    def test_matching_daemon_and_cli_versions_pass_with_evidence(self):
        def fake_run(cmd, **kwargs):
            if cmd[1] == "--version":
                return self.fake_completed("devin 3000.18.13 (ff4183aacc5a)\n")
            return self.fake_completed(
                "devin daemon 3000.18.13+ff4183aacc5a running (pid 1), 2 sessions loaded\n")

        evidence = launchmod.devin_runtime_preflight(
            devin_path="/test/bin/devin", runner=fake_run)
        self.assertTrue(evidence["compatible"])
        self.assertTrue(evidence["daemon_running"])
        self.assertEqual(evidence["cli_version"], "3000.18.13")
        self.assertEqual(evidence["daemon_version"], "3000.18.13+ff4183aacc5a")
        self.assertEqual(evidence["method"], "devin-cli-daemon-version-preflight")

    def test_version_mismatch_fails_closed_before_any_launch_with_operator_action(self):
        def fake_run(cmd, **kwargs):
            if cmd[1] == "--version":
                return self.fake_completed("devin 3000.18.13 (ff4183aacc5a)\n")
            return self.fake_completed("devin daemon 3000.18.2+older running (pid 1)\n")

        with self.assertRaises(launchmod.RuntimePreflightError) as cm:
            launchmod.devin_runtime_preflight(devin_path="/test/bin/devin", runner=fake_run)
        self.assertIn("daemon 3000.18.2+older", str(cm.exception))
        self.assertIn("CLI 3000.18.13", str(cm.exception))
        self.assertIn("devin daemon stop", str(cm.exception))
        self.assertFalse(cm.exception.evidence["compatible"])
        self.assertEqual(cm.exception.evidence["daemon_version"], "3000.18.2+older")

    def test_stopped_daemon_is_not_a_mismatch(self):
        def fake_run(cmd, **kwargs):
            if cmd[1] == "--version":
                return self.fake_completed("devin 3000.18.13\n")
            return self.fake_completed("devin daemon is not running\n")

        evidence = launchmod.devin_runtime_preflight(
            devin_path="/test/bin/devin", runner=fake_run)
        self.assertTrue(evidence["compatible"])
        self.assertFalse(evidence["daemon_running"])

    def test_version_beyond_excerpt_length_still_parses(self):
        padding = "x" * 400
        def fake_run(cmd, **kwargs):
            if cmd[1] == "--version":
                return self.fake_completed("devin 3000.18.13\n")
            return self.fake_completed(
                padding + "\ndevin daemon 3000.18.2+older running (pid 1)\n")
        with self.assertRaises(launchmod.RuntimePreflightError) as cm:
            launchmod.devin_runtime_preflight(devin_path="/test/bin/devin", runner=fake_run)
        self.assertIn("3000.18.2+older", str(cm.exception))

    def test_stopped_noise_word_never_bypasses_running_daemon_version_check(self):
        def fake_run(cmd, **kwargs):
            if cmd[1] == "--version":
                return self.fake_completed("devin 3000.18.13\n")
            return self.fake_completed(
                "devin daemon 3000.18.2+older running (pid 1), 3 sessions loaded, 1 stopped\n")
        with self.assertRaises(launchmod.RuntimePreflightError) as cm:
            launchmod.devin_runtime_preflight(devin_path="/test/bin/devin", runner=fake_run)
        self.assertIn("version mismatch", str(cm.exception))

    def test_positive_running_indicator_dominates_stopped_noise_when_version_unparseable(self):
        def fake_run(cmd, **kwargs):
            if cmd[1] == "--version":
                return self.fake_completed("devin 3000.18.13\n")
            # no parseable daemon version, noise negation word, but positive
            # running evidence: fail closed rather than bypassing the check
            return self.fake_completed(
                "daemon status: running (pid 42), 3 sessions loaded, 1 stopped\n")
        with self.assertRaises(launchmod.RuntimePreflightError) as cm:
            launchmod.devin_runtime_preflight(devin_path="/test/bin/devin", runner=fake_run)
        self.assertIn("cannot parse the running Devin daemon version", str(cm.exception))

    def test_semver_noise_elsewhere_never_satisfies_or_contradicts_comparison(self):
        def fake_run(cmd, **kwargs):
            if cmd[1] == "--version":
                return self.fake_completed("devin 3000.18.13 (ff4183aacc5a)\n")
            # a session runtime version appears BEFORE the daemon product line;
            # the anchored parse must still bind the daemon's own version
            return self.fake_completed(
                "session runtime 999.0.1 detailed diagnostics\n"
                "devin daemon 3000.18.2+older running (pid 1), 2 sessions loaded\n")
        with self.assertRaises(launchmod.RuntimePreflightError) as cm:
            launchmod.devin_runtime_preflight(devin_path="/test/bin/devin", runner=fake_run)
        self.assertIn("3000.18.2+older", str(cm.exception))

    def test_unanchored_stopped_noise_without_liveness_fails_closed(self):
        def fake_run(cmd, **kwargs):
            if cmd[1] == "--version":
                return self.fake_completed("devin 3000.18.13\n")
            return self.fake_completed("worker session cleanup: 2 workers stopped\n")
        with self.assertRaises(launchmod.RuntimePreflightError) as cm:
            launchmod.devin_runtime_preflight(devin_path="/test/bin/devin", runner=fake_run)
        self.assertIn("cannot parse the running Devin daemon version", str(cm.exception))

    def test_uninspectable_daemon_fails_closed(self):
        def fake_run(cmd, **kwargs):
            if cmd[1] == "--version":
                return self.fake_completed("devin 3000.18.13\n")
            return self.fake_completed("permission denied\n", returncode=1)

        with self.assertRaises(launchmod.RuntimePreflightError) as cm:
            launchmod.devin_runtime_preflight(devin_path="/test/bin/devin", runner=fake_run)
        self.assertIn("cannot inspect Devin daemon runtime version", str(cm.exception))



class TestCapacityAdmissionLauncherGate(LaunchCase):
    def test_antigravity_refuses_missing_admission_before_catalog_or_launch(self):
        def forbidden_catalog(agent, model):
            raise AssertionError("catalog verification must not run without admission")

        with self.assertRaises(launchmod.CapacityAdmissionError):
            launchmod.orca_launcher(
                "antigravity", "gemini-4-neon", "inspect the diff", self.checkout,
                read_only=True, catalog_verifier=forbidden_catalog,
                runner=self.runner(self.terminal_success()), **self.metadata())
        self.assertEqual(self.commands, [])
        self.assertFalse(os.path.exists(self.pin_evidence))

    def test_antigravity_rejects_admission_bound_to_other_prompt_or_attempt(self):
        admission = self.capacity_admission("gemini-4-neon", "different prompt", "att-1")
        metadata = dict(self.metadata(), capacity_admission=admission)
        with self.assertRaises(launchmod.CapacityAdmissionError):
            launchmod.orca_launcher(
                "antigravity", "gemini-4-neon", "inspect the diff", self.checkout,
                read_only=True, catalog_verifier=catalog_ok,
                runner=self.runner(self.terminal_success()), **metadata)
        admission = self.capacity_admission("gemini-4-neon", "inspect the diff", "att-other")
        metadata = dict(self.metadata(), capacity_admission=admission)
        with self.assertRaises(launchmod.CapacityAdmissionError):
            launchmod.orca_launcher(
                "antigravity", "gemini-4-neon", "inspect the diff", self.checkout,
                read_only=True, catalog_verifier=catalog_ok,
                runner=self.runner(self.terminal_success()), **metadata)
        self.assertEqual(self.commands, [])

    def test_antigravity_receipt_binds_the_final_admission_version(self):
        prompt = "inspect the diff"
        metadata = self.antigravity_metadata("gemini-4-neon", prompt)
        metadata["capacity_admission"]["id"] = "adm-final-3"
        metadata["capacity_admission"]["version"] = 3
        receipt = launchmod.orca_launcher(
            "antigravity", "gemini-4-neon", prompt, self.checkout,
            read_only=True, catalog_verifier=catalog_ok,
            runner=self.runner(self.terminal_success()), **metadata)
        bound = receipt["capacity_admission"]
        self.assertEqual(bound["id"], "adm-final-3")
        self.assertEqual(bound["version"], 3)
        self.assertEqual(bound["quota_group"], "Gemini Models")
        self.assertEqual(bound["instruction_fingerprint"],
                         hashlib.sha256(prompt.encode()).hexdigest())


class TestLauncherReceipts(LaunchCase):
    def test_devin_launch_pins_exact_cli_model_and_focuses_supervised_terminal(self):
        receipt = launchmod.orca_launcher(
            "devin", "swe-2-1-high", "inspect the diff", self.checkout,
            read_only=True, supervised=True,
            catalog_verifier=catalog_ok, runner=self.runner(self.terminal_success()),
            **self.metadata())
        cmd, kwargs = self.commands[0]
        self.assertEqual(cmd[:3], ["orca", "terminal", "create"])
        self.assertEqual(cmd[cmd.index("--worktree") + 1], "path:" + os.path.abspath(self.checkout))
        self.assertIn("--json", cmd)
        self.assertIn("--keep-open", cmd)
        self.assertIn("--focus", cmd)
        self.assertIn("--title", cmd)
        self.assertEqual(kwargs.get("cwd"), self.checkout)
        shell_command = cmd[cmd.index("--command") + 1]
        self.assertTrue(shell_command.startswith("{ "), shell_command)
        self.assertIn("; subr_status=$?; exit $subr_status; }", shell_command)
        self.assertIn("/test/bin/devin --model swe-2-1-high", shell_command)
        self.assertIn("--permission-mode normal", shell_command)
        self.assertEqual(receipt["handle"], "term-1")
        self.assertEqual(receipt["model_verification"]["model"], "swe-2-1-high")
        self.assertEqual(receipt["runtime_pin"]["method"], "devin-session-db")
        self.assertEqual(receipt["runtime_pin"]["pin"], "swe-2-1-high")
        self.assertEqual(receipt["recovery"]["kind"], "terminal-title")
        with open(self.pin_evidence) as f:
            pin = json.load(f)
        self.assertEqual(pin["verification"]["model"], "swe-2-1-high")
        self.assertEqual(pin["attempt_id"], "att-1")
        self.assertEqual(pin["checkout"], os.path.realpath(self.checkout))

    def test_mutable_devin_launch_pins_dangerous_permission_mode(self):
        launchmod.orca_launcher(
            "devin", "swe-2-1-high", "implement the change", self.checkout,
            catalog_verifier=catalog_ok, runner=self.runner(self.terminal_success()),
            **self.metadata())
        cmd, _ = self.commands[0]
        shell_command = cmd[cmd.index("--command") + 1]
        self.assertIn("--permission-mode dangerous", shell_command)
        self.assertIn(" -p -- ", shell_command)
        self.assertNotIn("--focus", cmd)

    def test_terminal_receipt_uses_canonical_worktree_id_when_path_is_denormalized(self):
        receipt = launchmod.orca_launcher(
            "devin", "swe-2-1-high", "inspect the diff", self.checkout,
            catalog_verifier=catalog_ok, runner=self.runner(self.terminal_success()),
            **self.metadata())
        self.assertEqual(receipt["handle"], "term-1")

    def test_terminal_receipt_without_checkout_binding_is_ambiguous(self):
        payload = {"ok": True, "result": {"terminal": {
            "handle": "term-unbound", "title": "subr-att-1", "worktreePath": "",
        }}}
        with self.assertRaises(launchmod.AmbiguousLaunch):
            launchmod.orca_launcher(
                "devin", "swe-2-1-high", "inspect the diff", self.checkout,
                catalog_verifier=catalog_ok, runner=self.runner(payload), **self.metadata())

    def test_unknown_worktree_selector_is_a_pre_effect_launch_error(self):
        payload = {"ok": False, "error": {"code": "selector_not_found",
                   "message": "selector_not_found", "data": {"selector": "path:/missing"}}}
        with self.assertRaises(launchmod.LaunchError) as cm:
            launchmod.orca_launcher(
                "devin", "swe-2-1-high", "inspect the diff", self.checkout,
                catalog_verifier=catalog_ok, runner=self.runner(payload, returncode=1),
                **self.metadata())
        self.assertNotIsInstance(cm.exception, launchmod.AmbiguousLaunch)

    def test_enforced_devin_readonly_uses_in_process_headless_cli_and_write_boundary(self):
        receipt = launchmod.orca_launcher(
            "devin", "swe-2-1-high", "inspect the diff", self.checkout,
            read_only=True, supervised=False,
            catalog_verifier=catalog_ok, runner=self.runner(self.terminal_success("subr-att-2")),
            **self.metadata("att-2"))
        cmd, kwargs = self.commands[0]
        self.assertNotIn("--focus", cmd)
        self.assertEqual(kwargs.get("cwd"), self.checkout)
        parts = shlex.split(unwrap_terminal_command(cmd[cmd.index("--command") + 1]))
        self.assertEqual(parts[:2], ["/usr/bin/sandbox-exec", "-f"])
        profile_path = parts[2]
        self.assertEqual(parts[3], "/test/bin/devin")
        self.assertEqual(parts[parts.index("--process-model") + 1], "in-process")
        self.assertEqual(parts[parts.index("--permission-mode") + 1], "dangerous")
        self.assertEqual(parts[parts.index("--respect-workspace-trust") + 1], "false")
        self.assertEqual(parts[parts.index("--model") + 1], "swe-2-1-high")
        self.assertIn("-p", parts)
        self.assertEqual(parts[parts.index("--") + 1], "inspect the diff")
        stdout_path = receipt["runtime_pin"]["stdout_log"]
        stderr_path = receipt["runtime_pin"]["stderr_log"]
        self.assertEqual(parts[parts.index(">") + 1], stdout_path)
        self.assertEqual(parts[-1], stderr_path)
        with open(profile_path) as f:
            profile = f.read()
        self.assertIn(f'(subpath "{os.path.realpath(self.checkout)}")', profile)
        for protected in (stdout_path, stderr_path,
                          self.instructions.replace("att-1", "att-2"),
                          self.pin_evidence.replace("att-1", "att-2"), profile_path):
            self.assertIn(f'(literal "{os.path.realpath(protected)}")', profile)
        artifact = self.artifact.replace("att-1", "att-2")
        self.assertNotIn(f'(literal "{os.path.realpath(artifact)}")', profile)
        self.assertEqual(receipt["runtime_pin"]["method"], "devin-session-db")
        self.assertEqual(receipt["runtime_pin"]["pin"], "swe-2-1-high")

    def test_devin_linked_worktree_git_metadata_is_inside_readonly_write_boundary(self):
        main = tempfile.mkdtemp()
        subprocess.run(["git", "init", "-q", main], check=True)
        subprocess.run(["git", "-C", main, "config", "user.email", "t@t"], check=True)
        subprocess.run(["git", "-C", main, "config", "user.name", "t"], check=True)
        with open(os.path.join(main, "a.py"), "w") as f:
            f.write("x = 1\n")
        subprocess.run(["git", "-C", main, "add", "."], check=True)
        subprocess.run(["git", "-C", main, "commit", "-qm", "init"], check=True)
        linked = os.path.join(tempfile.mkdtemp(), "linked")
        subprocess.run(["git", "-C", main, "worktree", "add", "-q", linked], check=True)

        launchmod.orca_launcher(
            "devin", "swe-2-1-high", "inspect the diff", linked,
            read_only=True, catalog_verifier=catalog_ok,
            runner=self.runner({"ok": True, "result": {"terminal": {
                "handle": "term-1", "title": "subr-att-1",
                "worktreeId": "repo-test::" + linked,
            }}}), **self.antigravity_metadata("gemini-4-neon", "review this"))
        cmd, _ = self.commands[0]
        parts = shlex.split(unwrap_terminal_command(cmd[cmd.index("--command") + 1]))
        with open(parts[2]) as f:
            profile = f.read()
        gitdir = os.path.realpath(subprocess.check_output(
            ["git", "-C", linked, "rev-parse", "--absolute-git-dir"], text=True).strip())
        common = os.path.realpath(subprocess.check_output(
            ["git", "-C", linked, "rev-parse", "--git-common-dir"], text=True).strip())
        for path in (gitdir, common):
            with self.subTest(path=path):
                self.assertIn(f'(subpath "{path}")', profile)

    def test_mutable_devin_does_not_use_the_readonly_process_sandbox(self):
        launchmod.orca_launcher(
            "devin", "swe-2-1-high", "implement the diff", self.checkout,
            read_only=False, catalog_verifier=catalog_ok,
            runner=self.runner(self.terminal_success()),
            **self.antigravity_metadata("gemini-4-neon", "implement this"))
        cmd, _ = self.commands[0]
        parts = shlex.split(unwrap_terminal_command(cmd[cmd.index("--command") + 1]))
        self.assertEqual(parts[0], "/test/bin/devin")
        self.assertNotIn("--process-model", parts)
        self.assertEqual(parts[parts.index("--permission-mode") + 1], "dangerous")
        self.assertIn("-p", parts)
        self.assertEqual(parts[parts.index("-p") + 1], "--")

    def test_unattended_devin_readonly_requires_os_write_sandbox(self):
        with patch("subr.integrations.write_sandbox_available", return_value=False):
            with self.assertRaises(launchmod.UnsupportedIntegration):
                launchmod.orca_launcher(
                    "devin", "swe-2-1-high", "inspect the diff", self.checkout,
                    read_only=True, supervised=False, catalog_verifier=catalog_ok,
                    runner=self.runner(self.terminal_success()), **self.metadata())
        self.assertEqual(self.commands, [])

    def test_supervised_devin_readonly_may_launch_without_os_write_sandbox(self):
        with patch("subr.integrations.write_sandbox_available", return_value=False):
            launchmod.orca_launcher(
                "devin", "swe-2-1-high", "inspect the diff", self.checkout,
                read_only=True, supervised=True, catalog_verifier=catalog_ok,
                runner=self.runner(self.terminal_success()),
                **self.antigravity_metadata("gemini-4-neon", "review this"))
        cmd, _ = self.commands[0]
        self.assertIn("--focus", cmd)
        parts = shlex.split(unwrap_terminal_command(cmd[cmd.index("--command") + 1]))
        self.assertEqual(parts[0], "/test/bin/devin")
        self.assertNotIn("--process-model", parts)

    def test_antigravity_launch_uses_direct_headless_cli_and_write_boundary(self):
        receipt = launchmod.orca_launcher(
            "antigravity", "gemini-4-neon", "review this", self.checkout,
            read_only=True, catalog_verifier=catalog_ok,
            runner=self.runner(self.terminal_success("subr-att-2")),
            **self.antigravity_metadata("gemini-4-neon", "review this", "att-2"))
        cmd, kwargs = self.commands[0]
        self.assertEqual(cmd[:3], ["orca", "terminal", "create"])
        self.assertEqual(cmd[cmd.index("--worktree") + 1], "path:" + os.path.abspath(self.checkout))
        self.assertNotIn("--focus", cmd)
        self.assertEqual(kwargs.get("cwd"), self.checkout)
        shell_command = cmd[cmd.index("--command") + 1]
        parts = shlex.split(unwrap_terminal_command(shell_command))
        self.assertEqual(parts[:2], ["/usr/bin/sandbox-exec", "-f"])
        profile_path = parts[2]
        self.assertEqual(parts[3], "/test/bin/agy")
        self.assertIn("--no-server", parts)
        self.assertNotIn("--mode", parts)
        self.assertEqual(parts[parts.index("--model") + 1], "gemini-4-neon-high")
        self.assertEqual(parts[parts.index("--output-format") + 1], "stream-json")
        self.assertIn("--print=review this", parts)
        settings_path = parts[parts.index("--settings") + 1]
        with open(profile_path) as f:
            profile = f.read()
        self.assertIn("(deny file-write*", profile)
        self.assertIn(f'(subpath "{os.path.realpath(self.checkout)}")', profile)
        self.assertTrue(settings_path.endswith("att-2.agy-settings.json"))
        stream_path = receipt["runtime_pin"]["stream_log"]
        stderr_path = receipt["runtime_pin"]["stderr_log"]
        for protected in (stream_path, stderr_path, settings_path,
                          self.instructions.replace("att-1", "att-2"),
                          self.pin_evidence.replace("att-1", "att-2"), profile_path):
            self.assertIn(f'(literal "{os.path.realpath(protected)}")', profile)
        self.assertNotIn(f'(literal "{os.path.realpath(self.artifact.replace("att-1", "att-2"))}")', profile)
        self.assertIn(">", parts)
        self.assertEqual(parts[parts.index(">") + 1], stream_path)
        self.assertEqual(parts[-1], stderr_path)

        with open(settings_path) as f:
            settings = json.load(f)
        self.assertEqual(settings["agentMode"], "")
        self.assertEqual(settings["toolPermission"], "request-review")
        self.assertTrue(settings["enableTerminalSandbox"])
        allow = settings["permissions"]["allow"]
        deny = settings["permissions"]["deny"]
        artifact = self.artifact.replace("att-1", "att-2")
        self.assertIn(f"write_file({os.path.realpath(artifact)})", allow)
        self.assertIn(f"read_file({os.path.realpath(artifact)})", allow)
        self.assertIn(f"write_file({os.path.realpath(self.checkout)})", deny)
        self.assertIn("command(*)", deny)
        self.assertIn("mcp(*)", deny)
        self.assertIn(f"write_file({os.path.realpath(stream_path)})", deny)
        self.assertIn(f"write_file({os.path.realpath(stderr_path)})", deny)
        self.assertEqual(receipt["handle"], "term-1")
        self.assertEqual(receipt["runtime_pin"]["status"], "pending")
        self.assertEqual(receipt["runtime_pin"]["pin"], "gemini-4-neon-high")
        self.assertEqual(receipt["model_verification"]["cli_model"], "gemini-4-neon-high")
        self.assertEqual(receipt["recovery"]["kind"], "terminal-title")
        self.assertEqual(receipt["recovery"]["runtime_pin"]["stream_log"], stream_path)

        pin_path = self.pin_evidence.replace("att-1", "att-2")
        with open(pin_path) as f:
            pin = json.load(f)
        self.assertEqual(pin["verification"]["cli_model"], "gemini-4-neon-high")

    def test_linked_worktree_git_metadata_is_inside_readonly_write_boundary(self):
        main = tempfile.mkdtemp()
        subprocess.run(["git", "init", "-q", main], check=True)
        subprocess.run(["git", "-C", main, "config", "user.email", "t@t"], check=True)
        subprocess.run(["git", "-C", main, "config", "user.name", "t"], check=True)
        with open(os.path.join(main, "a.py"), "w") as f:
            f.write("x = 1\n")
        subprocess.run(["git", "-C", main, "add", "."], check=True)
        subprocess.run(["git", "-C", main, "commit", "-qm", "init"], check=True)
        linked = os.path.join(tempfile.mkdtemp(), "linked")
        subprocess.run(["git", "-C", main, "worktree", "add", "-q", linked], check=True)

        launchmod.orca_launcher(
            "antigravity", "gemini-4-neon", "review this", linked,
            read_only=True, catalog_verifier=catalog_ok,
            runner=self.runner({"ok": True, "result": {"terminal": {
                "handle": "term-1", "title": "subr-att-1",
                "worktreeId": "repo-test::" + linked,
            }}}), **self.antigravity_metadata("gemini-4-neon", "review this"))
        cmd, _ = self.commands[0]
        parts = shlex.split(unwrap_terminal_command(cmd[cmd.index("--command") + 1]))
        profile_path = parts[2]
        settings_path = parts[parts.index("--settings") + 1]
        gitdir = os.path.realpath(subprocess.check_output(
            ["git", "-C", linked, "rev-parse", "--absolute-git-dir"], text=True).strip())
        common = os.path.realpath(subprocess.check_output(
            ["git", "-C", linked, "rev-parse", "--git-common-dir"], text=True).strip())
        with open(profile_path) as f:
            profile = f.read()
        with open(settings_path) as f:
            settings = json.load(f)
        for path in (gitdir, common):
            with self.subTest(path=path):
                self.assertIn(f'(subpath "{path}")', profile)
                self.assertIn(f"write_file({path})", settings["permissions"]["deny"])

    def test_readonly_subdirectory_checkout_is_rejected_before_launch(self):
        subdir = os.path.join(self.checkout, "pkg")
        os.makedirs(subdir)
        with self.assertRaises(launchmod.UnsupportedIntegration):
            launchmod.orca_launcher(
                "antigravity", "gemini-4-neon", "review this", subdir,
                read_only=True, catalog_verifier=catalog_ok,
                runner=self.runner(self.terminal_success()),
                **self.antigravity_metadata("gemini-4-neon", "review this"))
        self.assertEqual(self.commands, [])

    def test_extra_protected_inputs_are_write_denied_in_boundary_and_settings(self):
        protected_input = os.path.join(self.evidence, "att-1.diff.patch")
        with open(protected_input, "w") as f:
            f.write("diff")
        launchmod.orca_launcher(
            "antigravity", "gemini-4-neon", "review this", self.checkout,
            read_only=True, catalog_verifier=catalog_ok,
            runner=self.runner(self.terminal_success()), protected_paths=[protected_input],
            **self.antigravity_metadata("gemini-4-neon", "review this"))
        cmd, _ = self.commands[0]
        parts = shlex.split(unwrap_terminal_command(cmd[cmd.index("--command") + 1]))
        settings_path = parts[parts.index("--settings") + 1]
        with open(parts[2]) as f:
            profile = f.read()
        with open(settings_path) as f:
            settings = json.load(f)
        real = os.path.realpath(protected_input)
        self.assertIn(f'(literal "{real}")', profile)
        self.assertIn(f"write_file({real})", settings["permissions"]["deny"])
        self.assertIn(f"read_file({real})", settings["permissions"]["allow"])

    def test_mutable_antigravity_does_not_deny_checkout_or_commands(self):
        launchmod.orca_launcher(
            "antigravity", "gemini-4-neon", "implement this", self.checkout,
            read_only=False, catalog_verifier=catalog_ok,
            runner=self.runner(self.terminal_success()),
            **self.antigravity_metadata("gemini-4-neon", "implement this"))
        cmd, _ = self.commands[0]
        parts = shlex.split(unwrap_terminal_command(cmd[cmd.index("--command") + 1]))
        settings_path = parts[parts.index("--settings") + 1]
        with open(settings_path) as f:
            settings = json.load(f)
        self.assertEqual(settings["agentMode"], "auto")
        deny = settings["permissions"]["deny"]
        self.assertNotIn(f"write_file({os.path.realpath(self.checkout)})", deny)
        self.assertNotIn("command(*)", deny)
        self.assertNotIn("mcp(*)", deny)

    def test_unattended_readonly_requires_os_write_sandbox(self):
        with patch("subr.integrations.write_sandbox_available", return_value=False):
            with self.assertRaises(launchmod.UnsupportedIntegration):
                launchmod.orca_launcher(
                    "antigravity", "gemini-4-neon", "review this", self.checkout,
                    read_only=True, supervised=False, catalog_verifier=catalog_ok,
                    runner=self.runner(self.terminal_success()),
                    **self.antigravity_metadata("gemini-4-neon", "review this"))
        self.assertEqual(self.commands, [])

    def test_supervised_readonly_may_launch_without_os_write_sandbox(self):
        with patch("subr.integrations.write_sandbox_available", return_value=False):
            receipt = launchmod.orca_launcher(
                "antigravity", "gemini-4-neon", "review this", self.checkout,
                read_only=True, supervised=True, catalog_verifier=catalog_ok,
                runner=self.runner(self.terminal_success()),
                **self.antigravity_metadata("gemini-4-neon", "review this"))
        cmd, _ = self.commands[0]
        self.assertIn("--focus", cmd)
        shell_command = cmd[cmd.index("--command") + 1]
        parts = shlex.split(unwrap_terminal_command(shell_command))
        self.assertEqual(parts[0], "/test/bin/agy")
        settings_path = parts[parts.index("--settings") + 1]
        with open(settings_path) as f:
            settings = json.load(f)
        self.assertEqual(settings["agentMode"], "")
        # Supervision must be real: stream-json remains visible in the focused
        # terminal while tee captures the same bytes as runtime-pin evidence.
        self.assertIn("|", parts)
        self.assertEqual(parts[parts.index("|") + 1], "tee")
        self.assertNotIn(">", parts)
        boundary = receipt["permission_evidence"]["boundary"]
        self.assertNotIn("sandboxed process cannot write", boundary)
        self.assertIn("no OS write sandbox", boundary)

    def test_tab_and_crlf_whitespace_in_prompts_is_launchable(self):
        launchmod.orca_launcher(
            "antigravity", "gemini-4-neon", "review\tthis\r\ncarefully", self.checkout,
            read_only=True, catalog_verifier=catalog_ok,
            runner=self.runner(self.terminal_success()),
            **self.antigravity_metadata("gemini-4-neon", "review\tthis\r\ncarefully"))
        self.assertEqual(len(self.commands), 1)

    def test_nul_in_prompt_is_rejected_before_launch(self):
        with self.assertRaises(launchmod.LaunchError):
            launchmod.orca_launcher(
                "antigravity", "gemini-4-neon", "bad\x00prompt", self.checkout,
                read_only=True, catalog_verifier=catalog_ok,
                runner=self.runner(self.terminal_success()),
                **self.antigravity_metadata("gemini-4-neon", "bad\x00prompt"))
        self.assertEqual(self.commands, [])

    def test_permission_pattern_characters_in_paths_fail_closed(self):
        wildcard_checkout = os.path.join(self.checkout, "wild*checkout")
        os.makedirs(wildcard_checkout)
        with self.assertRaises(launchmod.UnsupportedIntegration):
            launchmod.orca_launcher(
                "antigravity", "gemini-4-neon", "review this", wildcard_checkout,
                read_only=True, catalog_verifier=catalog_ok,
                runner=self.runner(self.terminal_success()),
                **self.antigravity_metadata("gemini-4-neon", "review this"))
        self.assertEqual(self.commands, [])

        for suffix in ("space", "unicode"):
            evidence_dir = os.path.join(self.evidence, suffix)
            os.makedirs(evidence_dir)
            filename = "att space.result.json" if suffix == "space" else "att-ü.result.json"
            metadata = {
                "attempt_id": "att-1",
                "artifact_path": os.path.join(evidence_dir, filename),
                "evidence_dir": evidence_dir,
                "instructions_path": os.path.join(evidence_dir, "att-1.instructions.md"),
                "pin_evidence_path": os.path.join(evidence_dir, "att-1.pin.json"),
            }
            with self.assertRaises(launchmod.UnsupportedIntegration, msg=suffix):
                launchmod.orca_launcher(
                    "antigravity", "gemini-4-neon", "review this", self.checkout,
                    read_only=True, catalog_verifier=catalog_ok,
                    runner=self.runner(self.terminal_success()),
                    **dict(metadata, capacity_admission=self.capacity_admission(
                        "gemini-4-neon", "review this")))

    def test_readonly_artifact_inside_checkout_is_not_enforceable(self):
        inside = os.path.join(self.checkout, "att-1.result.json")
        with self.assertRaises(launchmod.UnsupportedIntegration):
            launchmod.orca_launcher(
                "antigravity", "gemini-4-neon", "review this", self.checkout,
                read_only=True, catalog_verifier=catalog_ok,
                runner=self.runner(self.terminal_success()),
                attempt_id="att-1", artifact_path=inside,
                evidence_dir=self.evidence, instructions_path=self.instructions,
                pin_evidence_path=self.pin_evidence,
                capacity_admission=self.capacity_admission("gemini-4-neon", "review this"))
        self.assertEqual(self.commands, [])

    def test_non_dict_terminal_create_json_is_ambiguous_not_attribute_error(self):
        for idx, payload in enumerate((None, [], 123)):
            with self.subTest(payload=payload):
                self.commands.clear()
                attempt = f"att-scalar-{idx}"
                # completed() JSON-encodes scalar payloads exactly as a malformed Orca receipt.
                with self.assertRaises(launchmod.AmbiguousLaunch):
                    launchmod.orca_launcher(
                        "antigravity", "gemini-4-neon", "do work", self.checkout,
                        catalog_verifier=catalog_ok, runner=self.runner(payload),
                        **self.antigravity_metadata("gemini-4-neon", "do work", attempt))
                self.assertEqual(len(self.commands), 1)

    def test_timeout_is_ambiguous_and_does_not_retry_inside_launcher(self):
        def timeout_runner(cmd, **kwargs):
            self.commands.append((list(cmd), kwargs))
            raise subprocess.TimeoutExpired(cmd, 60)
        with self.assertRaises(launchmod.AmbiguousLaunch):
            launchmod.orca_launcher(
                "antigravity", "gemini-4-neon", "do work", self.checkout,
                catalog_verifier=catalog_ok, runner=timeout_runner,
                **self.antigravity_metadata("gemini-4-neon", "do work"))
        self.assertEqual(len(self.commands), 1)
        self.assertTrue(os.path.exists(self.pin_evidence))


class TestRuntimePinAudit(LaunchCase):
    def runtime(self, stream_path, status="pending"):
        return {"method": "agy-stream-json-init", "status": status,
                "pin": "gemini-4-neon-high", "stream_log": stream_path}

    def write_stream(self, events):
        path = os.path.join(self.evidence, "stream.jsonl")
        with open(path, "w") as f:
            for event in events:
                f.write(json.dumps(event) + "\n")
        return path

    def init_event(self, model="gemini-4-neon-high", cwd=None):
        return {"event": "init", "conversation_id": "conv-1",
                "init": {"cwd": cwd or self.checkout, "model": model,
                         "permission_mode": "request-review", "tools": []}}

    def test_stream_init_verifies_exact_cli_model_and_checkout(self):
        path = self.write_stream([self.init_event(),
                                  {"event": "result", "result": {"status": "SUCCESS"}}])
        audit = launchmod.audit_runtime_pin(
            "antigravity", "gemini-4-neon", "prompt", self.checkout,
            self.runtime(path), expected_pin="gemini-4-neon-high")
        self.assertEqual(audit["status"], "verified")
        self.assertEqual(audit["observed_model"], "gemini-4-neon-high")
        self.assertEqual(audit["conversation_id"], "conv-1")

    def test_stream_init_model_mismatch_is_hard_failure(self):
        path = self.write_stream([self.init_event(model="gemini-4-neon-low")])
        with self.assertRaises(launchmod.PinMismatchError):
            launchmod.audit_runtime_pin(
                "antigravity", "gemini-4-neon", "prompt", self.checkout,
                self.runtime(path), expected_pin="gemini-4-neon-high")

    def test_missing_stream_is_pending_not_acceptance(self):
        audit = launchmod.audit_runtime_pin(
            "antigravity", "gemini-4-neon", "prompt", self.checkout,
            self.runtime(os.path.join(self.evidence, "absent.jsonl")),
            expected_pin="gemini-4-neon-high")
        self.assertEqual(audit["status"], "pending")

    def test_terminal_error_before_init_is_unsupported_completion_evidence(self):
        path = self.write_stream([{"event": "result", "result": {
            "status": "ERROR", "error": "invalid model selection"}}])
        audit = launchmod.audit_runtime_pin(
            "antigravity", "gemini-4-neon", "prompt", self.checkout,
            self.runtime(path), expected_pin="gemini-4-neon-high")
        self.assertEqual(audit["status"], "unsupported")
        self.assertIn("before init", audit["reason"])

    def test_coordinator_recorded_verified_evidence_is_reused(self):
        runtime = self.runtime("missing", status="verified")
        runtime["observed_model"] = "gemini-4-neon-high"
        runtime["cwd"] = self.checkout
        audit = launchmod.audit_runtime_pin(
            "antigravity", "gemini-4-neon", "prompt", self.checkout,
            runtime, expected_pin="gemini-4-neon-high")
        self.assertEqual(audit["status"], "verified")
        self.assertIs(audit, runtime)

    def test_verified_stream_evidence_from_wrong_checkout_is_mismatch(self):
        runtime = self.runtime("missing", status="verified")
        runtime["observed_model"] = "gemini-4-neon-high"
        runtime["cwd"] = "/elsewhere"
        with self.assertRaises(launchmod.PinMismatchError):
            launchmod.audit_runtime_pin(
                "antigravity", "gemini-4-neon", "prompt", self.checkout,
                runtime, expected_pin="gemini-4-neon-high")

    def test_incomplete_verified_stream_evidence_is_not_trusted(self):
        runtime = {"method": "agy-stream-json-init", "status": "verified",
                   "pin": "gemini-4-neon-high", "observed_model": "gemini-4-neon-high"}
        audit = launchmod.audit_runtime_pin(
            "antigravity", "gemini-4-neon", "prompt", self.checkout,
            runtime, expected_pin="gemini-4-neon-high")
        self.assertNotEqual(audit["status"], "verified")

    def test_incomplete_verified_devin_evidence_is_not_trusted(self):
        runtime = {"method": "devin-session-db", "status": "verified",
                   "pin": "swe-2-1-high", "observed_model": "swe-2-1-high"}
        audit = launchmod.audit_runtime_pin(
            "devin", "swe-2-1-high", "the exact prompt", self.checkout,
            runtime, expected_pin="swe-2-1-high")
        self.assertNotEqual(audit["status"], "verified")

    def test_same_path_requires_absolute_strings(self):
        self.assertTrue(launchmod._same_path(self.checkout, os.path.realpath(self.checkout)))
        for bad in ("", ".", None, 0):
            with self.subTest(bad=bad):
                self.assertFalse(launchmod._same_path(bad, self.checkout))
                self.assertFalse(launchmod._same_path(self.checkout, bad))

    def test_runtime_method_must_match_launch_agent(self):
        path = self.write_stream([self.init_event()])
        runtime = {"method": "agy-stream-json-init", "status": "pending",
                   "pin": "swe-2-1-high", "stream_log": path}
        audit = launchmod.audit_runtime_pin(
            "devin", "swe-2-1-high", "prompt", self.checkout,
            runtime, expected_pin="swe-2-1-high")
        self.assertEqual(audit["status"], "unsupported")
        self.assertIn("does not belong", audit["reason"])

    def test_later_contradictory_stream_init_is_hard_failure(self):
        path = self.write_stream([
            self.init_event(),
            self.init_event(model="gemini-4-neon-low"),
        ])
        with self.assertRaises(launchmod.PinMismatchError):
            launchmod.audit_runtime_pin(
                "antigravity", "gemini-4-neon", "prompt", self.checkout,
                self.runtime(path), expected_pin="gemini-4-neon-high")

    def test_verified_devin_evidence_requires_working_directory_binding(self):
        runtime = {"method": "devin-session-db", "status": "verified",
                   "pin": "swe-2-1-high", "observed_model": "swe-2-1-high",
                   "session_id": "sess-1", "working_directory": "/elsewhere"}
        with self.assertRaises(launchmod.PinMismatchError):
            launchmod.audit_runtime_pin(
                "devin", "swe-2-1-high", "the exact prompt", self.checkout,
                runtime, expected_pin="swe-2-1-high")

    def test_absent_devin_session_database_is_pending_not_terminal(self):
        audit = launchmod.audit_runtime_pin(
            "devin", "swe-2-1-high", "the exact prompt", self.checkout,
            {"method": "devin-session-db", "status": "pending", "pin": "swe-2-1-high"},
            expected_pin="swe-2-1-high")
        self.assertEqual(audit["status"], "pending")
        self.assertIn("absent", audit["reason"])

    def test_locked_devin_session_database_is_pending_not_terminal(self):
        path = self.write_devin_db()
        locker = sqlite3.connect(path)
        try:
            locker.execute("BEGIN EXCLUSIVE")
            locker.execute("INSERT INTO prompt_history VALUES (?,?,?,?)",
                           ("uncommitted", 101, "sess-1", 0))
            os.environ["SUBR_DEVIN_DB"] = path
            audit = launchmod.audit_runtime_pin(
                "devin", "swe-2-1-high", "the exact prompt", self.checkout,
                {"method": "devin-session-db", "status": "pending", "pin": "swe-2-1-high"},
                expected_pin="swe-2-1-high")
        finally:
            locker.close()
        self.assertEqual(audit["status"], "pending")
        self.assertIn("locked", audit["reason"])

    def test_incompatible_devin_session_schema_is_unsupported(self):
        path = os.path.join(self.evidence, "sessions.db")
        db = sqlite3.connect(path)
        db.execute("CREATE TABLE unrelated(id TEXT)")
        db.commit()
        db.close()
        os.environ["SUBR_DEVIN_DB"] = path
        audit = launchmod.audit_runtime_pin(
            "devin", "swe-2-1-high", "the exact prompt", self.checkout,
            {"method": "devin-session-db", "status": "pending", "pin": "swe-2-1-high"},
            expected_pin="swe-2-1-high")
        self.assertEqual(audit["status"], "unsupported")
        self.assertIn("schema", audit["reason"])

    def write_devin_db(self, model="swe-2-1-high", workdir=None):
        path = os.path.join(self.evidence, "sessions.db")
        db = sqlite3.connect(path)
        db.execute("CREATE TABLE sessions(id TEXT, model TEXT, agent_mode TEXT, working_directory TEXT)")
        db.execute("CREATE TABLE prompt_history(content TEXT, timestamp INTEGER, session_id TEXT, is_shell INTEGER)")
        db.execute("INSERT INTO sessions VALUES (?,?,?,?)",
                   ("sess-1", model, "normal", self.checkout if workdir is None else workdir))
        db.execute("INSERT INTO prompt_history VALUES (?,?,?,?)",
                   ("the exact prompt", 100, "sess-1", 0))
        db.commit()
        db.close()
        return path

    def test_devin_session_database_verifies_exact_model(self):
        os.environ["SUBR_DEVIN_DB"] = self.write_devin_db()
        audit = launchmod.audit_runtime_pin(
            "devin", "swe-2-1-high", "the exact prompt", self.checkout,
            {"method": "devin-session-db", "status": "pending", "pin": "swe-2-1-high"},
            expected_pin="swe-2-1-high")
        self.assertEqual(audit["status"], "verified")
        self.assertEqual(audit["session_id"], "sess-1")

    def test_devin_session_database_model_mismatch_is_hard_failure(self):
        os.environ["SUBR_DEVIN_DB"] = self.write_devin_db(model="swe-2-1-max")
        with self.assertRaises(launchmod.PinMismatchError):
            launchmod.audit_runtime_pin(
                "devin", "swe-2-1-high", "the exact prompt", self.checkout,
                {"method": "devin-session-db", "status": "pending", "pin": "swe-2-1-high"},
                expected_pin="swe-2-1-high")

    def test_devin_session_without_checkout_binding_is_not_accepted(self):
        os.environ["SUBR_DEVIN_DB"] = self.write_devin_db(workdir="")
        audit = launchmod.audit_runtime_pin(
            "devin", "swe-2-1-high", "the exact prompt", self.checkout,
            {"method": "devin-session-db", "status": "pending", "pin": "swe-2-1-high"},
            expected_pin="swe-2-1-high")
        self.assertEqual(audit["status"], "pending")
        self.assertNotEqual(audit.get("observed_model"), "swe-2-1-high")


class TestRecovery(LaunchCase):
    def pane_tree(self, handles):
        nodes = [{"type": "pane", "handle": handle, "tabId": "tab-1",
                  "leafId": "leaf-" + handle} for handle in handles]
        while len(nodes) > 1:
            second = nodes.pop()
            first = nodes.pop()
            nodes.append({"type": "pane-split", "direction": "horizontal",
                          "first": first, "second": second})
        return nodes[0]

    def visual_layout(self, title, handles, worktree=None):
        return {"worktreePath": worktree or self.checkout,
                "root": {"type": "group", "groupId": "group-1", "tabs": [
                    {"tabId": "tab-1", "title": title, "panes": self.pane_tree(handles)},
                ]}}

    def list_payload(self, terminals, layouts):
        return {"ok": True, "result": {"terminals": terminals, "visualLayouts": layouts}}

    def test_terminal_title_reconciliation_recovers_unique_handle_by_visual_tab_title(self):
        payload = self.list_payload([
            {"handle": "wrong-checkout", "title": "subr-att-9", "worktreePath": "/elsewhere"},
            # Agent CLIs may repaint terminals[].title; the stable recovery key is
            # the visual tab title set by terminal create.
            {"handle": "term-9", "title": "agent-controlled-title", "worktreePath": self.checkout},
        ], [self.visual_layout("subr-att-9", ["term-9"])])
        receipt = launchmod.orca_recovery({"kind": "terminal-title", "title": "subr-att-9"},
                                          self.checkout, runner=self.runner(payload))
        cmd, _ = self.commands[0]
        self.assertEqual(cmd[:3], ["orca", "terminal", "list"])
        self.assertIn("--include-visual-layouts", cmd)
        self.assertEqual(receipt["handle"], "term-9")
        self.assertTrue(receipt["recovered"])

    def test_terminal_title_reconciliation_handles_nested_visual_layouts(self):
        layout = self.visual_layout("subr-att-9", ["term-9"])
        nested = {"type": "split", "direction": "horizontal",
                  "first": {"type": "group", "groupId": "empty", "tabs": []},
                  "second": layout["root"]}
        payload = self.list_payload([
            {"handle": "term-9", "title": "repainted", "worktreePath": self.checkout},
        ], [{"worktreePath": self.checkout, "root": nested}])
        receipt = launchmod.orca_recovery({"kind": "terminal-title", "title": "subr-att-9"},
                                          self.checkout, runner=self.runner(payload))
        self.assertEqual(receipt["handle"], "term-9")

    def test_terminal_recovery_preserves_pin_and_runtime_evidence(self):
        payload = self.list_payload([
            {"handle": "term-9", "title": "repainted", "worktreePath": self.checkout},
        ], [self.visual_layout("subr-att-9", ["term-9"])])
        runtime = {"method": "agy-stream-json-init", "status": "pending",
                   "pin": "gemini-4-neon-high", "stream_log": "/tmp/stream"}
        verification = {"method": "fake-catalog", "model": "gemini-4-neon",
                        "cli_model": "gemini-4-neon-high"}
        recovery = {"kind": "terminal-title", "title": "subr-att-9",
                    "runtime_pin": runtime, "model_verification": verification}
        receipt = launchmod.orca_recovery(recovery, self.checkout, runner=self.runner(payload))
        self.assertEqual(receipt["runtime_pin"], runtime)
        self.assertEqual(receipt["model_verification"], verification)

    def test_terminal_without_checkout_binding_is_not_accepted(self):
        payload = self.list_payload([
            {"handle": "term-unbound", "title": "repainted", "worktreePath": ""},
        ], [self.visual_layout("subr-att-9", ["term-unbound"])])
        with self.assertRaises(launchmod.AmbiguousLaunch):
            launchmod.orca_recovery({"kind": "terminal-title", "title": "subr-att-9"},
                                    self.checkout, runner=self.runner(payload))

    def test_terminal_recovery_accepts_canonical_worktree_id_binding(self):
        payload = self.list_payload([
            {"handle": "term-9", "title": "repainted",
             "worktreeId": "repo-test::" + self.checkout},
        ], [self.visual_layout("subr-att-9", ["term-9"])])
        receipt = launchmod.orca_recovery({"kind": "terminal-title", "title": "subr-att-9"},
                                          self.checkout, runner=self.runner(payload))
        self.assertEqual(receipt["handle"], "term-9")

    def test_non_dict_terminal_list_json_remains_ambiguous_not_attribute_error(self):
        for payload in (None, [], 123):
            with self.subTest(payload=payload):
                with self.assertRaises(launchmod.AmbiguousLaunch):
                    launchmod.orca_recovery({"kind": "terminal-title", "title": "subr-att-9"},
                                            self.checkout, runner=self.runner(payload))

    def test_terminal_title_conflict_or_absence_remains_ambiguous(self):
        cases = [
            ([], []),
            ([{"handle": "a", "title": "one", "worktreePath": self.checkout},
              {"handle": "b", "title": "two", "worktreePath": self.checkout}],
             [self.visual_layout("subr-att-9", ["a", "b"])]),
            ([{"handle": "a", "title": "one", "worktreePath": self.checkout}],
             []),
        ]
        for terminals, layouts in cases:
            self.commands.clear()
            payload = self.list_payload(terminals, layouts)
            with self.assertRaises(launchmod.AmbiguousLaunch):
                launchmod.orca_recovery({"kind": "terminal-title", "title": "subr-att-9"},
                                        self.checkout, runner=self.runner(payload))
            self.assertEqual(len(self.commands), 1)  # inventory only; no fresh create


if __name__ == "__main__":
    unittest.main()
