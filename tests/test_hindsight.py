"""Workstream 4: optional Hindsight integration — verification-gated opt-in
adapter, candidate-ID recall resolved against canonical rows, idempotent
publication after local commit, and outage degradation.

Spec scenarios under test: verification of local inference/embeddings/data
boundaries before enablement (4.1), separate banks per scope never widened by
tags, foreign results and stale versions and duplicate retries (4.2), outage
degradation during recall and publication with local continuation (4.3), and
zero memory writes during preview/planning.

No test ever touches a live service: the HindsightClient seam is faked
wholesale, in the same spirit as the no-live-workers invariant.
"""
import io
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)

from subr import cli
from subr import hindsight as HS
from subr import memory as MEM
from subr import taskstore as TS


class FakeHindsightClient:
    """The recording, programmable fake for the client seam. Every method
    records its call; failure modes are injected per operation. `docs` models
    the service's document store so publication and cleanup are observable."""

    def __init__(self):
        self.calls = []
        self.docs = {}          # (bank, document_id) -> {"content":..., "metadata":...}
        self.recall_results = {}  # bank -> list of result dicts, or exception instance
        self.fail_health = None   # exception to raise from health()
        self.fail_retain = None
        self.fail_recall = None
        self.fail_delete = None

    def _maybe_fail(self, exc):
        if exc is not None:
            raise exc

    def health(self):
        self.calls.append(("health",))
        self._maybe_fail(self.fail_health)
        return {"status": "healthy", "database": "connected"}

    def retain(self, bank, content, document_id, metadata=None, timestamp=None):
        self.calls.append(("retain", bank, document_id))
        self._maybe_fail(self.fail_retain)
        self.docs[(bank, document_id)] = {"content": content, "metadata": metadata or {}}
        return {"success": True, "bank_id": bank, "items_count": 1, "async": False}

    def recall(self, bank, query, max_tokens=4096):
        self.calls.append(("recall", bank, query))
        self._maybe_fail(self.fail_recall)
        scripted = self.recall_results.get(bank, [])
        if isinstance(scripted, Exception):
            raise scripted
        return scripted

    def delete_document(self, bank, document_id):
        self.calls.append(("delete", bank, document_id))
        self._maybe_fail(self.fail_delete)
        if (bank, document_id) not in self.docs:
            raise HS.HindsightError("http", "DELETE: status 404", status=404)
        del self.docs[(bank, document_id)]
        return {"deleted": True}

    def writes(self):
        """Write-shaped calls — the zero-writes invariant is asserted against
        exactly this partition."""
        return [c for c in self.calls if c[0] in ("retain", "delete")]


def cfg_dict(enabled=True, provider="ollama", **over):
    hcfg = {"enabled": enabled, "llm_provider": provider}
    hcfg.update(over)
    return {"orchestration": {"hindsight": hcfg}}


class HindsightCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._old = os.environ.get("SUBR_HOME")
        os.environ["SUBR_HOME"] = self.tmp
        self.db = TS.connect()
        self.checkout = tempfile.mkdtemp()
        self.repo = TS.resolve_repo(self.db, self.checkout)
        self.fake = FakeHindsightClient()

    def tearDown(self):
        self.db.close()
        if self._old is None:
            os.environ.pop("SUBR_HOME", None)
        else:
            os.environ["SUBR_HOME"] = self._old

    def adapter(self, client=None, **over):
        return HS.adapter_from_policy(
            {"hindsight": cfg_dict(**over)["orchestration"]["hindsight"]},
            client=client if client is not None else self.fake)

    def lesson(self, content, scope="repository", key=None, evidence="attempt:ev-1", **kw):
        return MEM.record_lesson(
            self.db, scope, key if key is not None else {
                "repository": self.repo, "global": "global"}.get(scope, self.repo),
            "fix", content, evidence_ref=evidence, actor="test", rationale="test", **kw)

    def repo_bank(self, repo=None):
        return HS.bank_for_scope("repository", repo or self.repo)


# --- 4.1: verification before enabling -----------------------------------------


