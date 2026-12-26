"""Governed metered Devin frontier capacity tests. No live workers or network."""
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from subr import inventory as invmod
from subr import launch as launchmod
from subr import providers, store, terminal as terminalmod
from subr import execute as EX
from subr import capacity as CAP
from subr import router as routermod
from subr import plan as planmod


def frontier_cfg(enabled=True, efforts=("medium",)):
    return {"subscriptions": {"devin": {
        "enabled": True, "windows": {}, "models": {},
        "metered_frontier": {
            "enabled": enabled,
            "efforts": list(efforts),
            "families": {
                "claude-opus-5-6": {"family": "anthropic", "tier": "frontier",
                                    "preference": 25,
                                    "capabilities": ["coding", "reasoning", "long-context"]},
                "gpt-6-3-astra": {"family": "openai", "tier": "frontier",
                                  "preference": 25,
                                  "capabilities": ["coding", "reasoning", "long-context"]},
            },
        },
    }}}


def catalog_variants():
    variants = {}
    for family in ("claude-opus-5-6", "gpt-6-3-astra"):
        for effort in ("low", "medium", "high"):
            variants[family + "-" + effort] = {
                "model_uid": family + "-" + effort,
                "hosted_family": family,
                "cost_tier": "High cost",
                "cost_summary": "$4 / 1M Input",
                "max_context_tokens": 1000000,
            }
    variants["claude-opus-5-6-medium-priority"] = {
        "model_uid": "claude-opus-5-6-medium-priority",
        "hosted_family": "claude-opus-5-6",
        "cost_tier": "High cost", "cost_summary": "$8", "max_context_tokens": 1000000,
    }
    return variants


def status_payload(percent_daily=100, percent_weekly=100, models=None):
    models = models if models is not None else [
        {"modelUid": "claude-opus-5-6-medium", "label": "Claude Opus 5.6 Medium"},
        {"modelUid": "gpt-6-3-astra-medium", "label": "GPT-6.3 Astra Medium Thinking"},
    ]
    return {"userStatus": {
        "planStatus": {
            "planInfo": {
                "isDevin": True,
                "billingStrategy": "BILLING_STRATEGY_QUOTA",
                "planName": "Pro",
                "teamsTier": "TEAMS_TIER_DEVIN_PRO",
            },
            "dailyQuotaRemainingPercent": str(percent_daily),
            "dailyQuotaResetAtUnix": str(int(time.time()) + 3600),
            "weeklyQuotaRemainingPercent": str(percent_weekly),
            "weeklyQuotaResetAtUnix": str(int(time.time()) + 86400),
        },
        "cascadeModelConfigData": {"clientModelConfigs": models},
    }}