class TestConfigBoundary(HindsightCase):
    def test_disabled_by_default(self):
        self.assertIsNone(HS.load_hindsight_config({}))
        self.assertIsNone(HS.load_hindsight_config({"orchestration": {}}))
        self.assertIsNone(HS.adapter_from_policy({}))
        self.assertIsNone(HS.adapter_from_policy({"hindsight": {"enabled": False}}),
                          "the opt-in is exact: anything but explicit enablement is off")

    def test_public_endpoint_refused(self):
        for url in ("https://api.hindsight.ai", "http://8.8.8.8:8888",
                    "http://hindsight.example.com"):
            problems = HS.validate_config({
                "base_url": url, "timeout_seconds": 5,
                "llm_provider": "ollama", "embeddings_provider": "local"})
            self.assertTrue(any("local service" in p for p in problems),
                            f"{url} must be refused at the data boundary, got {problems}")
            self.assertIsNone(self.adapter(base_url=url),
                              "an invalid declaration never activates")

    def test_remote_provider_refused(self):
        for provider in ("openai", "anthropic", "", "mycorp.custom:Provider"):
            problems = HS.validate_config({
                "base_url": "http://127.0.0.1:8888", "timeout_seconds": 5,
                "llm_provider": provider, "embeddings_provider": "local"})
            self.assertTrue(problems, f"provider {provider!r} must be refused")
        for provider in ("ollama", "lmstudio", "llamacpp", "none"):
            problems = HS.validate_config({
                "base_url": "http://127.0.0.1:8888", "timeout_seconds": 5,
                "llm_provider": provider, "embeddings_provider": "local"})
            self.assertEqual(problems, [], f"local provider {provider!r} must pass")

    def test_private_network_accepted_loopback_preferred(self):
        for host in ("127.0.0.1", "localhost", "10.0.0.5", "192.168.1.10", "172.16.0.2", "::1"):
            self.assertTrue(HS._host_is_local(host), f"{host} is inside the operator boundary")
        for host in ("172.15.0.1", "172.32.0.1", "11.0.0.1", "example.com", ""):
            self.assertFalse(HS._host_is_local(host), f"{host} must be refused")

    def test_timeout_bounded(self):
        for bad in (0, 0.5, 31, 120, "5", None):
            problems = HS.validate_config({
                "base_url": "http://127.0.0.1:8888", "timeout_seconds": bad,
                "llm_provider": "ollama", "embeddings_provider": "local"})
            self.assertTrue(any("bounded" in p for p in problems),
                            f"timeout {bad!r} must be refused — calls are bounded")


    def test_client_timeout_is_the_configured_bound(self):
        client = HS.HindsightClient("http://127.0.0.1:8888", 7)
        self.assertEqual(client.timeout, 7, "every call is bounded by the configured timeout")
        adapter = HS.adapter_from_policy({"hindsight": {
            "enabled": True, "llm_provider": "ollama", "timeout_seconds": 3}})
        self.assertEqual(adapter.client.timeout, 3,
                         "the configured bound reaches the transport, not just the validation")


class TestVerificationGate(HindsightCase):
    def test_report_covers_every_boundary_check(self):
        report = HS.verification_report(cfg_dict(), client=self.fake)
        names = [c["name"] for c in report["checks"]]
        for expected in ("configured", "data-boundary", "service-reachable",
                         "bank-isolation", "inference-attestation"):
            self.assertIn(expected, names)
        self.assertTrue(report["ok"], "valid config plus reachable fake verifies clean")

    def test_unreachable_service_fails_the_gate(self):
        self.fake.fail_health = HS.HindsightError("connection", "refused")
        report = HS.verification_report(cfg_dict(), client=self.fake)
        self.assertFalse(report["ok"])
        reach = [c for c in report["checks"] if c["name"] == "service-reachable"][0]
        self.assertFalse(reach["ok"])
        self.assertIn("refused", reach["detail"])

    def test_attestation_is_named_as_attestation(self):
        # honesty check: the service never discloses its provider, so the gate
        # must present the declaration as the operator's attestation — never
        # as independently verified fact
        report = HS.verification_report(cfg_dict(), client=self.fake)
        att = [c for c in report["checks"] if c["name"] == "inference-attestation"][0]
        self.assertIn("attestation", att["detail"])
        self.assertIn("never discloses", att["detail"])


class TestBankProvisioning(HindsightCase):
    def test_banks_are_separate_per_scope_instance(self):
        other_checkout = tempfile.mkdtemp()
        other_repo = TS.resolve_repo(self.db, other_checkout)
        banks = {
            HS.bank_for_scope("repository", self.repo),
            HS.bank_for_scope("repository", other_repo),
            HS.bank_for_scope("workspace", "ws-1"),
            HS.bank_for_scope("workspace", "ws-2"),
            HS.bank_for_scope("global", "global"),
        }
        self.assertEqual(len(banks), 5,
                         "every scope instance is an isolated bank — isolation is structural")

    def test_bank_naming_is_deterministic(self):
        self.assertEqual(HS.bank_for_scope("repository", self.repo),
                         HS.bank_for_scope("repository", self.repo),
                         "idempotent publication and cleanup stand on stable naming")

    def test_task_scope_has_no_bank(self):
        with self.assertRaises(HS.HindsightError):
            HS.bank_for_scope("task", "task-1")
        with self.assertRaises(HS.HindsightError):
            HS.bank_for_scope("bogus", "x")


# --- 4.2: idempotent publication after local commit ----------------------------