class DiscoveryTests(unittest.TestCase):
    def test_disabled_opt_in_discovers_nothing(self):
        cfg = frontier_cfg(enabled=False)
        with patch("subr.providers.devin_catalog_variants", return_value=catalog_variants()):
            self.assertEqual(providers.metered_devin_frontier_models(cfg), {})

    def test_enabled_discovers_exact_effort_variants_with_vendor_family(self):
        cfg = frontier_cfg()
        with patch("subr.providers.devin_catalog_variants", return_value=catalog_variants()):
            models = providers.metered_devin_frontier_models(cfg)
        self.assertEqual(set(models), {"claude-opus-5-6-medium", "gpt-6-3-astra-medium"})
        self.assertEqual(models["claude-opus-5-6-medium"]["family"], "anthropic")
        self.assertEqual(models["gpt-6-3-astra-medium"]["family"], "openai")
        self.assertEqual(models["claude-opus-5-6-medium"]["tier"], "frontier")
        self.assertTrue(models["claude-opus-5-6-medium"]["metered_frontier"])
        self.assertEqual(models["claude-opus-5-6-medium"]["max_context_tokens"], 1000000)

    def test_free_or_priceless_variants_are_never_metered_frontier(self):
        cfg = frontier_cfg()
        variants = catalog_variants()
        variants["claude-opus-5-6-medium"] = dict(
            variants["claude-opus-5-6-medium"], cost_tier="Free", cost_summary=None)
        with patch("subr.providers.devin_catalog_variants", return_value=variants):
            models = providers.metered_devin_frontier_models(cfg)
        self.assertNotIn("claude-opus-5-6-medium", models)
        self.assertIn("gpt-6-3-astra-medium", models)

    def test_non_frontier_tier_config_is_rejected(self):
        cfg = frontier_cfg()
        fams = cfg["subscriptions"]["devin"]["metered_frontier"]["families"]
        fams["claude-opus-5-6"]["tier"] = "swe"
        with patch("subr.providers.devin_catalog_variants", return_value=catalog_variants()):
            models = providers.metered_devin_frontier_models(cfg)
        self.assertNotIn("claude-opus-5-6-medium", models)

    def test_malformed_context_types_are_unverifiable(self):
        """Strict schema validation: string/float/bool context evidence is
        never coerced — a string '1000000' crashed context_fits with TypeError."""
        for bad in ("1000000", 1000000.0, True, 0, -5, None):
            cfg = frontier_cfg()
            variants = catalog_variants()
            variants["claude-opus-5-6-medium"] = dict(
                variants["claude-opus-5-6-medium"], max_context_tokens=bad)
            with patch("subr.providers.devin_catalog_variants", return_value=variants):
                models = providers.metered_devin_frontier_models(cfg)
            self.assertNotIn("claude-opus-5-6-medium", models,
                             f"context {bad!r} must be unverifiable")
            self.assertIn("gpt-6-3-astra-medium", models)

    def test_malformed_cost_evidence_types_are_unverifiable(self):
        cfg = frontier_cfg()
        for key, bad in (("cost_tier", 5), ("cost_tier", ""), ("cost_summary", 1),
                         ("cost_summary", None), ("cost_summary", True)):
            variants = catalog_variants()
            variants["claude-opus-5-6-medium"] = dict(
                variants["claude-opus-5-6-medium"], **{key: bad})
            with patch("subr.providers.devin_catalog_variants", return_value=variants):
                models = providers.metered_devin_frontier_models(cfg)
            self.assertNotIn("claude-opus-5-6-medium", models,
                             f"{key}={bad!r} must be unverifiable")

    def test_malformed_operator_capabilities_or_preference_skip_family(self):
        """OCR r1: a string capabilities value must not split into characters,
        and a non-numeric preference must not raise through discovery —
        malformed operator config makes the family unverifiable, nothing else."""
        for key, bad in (("capabilities", "coding"), ("capabilities", [1]),
                         ("capabilities", [""]), ("preference", "high"),
                         ("preference", "25.5"), ("preference", True)):
            cfg = frontier_cfg()
            fams = cfg["subscriptions"]["devin"]["metered_frontier"]["families"]
            fams["claude-opus-5-6"][key] = bad
            with patch("subr.providers.devin_catalog_variants", return_value=catalog_variants()):
                models = providers.metered_devin_frontier_models(cfg)
            self.assertNotIn("claude-opus-5-6-medium", models,
                             f"{key}={bad!r} must skip the family")
            self.assertIn("gpt-6-3-astra-medium", models,
                          "one malformed family must not abort the others")

    def test_duplicate_catalog_uid_is_ambiguous_never_shadowed(self):
        """OCR r1: a model uid under two families is ambiguous exact-pin
        evidence — last-writer-wins must not let catalog order shadow it."""
        families = [
            {"family_uid": "claude-opus-5-6", "variants": [
                {"model_uid": "claude-opus-5-6-medium", "cost_tier": "High cost"}]},
            {"family_uid": "claude-opus-5-5", "variants": [
                {"model_uid": "claude-opus-5-6-medium", "cost_tier": "Free"}]},
        ]
        flat = providers.flatten_catalog_variants(families)
        self.assertNotIn("claude-opus-5-6-medium", flat)
        # unique uids are unaffected
        families[1]["variants"][0]["model_uid"] = "claude-opus-5-5-medium"
        flat = providers.flatten_catalog_variants(families)
        self.assertIn("claude-opus-5-6-medium", flat)
        self.assertIn("claude-opus-5-5-medium", flat)


class StatusNormalizationTests(unittest.TestCase):
    def test_valid_payload_normalizes_account_wide_group(self):
        normalized = providers.normalize_devin_user_status(status_payload(), probe_ts=50.0)
        self.assertIn(providers.DEVIN_QUOTA_GROUP, normalized["groups"])
        group = normalized["groups"][providers.DEVIN_QUOTA_GROUP]
        self.assertEqual(group["daily"]["remaining_fraction"], 1.0)
        self.assertEqual(group["weekly"]["remaining_fraction"], 1.0)
        self.assertEqual(normalized["models"]["claude-opus-5-6-medium"],
                         providers.DEVIN_QUOTA_GROUP)
        self.assertEqual(normalized["integration"] if "integration" in normalized else "devin", "devin")
        self.assertEqual(normalized["probe_ts"], 50.0)

    def test_percent_boundaries_and_string_int64_accepted(self):
        normalized = providers.normalize_devin_user_status(
            status_payload(percent_daily=0, percent_weekly=37), probe_ts=1.0)
        group = normalized["groups"][providers.DEVIN_QUOTA_GROUP]
        self.assertEqual(group["daily"]["remaining_fraction"], 0.0)
        self.assertAlmostEqual(group["weekly"]["remaining_fraction"], 0.37)

    def test_malformed_percent_fails_closed(self):
        payload = status_payload()
        payload["userStatus"]["planStatus"]["weeklyQuotaRemainingPercent"] = "not-a-number"
        with self.assertRaises(providers.QuotaEvidenceError):
            providers.normalize_devin_user_status(payload)

    def test_missing_reset_fails_closed(self):
        payload = status_payload()
        del payload["userStatus"]["planStatus"]["weeklyQuotaResetAtUnix"]
        with self.assertRaises(providers.QuotaEvidenceError):
            providers.normalize_devin_user_status(payload)

    def test_non_quota_billing_strategy_fails_closed(self):
        payload = status_payload()
        payload["userStatus"]["planStatus"]["planInfo"]["billingStrategy"] = "BILLING_STRATEGY_ACU"
        with self.assertRaises(providers.QuotaEvidenceError):
            providers.normalize_devin_user_status(payload)

    def test_missing_model_configs_fail_closed(self):
        payload = status_payload(models=[])
        with self.assertRaises(providers.QuotaEvidenceError):
            providers.normalize_devin_user_status(payload)

    def test_duplicate_model_uid_fails_closed(self):
        payload = status_payload(models=[
            {"modelUid": "claude-opus-5-6-medium"},
            {"modelUid": "claude-opus-5-6-medium"},
        ])
        with self.assertRaises(providers.QuotaEvidenceError):
            providers.normalize_devin_user_status(payload)

    def test_non_dict_cascade_fails_closed_with_evidence_error(self):
        """A truthy non-dict cascadeModelConfigData previously escaped as
        AttributeError instead of the structural QuotaEvidenceError."""
        for bad in ("unexpected", ["x"], 5):
            payload = status_payload()
            payload["userStatus"]["cascadeModelConfigData"] = bad
            with self.assertRaises(providers.QuotaEvidenceError):
                providers.normalize_devin_user_status(payload)


class CredentialValidationTests(unittest.TestCase):
    def write_creds(self, tmp, token="tok", server="https://server.codeium.com"):
        path = os.path.join(tmp, "credentials.toml")
        with open(path, "w") as f:
            f.write(f'windsurf_api_key = "{token}"\napi_server_url = "{server}"\n')
        return path

    def test_valid_credentials_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self.write_creds(tmp)
            creds = providers.read_devin_credentials(path)
        self.assertEqual(creds["token"], "tok")
        self.assertEqual(creds["host"], "server.codeium.com")

    def test_untrusted_host_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self.write_creds(tmp, server="https://evil.example.com")
            with self.assertRaises(providers.QuotaEvidenceError):
                providers.read_devin_credentials(path)

    def test_http_and_userinfo_and_paths_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            for bad in ("http://server.codeium.com",
                        "https://user@server.codeium.com",
                        "https://server.codeium.com/api",
                        "https://server.codeium.com:444"):
                path = self.write_creds(tmp, server=bad)
                with self.assertRaises(providers.QuotaEvidenceError):
                    providers.read_devin_credentials(path)

    def test_missing_token_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "credentials.toml")
            with open(path, "w") as f:
                f.write('api_server_url = "https://server.codeium.com"\n')
            with self.assertRaises(providers.QuotaEvidenceError):
                providers.read_devin_credentials(path)


class InventoryTests(unittest.TestCase):
    def assemble(self, quota_live=None, quota_error=None):
        cfg = frontier_cfg()
        cfg["subscriptions"]["devin"]["models"] = {
            "claude-opus-5-6-medium": {
                "family": "anthropic", "tier": "frontier", "level": "medium",
                "metered_frontier": True, "hosted_family": "claude-opus-5-6",
                "cost_tier": "High cost", "capabilities": ["coding", "reasoning"],
                "max_context_tokens": 1000000,
            },
            "swe-2-1-max": {
                "family": "swe-2-1", "level": "max", "cost_tier": "Free",
                "capabilities": ["coding"], "max_context_tokens": 262144,
            },
        }
        with patch("subr.inventory.providers.refresh", return_value={}), \
             patch("subr.inventory.providers.discover_devin"), \
             patch("subr.inventory.providers.sync_devin", return_value={"imported": 0}), \
             patch("subr.inventory.providers.metered_frontier_config",
                   return_value={"families": {}, "efforts": ["medium"]}), \
             patch("subr.inventory.providers.devin_quota",
                   side_effect=(lambda timeout=10: quota_live) if quota_error is None
                   else RuntimeError(quota_error)), \
             patch("subr.inventory.unimported_usage", return_value={}):
            inventory, pol, problems, meta = invmod.assemble(cfg)
        return {m["model"]: m for m in inventory}, meta

    def live_quota(self, weekly=1.0):
        return {
            "groups": {providers.DEVIN_QUOTA_GROUP: {
                "daily": {"remaining_fraction": 1.0, "reset_time": int(time.time()) + 100,
                          "reset_ts": time.time() + 100},
                "weekly": {"remaining_fraction": weekly, "reset_time": int(time.time()) + 200,
                           "reset_ts": time.time() + 200},
            }},
            "models": {"claude-opus-5-6-medium": providers.DEVIN_QUOTA_GROUP},
            "probe_ts": time.time(),
        }

    def test_metered_frontier_binds_shared_group_and_keeps_vendor_family(self):
        rows, meta = self.assemble(quota_live=self.live_quota(weekly=0.6))
        row = rows["claude-opus-5-6-medium"]
        self.assertEqual(row["family"], "anthropic")
        self.assertEqual(row["tier"], "frontier")
        self.assertNotEqual(row["family"], "swe")
        self.assertFalse(row.get("verified_free"))
        self.assertEqual(row["quota_group"], providers.DEVIN_QUOTA_GROUP)
        self.assertAlmostEqual(row["frontier_fraction"], 0.6)
        self.assertFalse(row["exhausted"])
        # free SWE discovery is untouched by the metered path
        self.assertEqual(rows["swe-2-1-max"]["family"], "swe")
        self.assertTrue(rows["swe-2-1-max"]["verified_free"])

    def test_exhausted_quota_marks_frontier_exhausted(self):
        rows, meta = self.assemble(quota_live=self.live_quota(weekly=0.0))
        self.assertTrue(rows["claude-opus-5-6-medium"]["exhausted"])

    def test_probe_failure_leaves_model_unverifiable_never_unlimited(self):
        rows, meta = self.assemble(quota_error="boom")
        row = rows["claude-opus-5-6-medium"]
        self.assertIsNone(row["frontier_fraction"])
        self.assertTrue(row["capacity_unmapped"])
        self.assertTrue(any("Devin self-serve quota probe failed" in w for w in meta["warnings"]))

    def test_unbound_model_is_unverifiable(self):
        live = self.live_quota()
        live["models"] = {}
        rows, meta = self.assemble(quota_live=live)
        self.assertTrue(rows["claude-opus-5-6-medium"]["capacity_unmapped"])