class TestPublication(HindsightCase):
    def test_publish_uses_lesson_id_as_document_id(self):
        lid = self.lesson("publication probe content zqpubone")
        adapter = self.adapter()
        report = HS.reconcile_publications(self.db, adapter)
        self.assertIn(lid, report["published"])
        retains = [c for c in self.fake.calls if c[0] == "retain"]
        self.assertEqual(len(retains), 1)
        self.assertEqual(retains[0][2], lid,
                         "the document id IS the lesson id — that is the idempotency primitive")
        self.assertEqual(retains[0][1], self.repo_bank(),
                         "repository lessons publish to their repository bank only")

    def test_second_pass_is_a_clean_noop(self):
        lid = self.lesson("idempotency probe zqpubtwo")
        adapter = self.adapter()
        HS.reconcile_publications(self.db, adapter)
        self.fake.calls.clear()
        report = HS.reconcile_publications(self.db, adapter)
        self.assertEqual(self.fake.writes(), [],
                         "an in-sync mirror owes nothing — reconciliation must not rewrite")
        self.assertEqual(report["published"], [])
        self.assertEqual(report["republished"], [])

    def test_publication_failure_keeps_local_evidence_and_retries_same_id(self):
        # the spec scenario exactly: publication fails after verification —
        # local evidence and completion remain committed, and the retry uses
        # the same lesson id
        lid = self.lesson("failure probe zqpubthree", evidence="attempt:evidence-committed")
        adapter = self.adapter()
        self.fake.fail_retain = HS.HindsightError("timeout", "service slow")
        report = HS.reconcile_publications(self.db, adapter)
        self.assertIn(lid, report["failed"])
        row = self.db.execute("SELECT status, evidence_ref FROM lessons WHERE id=?", (lid,)).fetchone()
        self.assertEqual(row["status"], "active",
                         "publication failure never uncommits the local lesson")
        self.assertEqual(row["evidence_ref"], "attempt:evidence-committed")
        pub = self.db.execute(
            "SELECT state FROM remote_publications WHERE lesson_id=?", (lid,)).fetchone()
        self.assertEqual(pub["state"], "failed", "the failure is recorded for retry")
        # the outage clears; retry publishes the same lesson id
        self.fake.fail_retain = None
        self.fake.calls.clear()
        report2 = HS.reconcile_publications(self.db, adapter)
        self.assertIn(lid, report2["republished"] + report2["published"])
        retains = [c for c in self.fake.calls if c[0] == "retain"]
        self.assertEqual(len(retains), 1)
        self.assertEqual(retains[0][2], lid, "the retry uses the same lesson id — spec exact")
        pub2 = self.db.execute(
            "SELECT state FROM remote_publications WHERE lesson_id=?", (lid,)).fetchone()
        self.assertEqual(pub2["state"], "published")

    def test_stale_version_republishes(self):
        lid = self.lesson("stale version probe zqpubfour")
        MEM.associate_workspace(self.db, self.repo, "stale-ws", actor="t", rationale="t")
        adapter = self.adapter()
        HS.reconcile_publications(self.db, adapter)
        pub = self.db.execute(
            "SELECT published_version FROM remote_publications WHERE lesson_id=?", (lid,)).fetchone()
        self.assertEqual(pub["published_version"], 1, "fixture premise: v1 mirrored")
        # promotion bumps the canonical version — the mirror must follow
        prop = MEM.propose_promotion(self.db, lid, "workspace", actor="t", rationale="widen")
        MEM.decide_promotion(self.db, prop["promotion_id"], True, actor="t", rationale="yes")
        newv = self.db.execute("SELECT version FROM lessons WHERE id=?", (lid,)).fetchone()["version"]
        self.assertGreater(newv, 1, "fixture premise: promotion bumped the version")
        self.fake.calls.clear()
        report = HS.reconcile_publications(self.db, adapter)
        self.assertIn(lid, report["republished"],
                      "a stale mirrored version re-publishes — the mirror is derived, never trusted")
        retains = [c for c in self.fake.calls if c[0] == "retain"]
        self.assertEqual(retains[0][2], lid)

    def test_promotion_rebanks_and_cleans_the_old_copy(self):
        lid = self.lesson("rebank probe zqpubfive")
        MEM.associate_workspace(self.db, self.repo, "rebank-ws", actor="t", rationale="t")
        adapter = self.adapter()
        HS.reconcile_publications(self.db, adapter)
        ws = MEM.resolve_workspace(self.db, self.repo)
        ws_bank = HS.bank_for_scope("workspace", ws["id"])
        self.assertIn((self.repo_bank(), lid), self.fake.docs)
        self.assertNotIn((ws_bank, lid), self.fake.docs)
        prop = MEM.propose_promotion(self.db, lid, "workspace", actor="t", rationale="widen")
        MEM.decide_promotion(self.db, prop["promotion_id"], True, actor="t", rationale="yes")
        HS.reconcile_publications(self.db, adapter)
        self.assertIn((ws_bank, lid), self.fake.docs,
                      "the widened scope carries the mirror with it")
        self.assertNotIn((self.repo_bank(), lid), self.fake.docs,
                         "scope is never widened by a leftover copy — the old bank is cleaned")

    def test_candidate_and_task_lessons_are_never_published(self):
        cand = MEM.record_lesson(
            self.db, "repository", self.repo, "fix", "unverified draft zqpubsix",
            evidence_ref=None, actor="test", rationale="test")
        status = self.db.execute("SELECT status FROM lessons WHERE id=?", (cand,)).fetchone()["status"]
        self.assertEqual(status, "candidate", "fixture premise: evidenceless lessons are candidates")
        adapter = self.adapter()
        HS.reconcile_publications(self.db, adapter)
        self.assertEqual(self.fake.writes(), [],
                         "unverified knowledge never reaches a durable remote index — "
                         "the mirror matches recall eligibility exactly")

    def test_withdrawal_cleans_remote_copies_everywhere_reached(self):
        lid = self.lesson("withdrawal probe zqpubseven")
        MEM.associate_workspace(self.db, self.repo, "wd-ws", actor="t", rationale="t")
        adapter = self.adapter()
        HS.reconcile_publications(self.db, adapter)
        prop = MEM.propose_promotion(self.db, lid, "workspace", actor="t", rationale="widen")
        MEM.decide_promotion(self.db, prop["promotion_id"], True, actor="t", rationale="yes")
        HS.reconcile_publications(self.db, adapter)
        ws = MEM.resolve_workspace(self.db, self.repo)
        ws_bank = HS.bank_for_scope("workspace", ws["id"])
        self.assertIn((ws_bank, lid), self.fake.docs, "fixture premise: mirrored at workspace")
        MEM.withdraw_lesson(self.db, lid, actor="t", rationale="wrong lesson")
        self.fake.calls.clear()
        report = HS.reconcile_publications(self.db, adapter)
        self.assertIn(lid, report["cleaned"])
        self.assertNotIn((ws_bank, lid), self.fake.docs,
                         "withdrawal propagates to the remote copy — locally first, then remote")
        pub = self.db.execute(
            "SELECT state FROM remote_publications WHERE lesson_id=?", (lid,)).fetchone()
        self.assertEqual(pub["state"], "withdrawn", "the cleanup is recorded as terminal")

    def test_withdrawal_cleanup_survives_delete_failure_and_retries(self):
        lid = self.lesson("cleanup retry probe zqpub eight")
        adapter = self.adapter()
        HS.reconcile_publications(self.db, adapter)
        MEM.withdraw_lesson(self.db, lid, actor="t", rationale="retract")
        self.fake.fail_delete = HS.HindsightError("connection", "service down")
        report = HS.reconcile_publications(self.db, adapter)
        self.assertIn(lid, report["failed"], "the failed cleanup is reported, not hidden")
        pub = self.db.execute(
            "SELECT state, detail FROM remote_publications WHERE lesson_id=?", (lid,)).fetchone()
        self.assertNotEqual(pub["state"], "withdrawn",
                            "incomplete cleanup never claims completion")
        self.assertIn("cleanup_error", pub["detail"] or "")
        # service recovers — the retry finishes the cleanup
        self.fake.fail_delete = None
        report2 = HS.reconcile_publications(self.db, adapter)
        self.assertIn(lid, report2["cleaned"])
        self.assertNotIn((self.repo_bank(), lid), self.fake.docs)

    def test_unreachable_service_skips_the_whole_pass(self):
        self.lesson("skip probe zqpubnine")
        adapter = self.adapter()
        self.fake.fail_health = HS.HindsightError("connection", "refused")
        report = HS.reconcile_publications(self.db, adapter)
        self.assertTrue(report["skipped"])
        self.assertEqual(self.fake.writes(), [])
        self.assertIn("unreachable", report["detail"])


# --- 4.2: candidate-ID recall resolved against local rows ----------------------


class TestRemoteRecall(HindsightCase):
    def test_candidates_resolve_through_the_verification_gate(self):
        lid = self.lesson("remote recall probe zqrone", evidence="attempt:ev-real")
        adapter = self.adapter()
        self.fake.recall_results[self.repo_bank()] = [
            {"id": "fact-1", "text": "extracted fact", "document_id": lid}]
        recall = MEM.recall_lessons(self.db, self.repo, "zqrone probe", hindsight=adapter)
        self.assertEqual(recall["source"], "hindsight")
        self.assertEqual([s["id"] for s in recall["selected"]], [lid],
                         "the candidate resolved against its canonical row and recalled")

    def test_foreign_results_are_excluded_with_evidence(self):
        lid = self.lesson("real lesson zqrtwo")
        adapter = self.adapter()
        self.fake.recall_results[self.repo_bank()] = [
            {"id": "f1", "text": "foreign", "document_id": "les-no-such-row"},
            {"id": "f2", "text": "real", "document_id": lid}]
        recall = MEM.recall_lessons(self.db, self.repo, "zqrtwo lesson", hindsight=adapter)
        foreign = [e for e in recall.get("excluded", []) if e["id"] == "les-no-such-row"]
        self.assertTrue(foreign, "a result with no canonical row is rejected, never trusted")
        self.assertIn("foreign", foreign[0]["reason"])
        self.assertEqual([s["id"] for s in recall["selected"]], [lid],
                         "the valid candidate alongside it still recalls")

    def test_withdrawn_lesson_excluded_even_when_remote_returns_it(self):
        # verification-first: the remote index is a derived copy that is never
        # consulted for truth — a stale hit is filtered, exactly like FTS drift
        lid = self.lesson("doomed lesson zqrthree")
        MEM.withdraw_lesson(self.db, lid, actor="t", rationale="wrong")
        adapter = self.adapter()
        self.fake.recall_results[self.repo_bank()] = [
            {"id": "f1", "text": "stale", "document_id": lid}]
        recall = MEM.recall_lessons(self.db, self.repo, "zqrthree lesson", hindsight=adapter)
        self.assertEqual(recall["selected"], [])
        reasons = [e["reason"] for e in recall.get("excluded", []) if e["id"] == lid]
        self.assertTrue(any("withdrawn" in r for r in reasons),
                        "withdrawal excludes even when the index returns the id — spec exact")

    def test_invalid_response_degrades_to_local_chain(self):
        self.lesson("local fallback content zqrfour")
        adapter = self.adapter()
        for malformed in (
                "not-a-list",  # non-list results — the client seam itself rejects
                [{"id": "f1", "text": "no document linkage"}],  # unresolvable noise, skipped
        ):
            self.fake.recall_results[self.repo_bank()] = malformed
            recall = MEM.recall_lessons(self.db, self.repo, "zqrfour fallback", hindsight=adapter)
            if malformed == "not-a-list":
                self.assertEqual(recall["source"], "fts5",
                                 "an invalid response degrades recall — spec exact")
                self.assertIn("degraded", recall)
            # either way nothing crashes and nothing foreign is trusted
        # entries that are not even objects are invalid wire shape — degrade
        self.fake.recall_results[self.repo_bank()] = ["bare-string"]
        recall = MEM.recall_lessons(self.db, self.repo, "zqrfour fallback", hindsight=adapter)
        self.assertEqual(recall["source"], "fts5")
        self.assertIn("degraded", recall)

    def test_relevance_position_drives_ranking_order(self):
        older = self.lesson("older higher-ranked content zqrfive", evidence="attempt:ev-a")
        time.sleep(0.01)  # distinct timestamps — recency must oppose the expected order
        newer = self.lesson("newer lower-ranked content zqrfive", evidence="attempt:ev-b")
        adapter = self.adapter()
        # the service ranks the OLDER lesson first — position is the relevance
        # signal, and this fixture discriminates only because recency actively
        # opposes the expected order: if position were ignored, recency would
        # invert the result and the test would fail
        self.fake.recall_results[self.repo_bank()] = [
            {"id": "f1", "text": "x", "document_id": older},
            {"id": "f2", "text": "y", "document_id": newer}]
        recall = MEM.recall_lessons(self.db, self.repo, "zqrfive content", hindsight=adapter)
        ids = [s["id"] for s in recall["selected"]]
        self.assertEqual(ids, [older, newer],
                         "the service's rank ordering is the relevance axis — it outranks "
                         "even recency in the spec ordering when positions differ")

    def test_results_without_document_linkage_never_recall(self):
        self.lesson("decoy content zqrsix")
        adapter = self.adapter()
        self.fake.recall_results[self.repo_bank()] = [
            {"id": "f1", "text": "no document_id at all"}]
        recall = MEM.recall_lessons(self.db, self.repo, "zqrsix decoy", hindsight=adapter)
        self.assertEqual(recall["selected"], [],
                         "facts without document linkage cannot resolve — empty, never padded")

    def test_cross_workspace_isolation_through_remote_banks(self):
        # two repos in different workspaces: neither reaches the other's
        # lessons through Hindsight — banks are queried strictly within the
        # applicable boundary
        other_checkout = tempfile.mkdtemp()
        other_repo = TS.resolve_repo(self.db, other_checkout)
        MEM.associate_workspace(self.db, self.repo, "iso-ws-a", actor="t", rationale="t")
        MEM.associate_workspace(self.db, other_repo, "iso-ws-b", actor="t", rationale="t")
        foreign = MEM.record_lesson(
            self.db, "repository", other_repo, "fix", "foreign workspace secret sauce zqrseven",
            evidence_ref="attempt:foreign", actor="t", rationale="t")
        adapter = self.adapter()
        # the foreign bank DOES carry the lesson — the boundary test is whether
        # recall for THIS repo ever queries it or admits it
        self.fake.recall_results[HS.bank_for_scope("repository", other_repo)] = [
            {"id": "f1", "text": "x", "document_id": foreign}]
        recall = MEM.recall_lessons(self.db, self.repo, "zqrseven secret sauce", hindsight=adapter)
        queried_banks = [c[1] for c in self.fake.calls if c[0] == "recall"]
        self.assertNotIn(HS.bank_for_scope("repository", other_repo), queried_banks,
                         "the foreign bank is never even queried — structural isolation")
        self.assertEqual(recall["selected"], [])
        # and even if a foreign id arrived anyway, verification excludes it
        self.fake.calls.clear()
        self.fake.recall_results[self.repo_bank()] = [
            {"id": "f1", "text": "x", "document_id": foreign}]
        recall2 = MEM.recall_lessons(self.db, self.repo, "zqrseven secret sauce", hindsight=adapter)
        self.assertEqual(recall2["selected"], [],
                         "verification-first holds even against impossible bank leakage")

    def test_workspace_lessons_recall_through_their_workspace_bank(self):
        MEM.associate_workspace(self.db, self.repo, "positive-ws", actor="t", rationale="t")
        ws = MEM.resolve_workspace(self.db, self.repo)
        lid = MEM.record_lesson(
            self.db, "workspace", ws["id"], "fix", "workspace wisdom zqwsone",
            evidence_ref="attempt:ws-ev", actor="t", rationale="t")
        adapter = self.adapter()
        ws_bank = HS.bank_for_scope("workspace", ws["id"])
        self.fake.recall_results[ws_bank] = [
            {"id": "f1", "text": "x", "document_id": lid}]
        recall = MEM.recall_lessons(self.db, self.repo, "zqwsone wisdom", hindsight=adapter)
        self.assertEqual([s["id"] for s in recall["selected"]], [lid],
                         "workspace lessons recall through their own bank — scope widening "
                         "is the operator's recorded decision, and the mirror honors it")
        queried = [c[1] for c in self.fake.calls if c[0] == "recall"]
        self.assertIn(ws_bank, queried)
        self.assertIn(self.repo_bank(), queried,
                      "every applicable durable bank is queried — repo, workspace, global")

    def test_same_candidate_in_two_banks_dedupes_to_one_resolution(self):
        # a document id surfacing in two banks — possible when a re-banking
        # cleanup lagged — must resolve exactly once: duplicates never consume
        # the candidate window twice, mirroring the ws3 in-stream dedupe rule
        lid = self.lesson("dedupe probe zqmerge")
        adapter = self.adapter()
        global_bank = HS.bank_for_scope("global", "global")
        self.fake.recall_results[self.repo_bank()] = [
            {"id": "f1", "text": "x", "document_id": lid}]
        self.fake.recall_results[global_bank] = [
            {"id": "f2", "text": "y", "document_id": lid}]
        recall = MEM.recall_lessons(self.db, self.repo, "zqmerge probe", hindsight=adapter)
        ids = [s["id"] for s in recall["selected"]]
        self.assertEqual(ids.count(lid), 1,
                         "the same canonical lesson is one candidate no matter how "
                         "many banks surface it")
        # premise: both banks really were queried with the duplicate present
        self.assertIn(global_bank, [c[1] for c in self.fake.calls if c[0] == "recall"])

    def test_empty_bank_404_is_empty_memory_not_an_outage(self):
        self.fake.recall_results[self.repo_bank()] = HS.HindsightError(
            "http", "recall: status 404", status=404)
        adapter = self.adapter()
        recall = MEM.recall_lessons(self.db, self.repo, "zqeight anything", hindsight=adapter)
        self.assertEqual(recall["source"], "hindsight",
                         "a never-written bank is empty memory — the service answered, it is up")
        self.assertNotIn("degraded", recall)
        self.assertEqual(recall["selected"], [])