class MeteredAssignmentTests(unittest.TestCase):
    def inventory(self):
        return [
            {"sub": "devin", "model": "swe-2-1-max", "family": "swe", "tier": "swe",
             "capabilities": ["coding"], "verified_free": True},
            {"sub": "devin", "model": "claude-opus-5-6-medium", "family": "anthropic",
             "tier": "frontier", "capabilities": ["coding", "reasoning"],
             "metered_frontier": True, "max_context_tokens": 1000000},
            {"sub": "antigravity", "model": "gemini-4-neon", "family": "google",
             "tier": "frontier", "capabilities": ["coding", "reasoning"],
             "max_context_tokens": 1000000},
        ]

    def test_metered_assignment_matrix(self):
        inv = self.inventory()
        self.assertTrue(EX.metered_capacity_assignment(
            "devin", "claude-opus-5-6-medium", inv))
        self.assertFalse(EX.metered_capacity_assignment("devin", "swe-2-1-max", inv))
        self.assertFalse(EX.metered_capacity_assignment("devin", "nonexistent", inv))
        self.assertTrue(EX.metered_capacity_assignment("antigravity", "gemini-4-neon", inv))
        self.assertFalse(EX.metered_capacity_assignment("claude", "anything", inv))

    def test_candidates_restrict_to_assignment_integration(self):
        inv = self.inventory()
        for entry in inv:
            entry.setdefault("frontier_fraction", 0.8)
        assignment = {"agent": "devin", "model": "claude-opus-5-6-medium",
                      "allocation": "frontier"}
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        task = {"id": "task-x", "request": "review the change", "level": "high"}
        pol = {"family_priors": {"review": "anthropic", "planning": "anthropic"},
               "capacity": {}}
        with patch("subr.execute.planmod.phases_for", return_value=[
                {"role": "review", "independent_family": False}]):
            candidates = EX.capacity_candidates(conn, task, "review", assignment, inv, pol)
        conn.close()
        self.assertTrue(candidates)
        self.assertTrue(all(c["sub"] == "devin" for c in candidates))
        self.assertNotIn("gemini-4-neon", [c["model"] for c in candidates])


class PinVerificationTests(unittest.TestCase):
    def test_metered_frontier_pin_verifies_with_cost_evidence(self):
        variants = catalog_variants()
        governed = {"hosted_family": "claude-opus-5-6", "effort": "medium",
                    "family": "anthropic", "tier": "frontier"}
        with patch("subr.launch.providers.free_swe_models", return_value={}), \
             patch("subr.launch.providers.governed_devin_frontier_model", return_value=governed), \
             patch("subr.launch.providers.devin_catalog_variants", return_value=variants), \
             patch("subr.launch._require_devin_launch_capabilities"), \
             patch("subr.launch.devin_runtime_preflight", return_value={"compatible": True}), \
             patch("subr.launch.devin_executable", return_value="/test/bin/devin"):
            verification = launchmod.verify_model_pin("devin", "claude-opus-5-6-medium")
        self.assertTrue(verification["metered_frontier"])
        self.assertFalse(verification["verified_free"])
        self.assertEqual(verification["family"], "anthropic")
        self.assertEqual(verification["hosted_family"], "claude-opus-5-6")
        self.assertEqual(verification["max_context_tokens"], 1000000)
        self.assertEqual(verification["runtime_preflight"], {"compatible": True})

    def test_unconfigured_metered_model_fails_closed(self):
        with patch("subr.launch.providers.free_swe_models", return_value={}), \
             patch("subr.launch.providers.governed_devin_frontier_model", return_value=None), \
             patch("subr.launch._require_devin_launch_capabilities"), \
             patch("subr.launch.devin_runtime_preflight", return_value={"compatible": True}):
            with self.assertRaises(launchmod.PinVerificationError):
                launchmod.verify_model_pin("devin", "claude-opus-5-6-medium")

    def test_catalog_variant_must_match_configured_hosted_family(self):
        variants = catalog_variants()
        # catalog says the uid belongs to a different family than configured
        variants["claude-opus-5-6-medium"]["hosted_family"] = "claude-opus-5-5"
        governed = {"hosted_family": "claude-opus-5-6", "effort": "medium",
                    "family": "anthropic", "tier": "frontier"}
        with patch("subr.launch.providers.free_swe_models", return_value={}), \
             patch("subr.launch.providers.governed_devin_frontier_model", return_value=governed), \
             patch("subr.launch.providers.devin_catalog_variants", return_value=variants), \
             patch("subr.launch._require_devin_launch_capabilities"), \
             patch("subr.launch.devin_runtime_preflight", return_value={"compatible": True}):
            with self.assertRaises(launchmod.PinVerificationError):
                launchmod.verify_model_pin("devin", "claude-opus-5-6-medium")

    def test_malformed_catalog_context_fails_pin_closed(self):
        """The launcher pin boundary applies the same strict schema validation:
        a string context is unverifiable, never coerced into the pin evidence."""
        variants = catalog_variants()
        variants["claude-opus-5-6-medium"]["max_context_tokens"] = "1000000"
        governed = {"hosted_family": "claude-opus-5-6", "effort": "medium",
                    "family": "anthropic", "tier": "frontier"}
        with patch("subr.launch.providers.free_swe_models", return_value={}), \
             patch("subr.launch.providers.governed_devin_frontier_model", return_value=governed), \
             patch("subr.launch.providers.devin_catalog_variants", return_value=variants), \
             patch("subr.launch._require_devin_launch_capabilities"), \
             patch("subr.launch.devin_runtime_preflight", return_value={"compatible": True}):
            with self.assertRaises(launchmod.PinVerificationError):
                launchmod.verify_model_pin("devin", "claude-opus-5-6-medium")