# --- 4.3: outage simulation -----------------------------------------------------


class TestOutageDegradation(HindsightCase):
    def test_recall_timeout_degrades_and_continues_locally(self):
        # the spec scenario: service times out — degraded recall is reported,
        # the brief builds locally, execution continues
        lid = self.lesson("outage probe zqoutone")
        adapter = self.adapter()
        self.fake.fail_recall = HS.HindsightError("timeout", "timed out")
        recall = MEM.recall_lessons(self.db, self.repo, "zqoutone probe", hindsight=adapter)
        self.assertIn("degraded", recall, "the outage is reported, never silently absorbed")
        self.assertIn("timeout", recall["degraded"]["error"])
        self.assertEqual(recall["source"], "fts5",
                         "degradation falls back to the local chain — recall degrades, never dies")
        self.assertEqual([s["id"] for s in recall["selected"]], [lid],
                         "the local chain still serves the lesson — continuation per spec")

    def test_health_failure_degrades_before_any_recall_call(self):
        adapter = self.adapter()
        self.fake.fail_health = HS.HindsightError("connection", "refused")
        recall = MEM.recall_lessons(self.db, self.repo, "zqouttwo probe", hindsight=adapter)
        self.assertIn("degraded", recall)
        recall_calls = [c for c in self.fake.calls if c[0] == "recall"]
        self.assertEqual(recall_calls, [],
                         "an unreachable service is never even queried — bounded futility")

    def test_publication_outage_preserves_all_local_state(self):
        lid = self.lesson("pub outage probe zqoutthree", evidence="attempt:still-committed")
        adapter = self.adapter()
        self.fake.fail_health = HS.HindsightError("connection", "refused")
        report = HS.reconcile_publications(self.db, adapter)
        self.assertTrue(report["skipped"])
        row = self.db.execute("SELECT status FROM lessons WHERE id=?", (lid,)).fetchone()
        self.assertEqual(row["status"], "active",
                         "local memory is completely unaffected by remote trouble")
        # and recovery converges without any operator intervention
        self.fake.fail_health = None
        report2 = HS.reconcile_publications(self.db, adapter)
        self.assertIn(lid, report2["published"])

    def test_zero_remote_calls_when_adapter_disabled(self):
        self.lesson("disabled probe zqoutfour")
        with patch("subr.hindsight.HindsightClient") as never_built:
            recall = MEM.recall_lessons(self.db, self.repo, "zqoutfour probe", hindsight=None)
        self.assertEqual(never_built.call_count, 0,
                         "the default path constructs no remote surface at all — "
                         "this discriminates: any wiring leak would instantiate the client")
        self.assertEqual(recall["source"], "fts5")



# --- migration composition ------------------------------------------------------


class TestMigrationV9(HindsightCase):
    def test_fresh_database_has_publication_bookkeeping(self):
        self.assertEqual(TS.schema_version(self.db), 9)
        cols = {r["name"] for r in self.db.execute(
            "PRAGMA table_info(remote_publications)").fetchall()}
        self.assertTrue({"lesson_id", "bank", "state", "published_version",
                         "detail", "created_ts", "updated_ts"} <= cols)

    def test_v8_to_v9_composition(self):
        # revert to v8 on a raw connection — TS.connect auto-migrates, so the
        # fixture must bypass it or later versions invalidate the test
        self.db.close()
        raw = sqlite3.connect(TS.db_path())
        raw.execute("DROP TABLE IF EXISTS remote_publications")
        raw.execute("UPDATE meta SET value='8' WHERE key='schema_version'")
        raw.commit()
        raw.close()
        self.db = TS.connect()
        self.assertEqual(TS.schema_version(self.db), 9)
        row = self.db.execute(
            "SELECT name FROM sqlite_master WHERE name='remote_publications'").fetchone()
        self.assertIsNotNone(row, "v8 databases gain publication bookkeeping through the chain")

    def test_wrong_shape_bookkeeping_is_rebuilt(self):
        # intermediate-build drift: the rows are rederivable bookkeeping, so
        # repair-by-rebuild is the honest migration — never silent shape-keeping
        self.db.close()
        raw = sqlite3.connect(TS.db_path())
        raw.execute("DROP TABLE IF EXISTS remote_publications")
        raw.execute("CREATE TABLE remote_publications (lesson_id TEXT)")
        raw.execute("UPDATE meta SET value='8' WHERE key='schema_version'")
        raw.commit()
        raw.close()
        self.db = TS.connect()
        cols = {r["name"] for r in self.db.execute(
            "PRAGMA table_info(remote_publications)").fetchall()}
        self.assertIn("state", cols,
                      "a wrong-shaped table is rebuilt — reconciliation cannot write a shape it needs")

    def test_remigration_leaves_bookkeeping_untouched(self):
        lid = self.lesson("remigration probe zqmig")
        adapter = self.adapter()
        HS.reconcile_publications(self.db, adapter)
        before = self.db.execute("SELECT * FROM remote_publications").fetchall()
        self.assertEqual(len(before), 1, "fixture premise: one row mirrored")
        self.db.close()
        self.db = TS.connect()
        after = self.db.execute("SELECT * FROM remote_publications").fetchall()
        self.assertEqual([dict(r) for r in before], [dict(r) for r in after],
                         "re-migration neither duplicates nor drops bookkeeping")