def devin_catalog_metered(agent, model):
    return {"method": "fake-catalog", "agent": agent, "model": model,
            "metered_frontier": True, "verified_free": False,
            "devin_path": "/test/bin/devin"}


class TestMeteredDevinLauncherGate(unittest.TestCase):
    """Launcher admission gate for governed metered Devin frontier pins."""

    def setUp(self):
        import subprocess
        self.checkout = tempfile.mkdtemp()
        subprocess.run(["git", "init", "-q", self.checkout], check=True)
        self.evidence = tempfile.mkdtemp()
        self._sandbox_patch = patch(
            "subr.integrations.write_sandbox_available", return_value=True)
        self._sandbox_patch.start()
        self._orca_patch = patch("subr.launch.providers.orca", return_value="orca")
        self._orca_patch.start()
        self._old_db = os.environ.get("SUBR_DEVIN_DB")
        os.environ["SUBR_DEVIN_DB"] = os.path.join(self.checkout, "absent-devin.db")
        self.commands = []

    def tearDown(self):
        self._orca_patch.stop()
        self._sandbox_patch.stop()
        if self._old_db is None:
            os.environ.pop("SUBR_DEVIN_DB", None)
        else:
            os.environ["SUBR_DEVIN_DB"] = self._old_db

    def metadata(self):
        return {
            "attempt_id": "att-1",
            "artifact_path": os.path.join(self.evidence, "att-1.result.json"),
            "evidence_dir": self.evidence,
            "instructions_path": os.path.join(self.evidence, "att-1.instructions.md"),
            "pin_evidence_path": os.path.join(self.evidence, "att-1.pin.json"),
        }

    def runner(self):
        def run(cmd, **kwargs):
            self.commands.append(cmd)
            payload = {"ok": True, "result": {"terminal": {
                "handle": "term-1", "title": "subr-att-1",
                "worktreeId": "repo-test::" + self.checkout,
            }}}
            import types
            return types.SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")
        return run

    def admission(self, prompt):
        import hashlib
        return {
            "id": "adm-devin-1", "lineage_id": "adl-devin-1", "version": 1,
            "task_id": "task-1", "attempt_id": "att-1", "role": "review",
            "agent": "devin", "model": "claude-opus-5-6-medium", "family": "anthropic",
            "integration": "devin", "quota_group": providers.DEVIN_QUOTA_GROUP,
            "windows": {
                "daily": {"remaining_fraction": 0.9, "reset_ts": None},
                "weekly": {"remaining_fraction": 0.8, "reset_ts": None},
            },
            "probe_ts": 100.0,
            "cost_estimate": {
                "instruction_tokens": 100, "context_tokens": 0, "diff_tokens": 0,
                "output_reserve_tokens": 4096, "cost_class": "small",
                "quota_conversion": "unknown",
                "estimated_quota_fractions": {"daily": 0.1, "weekly": 0.02},
                "weights": {"input_token": 1.0},
            },
            "alternatives": [], "blockers": [],
            "instruction_fingerprint": hashlib.sha256(prompt.encode()).hexdigest(),
            "status": "final",
        }

    def test_metered_devin_launch_without_admission_fails_closed(self):
        with self.assertRaises(launchmod.CapacityAdmissionError):
            launchmod.orca_launcher(
                "devin", "claude-opus-5-6-medium", "inspect the diff", self.checkout,
                read_only=True, catalog_verifier=devin_catalog_metered,
                runner=self.runner(), **self.metadata())
        self.assertEqual(self.commands, [])

    def test_metered_devin_launch_with_bound_admission_launches(self):
        prompt = "inspect the diff"
        receipt = launchmod.orca_launcher(
            "devin", "claude-opus-5-6-medium", prompt, self.checkout,
            read_only=True, catalog_verifier=devin_catalog_metered,
            runner=self.runner(), capacity_admission=self.admission(prompt),
            **self.metadata())
        self.assertEqual(receipt["capacity_admission"]["id"], "adm-devin-1")
        self.assertEqual(receipt["capacity_admission"]["integration"], "devin")
        self.assertTrue(self.commands)

    def test_free_devin_launch_needs_no_admission(self):
        def free_catalog(agent, model):
            return {"method": "fake-catalog", "agent": agent, "model": model,
                    "verified_free": True, "devin_path": "/test/bin/devin"}
        receipt = launchmod.orca_launcher(
            "devin", "swe-2-1-max", "inspect the diff", self.checkout,
            read_only=True, catalog_verifier=free_catalog,
            runner=self.runner(), **self.metadata())
        self.assertIsNone(receipt["capacity_admission"])
        self.assertTrue(self.commands)


class MessageUsageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "sessions.db")
        self.db = sqlite3.connect(self.path)
        self.db.execute("CREATE TABLE sessions(id TEXT, last_activity_at INTEGER, metadata TEXT)")
        self.db.execute("CREATE TABLE message_nodes(row_id INTEGER, session_id TEXT, "
                        "node_id INTEGER, parent_node_id INTEGER, chat_message TEXT, "
                        "created_at INTEGER, metadata TEXT)")
        self.db.execute("INSERT INTO sessions VALUES (?,?,?)",
                        ("s1", int(time.time()), "{}"))
        self.db.commit()

    def add_message(self, session, message_id, metrics, role="assistant", copies=1):
        for i in range(copies):
            self.db.execute(
                "INSERT INTO message_nodes(session_id, node_id, chat_message, created_at) "
                "VALUES (?,?,?,?)",
                (session, i, json.dumps({
                    "message_id": message_id, "role": role, "content": "x",
                    "metadata": {"metrics": metrics}}), int(time.time())))
        self.db.commit()

    def probe(self, session="s1"):
        self.db.close()
        receipt = {"runtime_pin": {"method": "devin-session-db", "status": "verified",
                                   "session_id": session}}
        with patch.dict(os.environ, SUBR_DEVIN_DB=self.path):
            return terminalmod.devin_session_probe(receipt, {})

    def test_exact_dedupe_by_message_identity(self):
        self.add_message("s1", "m1", {"input_tokens": 100, "output_tokens": 10,
                                      "cache_read_tokens": 5}, copies=17)
        self.add_message("s1", "m2", {"input_tokens": 200, "output_tokens": 20,
                                      "cache_creation_tokens": 7})
        probe = self.probe()
        self.assertEqual(probe["usage"]["input_tokens"], 300)
        self.assertEqual(probe["usage"]["output_tokens"], 30)
        self.assertEqual(probe["usage"]["cache_read_tokens"], 5)
        self.assertEqual(probe["usage"]["cache_creation_tokens"], 7)

    def test_conflicting_duplicates_degrade_all_usage_evidence(self):
        self.add_message("s1", "m1", {"input_tokens": 100, "output_tokens": 10})
        self.add_message("s1", "m1", {"input_tokens": 999, "output_tokens": 10})
        probe = self.probe()
        self.assertNotIn("usage", probe)

    def test_rows_without_metrics_are_skipped_not_invented(self):
        self.db.execute(
            "INSERT INTO message_nodes(session_id, node_id, chat_message, created_at) "
            "VALUES (?,?,?,?)", ("s1", 0, json.dumps({"role": "user", "content": "hi"}), 0))
        self.db.commit()
        probe = self.probe()
        self.assertNotIn("usage", probe)

    def test_no_usage_json_column_and_no_metrics_yields_nothing(self):
        probe = self.probe()
        self.assertNotIn("usage", probe)
        self.assertIn("last_activity_at", probe)

    def test_fractional_metrics_contribute_nothing_never_truncated(self):
        """Token counters are integral: 10.9 must not silently become 10."""
        self.add_message("s1", "m1", {"input_tokens": 10.9, "output_tokens": 10})
        probe = self.probe()
        self.assertEqual(probe["usage"]["input_tokens"], 0)
        self.assertEqual(probe["usage"]["output_tokens"], 10)

    def test_nonfinite_metrics_never_crash_extraction(self):
        """1e309 is valid JSON syntax parsing to inf: malformed, contributes
        nothing, and must not raise through the extraction path."""
        raw = ('{"role": "assistant", "message_id": "m1", "content": "x",'
               ' "metadata": {"metrics": {"input_tokens": 1e309, "output_tokens": 7}}}')
        self.db.execute(
            "INSERT INTO message_nodes(session_id, node_id, chat_message, created_at) "
            "VALUES (?,?,?,?)", ("s1", 0, raw, 0))
        self.db.commit()
        probe = self.probe()
        self.assertEqual(probe["usage"]["input_tokens"], 0)
        self.assertEqual(probe["usage"]["output_tokens"], 7)

    def test_integral_float_metrics_are_accepted(self):
        self.add_message("s1", "m1", {"input_tokens": 100.0, "output_tokens": 10})
        probe = self.probe()
        self.assertEqual(probe["usage"]["input_tokens"], 100)