# --- dispatch-level integration -------------------------------------------------


class TestDispatchHindsight(unittest.TestCase):
    """End-to-end through real dispatch machinery with the client seam patched:
    remote recall serves the brief, degradation is recorded honestly, and
    publication follows completion. Fake launchers, fake client — nothing live."""

    def setUp(self):
        from tests.test_execute import ExecCase
        self._harness = ExecCase(methodName="run")
        self._harness.setUp()
        self.db = self._harness.db
        self.checkout = self._harness.checkout
        self.repo = TS.resolve_repo(self.db, self.checkout)
        self.fake = FakeHindsightClient()
        self._harness.pol["hindsight"] = {
            "enabled": True, "llm_provider": "ollama",
            "base_url": "http://127.0.0.1:8888", "timeout_seconds": 5}
        self._client_patch = patch("subr.hindsight.HindsightClient", return_value=self.fake)
        self._client_patch.start()

    def tearDown(self):
        self._client_patch.stop()
        self._harness.tearDown()

    def attempt_evidence(self, tid):
        row = self.db.execute(
            "SELECT evidence FROM attempts WHERE task_id=? ORDER BY started_ts DESC LIMIT 1",
            (tid,)).fetchone()
        return json.loads(row["evidence"])

    def test_dispatch_recall_uses_remote_candidates_when_enabled(self):
        lid = MEM.record_lesson(
            self.db, "repository", self.repo, "fix",
            "zqhdispatch quota exhaustion requires operator resolution evidence",
            evidence_ref="attempt:seed-h", actor="test")
        self.fake.recall_results[HS.bank_for_scope("repository", self.repo)] = [
            {"id": "fact-1", "text": "extracted", "document_id": lid}]
        tid, action, detail = self._harness.start(
            "implement zqhdispatch quota exhaustion handling")
        self.assertEqual(action, "dispatched", detail)
        recall = self.attempt_evidence(tid).get("recall")
        self.assertEqual(recall["source"], "hindsight",
                         "the enabled adapter is the primary retrieval source")
        self.assertIn(lid, recall["selected_ids"])
        queried = [c for c in self.fake.calls if c[0] == "recall"]
        self.assertTrue(queried, "fixture premise: the remote service was actually queried")

    def test_dispatch_outage_records_degraded_and_continues(self):
        lid = MEM.record_lesson(
            self.db, "repository", self.repo, "fix",
            "zqoutdispatch degraded path content for continuation",
            evidence_ref="attempt:seed-h2", actor="test")
        self.fake.fail_recall = HS.HindsightError("timeout", "timed out")
        tid, action, detail = self._harness.start(
            "implement zqoutdispatch degraded path handling")
        self.assertEqual(action, "dispatched",
                         f"the outage must never block dispatch — spec exact: {detail}")
        recall = self.attempt_evidence(tid).get("recall")
        self.assertIn("degraded", recall,
                      "degraded recall is reported in the evidence, per the spec scenario")
        self.assertEqual(recall["source"], "fts5",
                         "the brief is built locally — continuation without ownership or retry changes")
        self.assertIn(lid, recall["selected_ids"],
                      "the local chain still serves the lesson through the outage")
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["corrections_total"], 0,
                         "an outage never changes retry counts — spec scenario exact")

    def test_publication_follows_completion_not_before(self):
        lid = MEM.record_lesson(
            self.db, "repository", self.repo, "fix",
            "zqhpub completion-triggered publication probe",
            evidence_ref="attempt:seed-h3", actor="test")
        tid, action, detail = self._harness.start(
            "implement zqhpub completion publication flow")
        self.assertEqual(action, "dispatched", detail)
        self.assertEqual(self.fake.writes(), [],
                         "nothing publishes during dispatch — publication follows completion only")
        # drive the task to completion through the real phase machinery
        task = TS.get_task(self.db, tid)
        from tests.test_execute import supervised_resume
        guard = 0
        while task["state"] not in ("complete", "abandoned", "waiting_user", "blocked", "deferred") \
                and guard < 30:
            phase = task["phase"]
            if phase not in ("research", "plan", "implement", "validate", "review", "correct"):
                break
            self._harness.artifact(task, phase)
            supervised_resume(self.db, task, self.checkout, self._harness.inv,
                              self._harness.pol, self._harness.launcher)
            task = TS.get_task(self.db, tid)
            guard += 1
        self.assertEqual(task["state"], "complete",
                         f"driver premise: the task completed (state={task['state']}, phase={task['phase']})")
        retains = [c for c in self.fake.calls if c[0] == "retain"]
        self.assertTrue(any(c[2] == lid for c in retains),
                        "completion-time reconciliation mirrors the verified lesson")