class ExhaustionClassificationTests(unittest.TestCase):
    def test_devin_logs_reclassify_process_exit_as_capacity_exhausted(self):
        with tempfile.TemporaryDirectory() as tmp:
            stdout_log = os.path.join(tmp, "out.log")
            with open(stdout_log, "w") as f:
                f.write("some output\nError: usage limit has been reached. Resets in 2 days\n")
            receipt = {"runtime_pin": {"stdout_log": stdout_log}}
            classification = terminalmod.devin_log_exhaustion(receipt)
        self.assertIsNotNone(classification)
        self.assertEqual(classification["class"], "usage-limit")
        self.assertIn("Resets in", classification["reset_evidence"])

    def test_generic_output_never_reclassifies(self):
        with tempfile.TemporaryDirectory() as tmp:
            stdout_log = os.path.join(tmp, "out.log")
            with open(stdout_log, "w") as f:
                f.write("the worker crashed unexpectedly\n")
            receipt = {"runtime_pin": {"stdout_log": stdout_log}}
            classification = terminalmod.devin_log_exhaustion(receipt)
        self.assertEqual(classification["class"], "generic")

    def test_missing_logs_yield_nothing(self):
        self.assertIsNone(terminalmod.devin_log_exhaustion({"runtime_pin": {}}))
        self.assertIsNone(terminalmod.devin_log_exhaustion({}))


if __name__ == "__main__":
    unittest.main()


class QuotaProbeDispatchTests(unittest.TestCase):
    def test_probe_integration_quota_dispatch(self):
        with patch("subr.capacity.probe_devin_quota",
                   return_value={"integration": "devin", "groups": {}, "models": {}}) as dp:
            evidence = CAP.probe_integration_quota("devin", timeout=3)
        self.assertEqual(evidence["integration"], "devin")
        dp.assert_called_once_with(timeout=3)
        with self.assertRaises(CAP.QuotaProbeError):
            CAP.probe_integration_quota("copilot", timeout=1)

    def test_fresh_quota_evidence_accepts_devin_and_caches(self):
        cache = CAP.QuotaProbeCache()
        evidence = {"integration": "devin", "groups": {"g": {}}, "models": {}, "probe_ts": 100.0}
        calls = []

        def probe(timeout=10):
            calls.append(timeout)
            return evidence

        pol = {"quota_freshness_seconds": 30, "probe_timeout_seconds": 10}
        first = CAP.fresh_quota_evidence("devin", cache, pol, probe, now=100.0)
        second = CAP.fresh_quota_evidence("devin", cache, pol, probe, now=120.0)
        self.assertEqual(first["integration"], "devin")
        self.assertEqual(len(calls), 1, "fresh cache hit must not re-probe")

    def test_devin_probe_wraps_evidence_errors(self):
        def raising(timeout=10):
            raise providers.QuotaEvidenceError("malformed")
        with self.assertRaises(CAP.QuotaProbeError):
            CAP.probe_devin_quota(timeout=1, probe_fn=raising)

    def test_wrong_integration_evidence_rejected(self):
        cache = CAP.QuotaProbeCache()
        evidence = {"integration": "antigravity", "groups": {}, "models": {}}
        with self.assertRaises(CAP.QuotaProbeError):
            CAP.fresh_quota_evidence("devin", cache, {}, lambda timeout=10: evidence, now=1.0)


class InventoryPinTests(unittest.TestCase):
    def test_metered_frontier_pin_accepted_with_quota_binding(self):
        inv = [{"sub": "devin", "model": "claude-opus-5-6-medium", "source": "subscription",
                "metered_frontier": True, "family": "anthropic", "frontier_fraction": 0.8}]
        pin, problem = EX.inventory_pin("devin", "claude-opus-5-6-medium", inv)
        self.assertIsNone(problem)
        self.assertTrue(pin["metered_frontier"])
        self.assertEqual(pin["family"], "anthropic")

    def test_metered_frontier_pin_without_binding_fails_closed(self):
        inv = [{"sub": "devin", "model": "claude-opus-5-6-medium", "source": "subscription",
                "metered_frontier": True, "family": "anthropic", "frontier_fraction": None,
                "capacity_unmapped": True}]
        pin, problem = EX.inventory_pin("devin", "claude-opus-5-6-medium", inv)
        self.assertIsNone(pin)
        self.assertIn("quota", problem)

    def test_unverified_devin_pin_still_fails_closed(self):
        inv = [{"sub": "devin", "model": "whatever", "source": "subscription",
                "family": "anthropic"}]
        pin, problem = EX.inventory_pin("devin", "whatever", inv)
        self.assertIsNone(pin)
        self.assertIn("neither", problem)

    def test_free_swe_pin_still_accepted(self):
        inv = [{"sub": "devin", "model": "swe-2-1-max", "source": "swe",
                "verified_free": True, "family": "swe"}]
        pin, problem = EX.inventory_pin("devin", "swe-2-1-max", inv)
        self.assertIsNone(problem)
        self.assertFalse(pin["metered_frontier"])


class StoreOverlayTests(unittest.TestCase):
    def test_config_overlay_merges_machine_local_enablement(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = os.path.join(tmp, "base.json")
            with open(base, "w") as f:
                json.dump({"subscriptions": {"devin": {
                    "enabled": True, "windows": {},
                    "metered_frontier": {"enabled": False, "efforts": ["medium"],
                                         "families": {"x": {"family": "anthropic",
                                                            "tier": "frontier"}}},
                }}}, f)
            state = os.path.join(tmp, "state")
            os.makedirs(state)
            with open(os.path.join(state, "limits.json"), "w") as f:
                json.dump({"config_overlay": {"subscriptions": {"devin": {
                    "metered_frontier": {"enabled": True}}}}}, f)
            with patch.dict(os.environ, SUBR_CONFIG_PATH=base, SUBR_HOME=state):
                cfg = store.load_config()
        self.assertTrue(cfg["subscriptions"]["devin"]["metered_frontier"]["enabled"])
        # non-overlaid template shape is preserved
        self.assertEqual(cfg["subscriptions"]["devin"]["metered_frontier"]["efforts"], ["medium"])

    def test_overlay_cannot_invent_top_level_sections(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = os.path.join(tmp, "base.json")
            with open(base, "w") as f:
                json.dump({"subscriptions": {}}, f)
            state = os.path.join(tmp, "state")
            os.makedirs(state)
            with open(os.path.join(state, "limits.json"), "w") as f:
                json.dump({"config_overlay": {"invented_section": {"x": 1}}}, f)
            with patch.dict(os.environ, SUBR_CONFIG_PATH=base, SUBR_HOME=state):
                cfg = store.load_config()
        self.assertNotIn("invented_section", cfg)


class LegacyRouteExclusionTests(unittest.TestCase):
    """The advisory single-model router never probes self-serve quota, so
    governed metered frontier variants must not appear there at all — manual
    ACU windows do not bind them."""

    def cfg_with_metered(self, free_swe=False):
        models = {
            "claude-opus-5-6-medium": {
                "capabilities": ["coding", "reasoning", "long-context", "vision"],
                "preference": 99, "metered_frontier": True,
                "family": "anthropic", "tier": "frontier", "level": "medium",
                "cost_tier": "High cost", "max_context_tokens": 1000000,
            },
        }
        if free_swe:
            models["swe-2-1-max"] = {
                "capabilities": ["coding", "reasoning", "long-context"],
                "preference": 0, "family": "swe-2-1", "level": "max",
                "cost_tier": "Free", "max_context_tokens": 262144,
            }
        return {
            "local": {"enabled": False},
            "subscriptions": {"devin": {
                "enabled": True,
                "windows": {"monthly": {"type": "monthly", "limit": 250}},
                "snapshot": [],
                "models": models,
            }},
        }

    def test_metered_frontier_never_selected_or_alternative(self):
        # vision task: the metered model is the only capability match and manual
        # windows have full headroom — it still must not appear anywhere.
        r = routermod.route(self.cfg_with_metered(),
                            task="inspect the screenshot and fix the layout", now=100000.0)
        self.assertNotEqual(r.get("model"), "claude-opus-5-6-medium")
        self.assertFalse(any(a.get("model") == "claude-opus-5-6-medium"
                             for a in r.get("alternatives", [])))

    def test_free_swe_still_routes_while_metered_excluded(self):
        r = routermod.route(self.cfg_with_metered(free_swe=True),
                            task="write code", now=100000.0)
        self.assertEqual((r.get("sub"), r.get("model")), ("devin", "swe-2-1-max"))
        self.assertFalse(any(a.get("model") == "claude-opus-5-6-medium"
                             for a in r.get("alternatives", [])))


class SubscriptionFallbackExclusionTests(unittest.TestCase):
    def entry(self, **kw):
        base = {"sub": "devin", "model": "claude-opus-5-6-medium", "tier": "frontier",
                "source": "subscription", "capabilities": ["coding", "reasoning"],
                "max_context_tokens": 1000000, "family": "anthropic",
                "metered_frontier": True, "manual_evidence": False, "exhausted": False,
                "frontier_fraction": 0.8}
        base.update(kw)
        return base

    def test_unmapped_metered_never_fallback(self):
        entries = [self.entry(frontier_fraction=None, capacity_unmapped=True,
                              capacity_blocker="probe unavailable")]
        chosen, _ = planmod.select_subscription_fallback(entries, "implement", {"coding"})
        self.assertIsNone(chosen)

    def test_none_fraction_metered_never_fallback(self):
        entries = [self.entry(frontier_fraction=None)]
        chosen, _ = planmod.select_subscription_fallback(entries, "implement", {"coding"})
        self.assertIsNone(chosen)

    def test_bound_metered_remains_eligible_fallback(self):
        entries = [self.entry()]
        chosen, problem = planmod.select_subscription_fallback(entries, "implement", {"coding"})
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen["model"], "claude-opus-5-6-medium")


class WeightedUsageCacheTests(unittest.TestCase):
    def test_cache_creation_counts_as_input(self):
        units = CAP.weighted_usage_units(
            {"input_tokens": 100, "cache_creation_tokens": 500, "output_tokens": 20},
            {"input_token": 1.0, "output_token": 1.0})
        self.assertEqual(units, 620.0)

    def test_cache_read_is_a_separate_weighted_category(self):
        counters = {"input_tokens": 100, "cache_creation_tokens": 500,
                    "cache_read_tokens": 50, "output_tokens": 20}
        weights = {"input_token": 1.0, "output_token": 1.0}
        # default: conservatively input-weighted
        self.assertEqual(CAP.weighted_usage_units(counters, weights), 670.0)
        # operator-configured cache-read weight applies separately
        self.assertEqual(CAP.weighted_usage_units(
            counters, dict(weights, cache_read_token=0.1)), 625.0)

    def test_thinking_counts_as_output(self):
        units = CAP.weighted_usage_units(
            {"output_tokens": 20, "thinking_tokens": 30}, {})
        self.assertEqual(units, 50.0)