# --- CLI surface -----------------------------------------------------------------


class TestHindsightCli(HindsightCase):
    def _run_cli(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_status_reports_unverified_when_disabled(self):
        code, out, _ = self._run_cli(["memory", "hindsight", "status"])
        self.assertEqual(code, 1, "an unconfigured adapter is not verified — fail closed reporting")
        self.assertIn("NOT verified", out)

    def test_status_verifies_with_enabled_config_and_live_service(self):
        real_cfg = {"orchestration": {"hindsight": {
            "enabled": True, "llm_provider": "ollama",
            "base_url": "http://127.0.0.1:8888", "timeout_seconds": 5}},
            "subscriptions": {}}
        with patch("subr.cli.store.load_config", return_value=real_cfg), \
                patch("subr.hindsight.HindsightClient", return_value=self.fake):
            code, out, _ = self._run_cli(["memory", "hindsight", "status"])
        self.assertEqual(code, 0, f"verified config exits clean: {out}")
        self.assertIn("verified", out)
        health_probes = [c for c in self.fake.calls if c[0] == "health"]
        self.assertTrue(health_probes, "fixture premise: the gate really probed the service")

    def test_publish_command_reconciles_and_reports(self):
        lid = self.lesson("cli publish probe zqcli")
        real_cfg = {"orchestration": {"hindsight": {
            "enabled": True, "llm_provider": "ollama",
            "base_url": "http://127.0.0.1:8888", "timeout_seconds": 5}},
            "subscriptions": {}}
        with patch("subr.cli.store.load_config", return_value=real_cfg), \
                patch("subr.hindsight.HindsightClient", return_value=self.fake):
            code, out, _ = self._run_cli(["memory", "hindsight", "publish"])
        self.assertEqual(code, 0, out)
        self.assertIn("mirrored", out)
        self.assertIn((self.repo_bank(), lid), self.fake.docs,
                      "the operator retry path publishes what is owed")

    def test_publish_refuses_when_disabled(self):
        code, _, err = self._run_cli(["memory", "hindsight", "publish"])
        self.assertEqual(code, 2)
        self.assertIn("not enabled", err)
        self.assertEqual(self.fake.writes(), [])

    def test_record_command_reconciles_after_commit(self):
        real_cfg = {"orchestration": {"hindsight": {
            "enabled": True, "llm_provider": "ollama",
            "base_url": "http://127.0.0.1:8888", "timeout_seconds": 5}},
            "subscriptions": {}}
        with patch("subr.cli.store.load_config", return_value=real_cfg), \
                patch("subr.hindsight.HindsightClient", return_value=self.fake):
            code, out, _ = self._run_cli(
                ["memory", "record", "repository", self.repo, "fix",
                 "cli recorded lesson zqclirec", "--evidence", "attempt:cli-ev"])
        self.assertEqual(code, 0)
        self.assertIn("mirrored", out,
                      "publication follows the local commit in the same command")
        retains = [c for c in self.fake.calls if c[0] == "retain"]
        self.assertEqual(len(retains), 1)


# --- 4.3: zero memory writes during preview and planning -------------------------


class TestPreviewZeroWrites(HindsightCase):
    def test_plan_and_preview_write_nothing_remotely_or_locally(self):
        # the spec invariant: preview and planning never retain or publish.
        # publishable lessons exist throughout — the fixture discriminates only
        # if their presence makes violation possible, so the premise is asserted
        lid = self.lesson("preview probe zqpreview", evidence="attempt:preview-ev")
        eligible = self.db.execute(
            "SELECT 1 FROM lessons WHERE id=? AND status='active' AND evidence_ref IS NOT NULL",
            (lid,)).fetchone()
        self.assertIsNotNone(eligible, "fixture premise: a publishable lesson exists")
        real_cfg = {"orchestration": {"hindsight": {
            "enabled": True, "llm_provider": "ollama",
            "base_url": "http://127.0.0.1:8888", "timeout_seconds": 5}},
            "subscriptions": {}}
        from subr import policy as P
        from tests.test_plan import full_inventory
        pol = P.load_policy(real_cfg)
        out = io.StringIO()
        with patch("subr.cli.store.load_config", return_value=real_cfg), \
                patch("subr.cli.invmod.assemble",
                      return_value=(full_inventory(), pol, [], {})), \
                patch("subr.hindsight.HindsightClient", return_value=self.fake), \
                redirect_stdout(out), redirect_stderr(io.StringIO()):
            code = cli.main(["plan", "--task", "implement a small feature", "--json"])
        self.assertEqual(code, 0, "the plan command itself succeeds with a real assignable inventory")
        self.assertEqual(self.fake.calls, [],
                         "planning never even probes the remote service, let alone writes")
        rows = self.db.execute("SELECT COUNT(*) c FROM remote_publications").fetchone()["c"]
        self.assertEqual(rows, 0, "planning creates no publication bookkeeping either")
        lessons = self.db.execute("SELECT COUNT(*) c FROM lessons").fetchone()["c"]
        self.assertEqual(lessons, 1,
                         "planning retains nothing locally either — the seeded lesson "
                         "is the only row, exactly as before the command ran")
        # control: the fixture CAN observe writes — publication of the same
        # lesson through the real path is detected, so the zero above is truth
        HS.reconcile_publications(self.db, self.adapter())
        self.assertTrue(self.fake.writes(),
                        "control premise: the fake observes writes when they happen — "
                        "the zero-write assertions above discriminate")
