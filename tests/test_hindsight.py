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
        self._old_cfg = os.environ.get("SUBR_CONFIG_PATH")
        fixture = os.path.join(self.tmp, "test-config.json")
        with open(fixture, "w") as fh:
            json.dump({"subscriptions": {}}, fh)
        # hermeticity boundary: no test ever consults the operator's real
        # config — subprocess CLI tests inherit this env, in-process cli reads
        # it at call time. hindsight absent means no adapter, no live service
        os.environ["SUBR_CONFIG_PATH"] = fixture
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
        if self._old_cfg is None:
            os.environ.pop("SUBR_CONFIG_PATH", None)
        else:
            os.environ["SUBR_CONFIG_PATH"] = self._old_cfg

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
        task = TS.create_task(self.db, self.repo, "ephemeral probe task")
        tid = task["id"] if isinstance(task, dict) else task
        MEM.record_lesson(
            self.db, "task", tid, "fix", "ephemeral task working note zqpubsix",
            evidence_ref="attempt:ev-task", actor="test", rationale="test", repo_id=self.repo)
        adapter = self.adapter()
        HS.reconcile_publications(self.db, adapter)
        self.assertEqual(self.fake.writes(), [],
                         "unverified and ephemeral knowledge never reaches a durable remote "
                         "index — the mirror matches recall eligibility exactly")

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
        # semantic-only hit: the lesson shares NO significant term with the
        # query, so the local chain cannot surface it — under the union
        # architecture this is exactly the value the remote index adds, and it
        # is what makes this fixture discriminate: if remote resolution broke,
        # recall would be empty rather than merely reordered
        lid = self.lesson("opaque vocabulary without overlap", evidence="attempt:ev-real")
        adapter = self.adapter()
        self.fake.recall_results[self.repo_bank()] = [
            {"id": "fact-1", "text": "extracted fact", "document_id": lid}]
        recall = MEM.recall_lessons(self.db, self.repo, "zqrone probe", hindsight=adapter)
        self.assertEqual(recall["source"], "fts5+hindsight")
        self.assertEqual([s["id"] for s in recall["selected"]], [lid],
                         "the remote-only candidate resolved against its canonical row and recalled")
        # premise pin: the lesson genuinely does not keyword-match — the local
        # chain alone must come up empty, or this test proves nothing
        local_only = MEM.recall_lessons(self.db, self.repo, "zqrone probe")
        self.assertEqual(local_only["selected"], [],
                         "premise: the fixture hit is invisible to the local chain")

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
        # semantic-only hits — no significant term overlap with the query, so
        # positions are the ONLY relevance input in the merged ranking. the
        # service ranks the OLDER lesson first while recency opposes that
        # order: if position were ignored, recency would invert the result
        older = self.lesson("alpha opaque distinct wording", evidence="attempt:ev-a")
        time.sleep(0.01)  # distinct timestamps — recency must oppose the expected order
        newer = self.lesson("beta unrelated disjoint phrasing", evidence="attempt:ev-b")
        adapter = self.adapter()
        self.fake.recall_results[self.repo_bank()] = [
            {"id": "f1", "text": "x", "document_id": older},
            {"id": "f2", "text": "y", "document_id": newer}]
        recall = MEM.recall_lessons(self.db, self.repo, "zqrfive content", hindsight=adapter)
        ids = [s["id"] for s in recall["selected"]]
        self.assertEqual(ids, [older, newer],
                         "the service's rank ordering is the relevance axis — it outranks "
                         "even recency in the spec ordering when positions differ")
        # premise: neither lesson keyword-matches — the local chain alone is empty
        self.assertEqual(MEM.recall_lessons(self.db, self.repo, "zqrfive content")["selected"], [],
                         "premise: the fixture hits are invisible to the local chain")

    def test_results_without_document_linkage_never_recall(self):
        adapter = self.adapter()
        self.fake.recall_results[self.repo_bank()] = [
            {"id": "f1", "text": "no document_id at all"}]
        recall = MEM.recall_lessons(self.db, self.repo, "zqrsix decoy", hindsight=adapter)
        self.assertEqual(recall["selected"], [],
                         "facts without document linkage cannot resolve — empty, never padded")
        # premise: the remote service really was queried — the empty result is
        # the linkage rule at work, not an accidentally skipped remote pass
        self.assertTrue([c for c in self.fake.calls if c[0] == "recall"],
                        "premise: the remote pass actually ran")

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
        self.assertEqual(recall["source"], "fts5+hindsight",
                         "a never-written bank is empty memory — the service answered, it is up")
        self.assertNotIn("degraded", recall)
        self.assertEqual(recall["selected"], [])


# --- round-1 review regression battery ------------------------------------------


class TestBoundaryValidationRegression(unittest.TestCase):
    """F0/F9: the data boundary is only as strong as its URL parse."""

    def _cfg(self, url, **over):
        cfg = {"base_url": url, "llm_provider": "ollama",
               "embeddings_provider": "local", "timeout_seconds": 5}
        cfg.update(over)
        return cfg

    def test_userinfo_bypass_is_refused(self):
        # the round-1 high: naive parsing extracted 'localhost' while urllib
        # connected to 8.8.8.8 — userinfo exists exactly to disguise authority
        for url in ("http://localhost:pass@8.8.8.8:8888", "http://127.0.0.1:x@evil.com:8888"):
            problems = HS.validate_config(self._cfg(url))
            self.assertTrue(any("userinfo" in p for p in problems),
                            f"{url}: userinfo is refused outright")
            self.assertTrue(problems, f"{url}: the bypass never validates")

    def test_ipv6_loopback_accepted(self):
        self.assertEqual(HS.validate_config(self._cfg("http://[::1]:8888")), [],
                         "bracketed ipv6 loopback is a legitimate local binding")
        problems = HS.validate_config(self._cfg("http://[2606:4700::1111]:8888"))
        self.assertTrue(problems, "public ipv6 is still refused")

    def test_query_fragment_and_bad_ports_refused(self):
        for url in ("http://127.0.0.1:8888?x=1", "http://127.0.0.1:8888#frag"):
            self.assertTrue(HS.validate_config(self._cfg(url)), url)
        self.assertTrue(HS.validate_config(self._cfg("http://127.0.0.1:notaport")))

    def test_bool_timeout_rejected(self):
        # python's bool-is-int: True would silently bind a one-second timeout
        problems = HS.validate_config(self._cfg("http://127.0.0.1:8888", timeout_seconds=True))
        self.assertTrue(any("timeout" in p for p in problems))

    def test_enabled_string_false_never_activates(self):
        cfg = {"orchestration": {"hindsight": {"enabled": "false",
                                               "base_url": "http://127.0.0.1:8888",
                                               "llm_provider": "ollama"}}}
        self.assertIsNone(HS.load_hindsight_config(cfg),
                          "a truthy string is not enablement — config json carries real booleans")

    def test_verification_report_inspects_disabled_declarations(self):
        # F4: operators verify boundaries BEFORE flipping enabled — the report
        # that required the flag first would make enabling a blind act
        cfg = {"orchestration": {"hindsight": {"enabled": False,
                                               "base_url": "http://8.8.8.8:9999",
                                               "llm_provider": "openai", "timeout_seconds": 5}}}
        report = HS.verification_report(cfg)
        names = [c["name"] for c in report["checks"]]
        self.assertIn("enabled", names)
        self.assertIn("data-boundary", names)
        boundary = [c for c in report["checks"] if c["name"] == "data-boundary"][0]
        self.assertFalse(boundary["ok"], "the public-endpoint violation surfaces while disabled")
        enabled = [c for c in report["checks"] if c["name"] == "enabled"][0]
        self.assertFalse(enabled["ok"])


class TestRound2PolishRegression(unittest.TestCase):
    """Round-2 approve-with-findings polish: resource hygiene, message
    coherence, v4-mapped classification, null-config survival."""

    def test_ipv4_mapped_ipv6_evaluates_as_the_v4_it_is(self):
        self.assertFalse(HS._host_is_local("::ffff:8.8.8.8"),
                         "a public v4 in v6 wrapping is still public")
        self.assertTrue(HS._host_is_local("::ffff:127.0.0.1"),
                        "v4-mapped loopback is loopback")
        problems = HS.validate_config({"base_url": "http://[::ffff:8.8.8.8]:8888",
                                       "llm_provider": "ollama", "embeddings_provider": "local",
                                       "timeout_seconds": 5})
        self.assertTrue(problems, "the mapped public address never validates as local")

    def test_attestation_detail_never_contradicts_its_failure(self):
        cfg = {"orchestration": {"hindsight": {
            "enabled": True, "base_url": "http://127.0.0.1:8888",
            "llm_provider": "openai", "timeout_seconds": 5}}}
        report = HS.verification_report(cfg)
        att = [c for c in report["checks"] if c["name"] == "inference-attestation"][0]
        self.assertFalse(att["ok"])
        self.assertIn("NOT in the local-only", att["detail"],
                      "a failing check must not print 'is local-only' next to its FAIL")
        # control: a local provider keeps the affirmative wording and passes
        cfg["orchestration"]["hindsight"]["llm_provider"] = "ollama"
        report2 = HS.verification_report(cfg)
        att2 = [c for c in report2["checks"] if c["name"] == "inference-attestation"][0]
        self.assertIn("is local-only", att2["detail"])

    def test_malformed_bracket_hosts_yield_problems_never_tracebacks(self):
        # the problems-not-tracebacks contract must hold even where urllib
        # version internals shift bracket validation between parse time and
        # property access — validate_config is the boundary gate and a crash
        # here would crash verification_report, adapter_from_policy, from_config
        for bad in ("http://[::1:8888", "http://[", "http://[notanip]:8888"):
            problems = HS.validate_config({"base_url": bad, "llm_provider": "ollama",
                                           "embeddings_provider": "local", "timeout_seconds": 5})
            self.assertTrue(problems, f"{bad!r} must surface as a problem list, not an exception")
        # control: a parseable public host still fails the locality check specifically
        problems = HS.validate_config({"base_url": "http://8.8.8.8:8888", "llm_provider": "ollama",
                                       "embeddings_provider": "local", "timeout_seconds": 5})
        self.assertTrue(any("not loopback or private" in p for p in problems))

    def test_hostless_urls_never_validate_clean(self):
        # regression: the malformed-host guard once skipped the locality check
        # for absent hosts too — 'http://' parses cleanly with hostname None
        # and validated with zero problems, a boundary hole the hardening
        # itself introduced. malformed, absent, and public hosts are three
        # distinct cases and each must surface its own problem.
        for hostless in ("http://", "http:///path", "http://:8888"):
            problems = HS.validate_config({"base_url": hostless, "llm_provider": "ollama",
                                           "embeddings_provider": "local", "timeout_seconds": 5})
            self.assertTrue(any("no host" in p for p in problems),
                            f"{hostless!r} carries no host and must never validate clean: {problems}")
        # control: a real loopback declaration still validates clean
        self.assertFalse(HS.validate_config({"base_url": "http://127.0.0.1:8888",
                                             "llm_provider": "ollama", "embeddings_provider": "local",
                                             "timeout_seconds": 5}))

    def test_null_orchestration_section_never_crashes(self):
        report = HS.verification_report({"orchestration": None})
        self.assertFalse(report["ok"], "hand-edited null sections degrade to a report, not a traceback")
        self.assertIsNone(HS.load_hindsight_config({"orchestration": None}))

    def test_httperror_responses_are_closed(self):
        # the leak was visible as ResourceWarnings on routine 404s — after the
        # fix the response object is closed before the HindsightError escapes
        closed = []
        original_close = None
        import urllib.error
        original_close = urllib.error.HTTPError.close

        def spy_close(self):
            closed.append(True)
            return original_close(self)

        body = b"not found"
        raw = (b"HTTP/1.1 404 Not Found\r\nContent-Type: application/json\r\n"
               b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)
        with patch.object(urllib.error.HTTPError, "close", spy_close):
            with _OneShotServer(raw) as srv:
                client = HS.HindsightClient(f"http://127.0.0.1:{srv.port}", timeout_seconds=5)
                with self.assertRaises(HS.HindsightError):
                    client.health()
        self.assertTrue(closed, "the error response stream is closed before re-raising")


class TestUnionRecallRegression(HindsightCase):
    """F2: the local chain always runs — remote augments, never replaces."""

    def test_task_scope_lessons_recall_with_healthy_adapter(self):
        # the exact round-1 blocker: task lessons are never published by design,
        # and the replacement architecture made them structurally unrecallable
        task = TS.create_task(self.db, self.repo, "zqunion harness task")
        tid = task["id"] if isinstance(task, dict) else task
        lid = MEM.record_lesson(
            self.db, "task", tid, "fix", "task scope zqunion knowledge",
            evidence_ref="attempt:ev-t", actor="t", rationale="t", repo_id=self.repo)
        adapter = self.adapter()
        # healthy service, empty banks — the replacement design returned nothing
        recall = MEM.recall_lessons(self.db, self.repo, "zqunion task scope",
                                    task_id=tid, hindsight=adapter)
        self.assertIn(lid, [s["id"] for s in recall["selected"]],
                      "task-scope recall survives enablement — union architecture")
        # premise: the service really was healthy and queried — the coverage
        # comes from the local chain running anyway, not a skipped remote pass
        self.assertTrue([c for c in self.fake.calls if c[0] == "recall"],
                        "premise: remote retrieval ran and returned nothing relevant")

    def test_unmirrored_durable_lessons_recall_while_adapated(self):
        # a lesson recorded before enablement (or during a publication outage)
        # is absent from every bank — recall must still find it locally
        lid = self.lesson("unmirrored durable zqunpub knowledge", evidence="attempt:ev-u")
        adapter = self.adapter()
        self.assertEqual(self.fake.writes(), [], "premise: nothing was ever published")
        recall = MEM.recall_lessons(self.db, self.repo, "zqunpub unmirrored", hindsight=adapter)
        self.assertIn(lid, [s["id"] for s in recall["selected"]],
                      "publication lag never makes a canonical lesson invisible")

    def test_doubly_found_lesson_recalls_once_with_best_position(self):
        lid = self.lesson("doubly sourced zqboth knowledge", evidence="attempt:ev-d")
        adapter = self.adapter()
        self.fake.recall_results[self.repo_bank()] = [
            {"id": "f1", "text": "x", "document_id": lid}]
        recall = MEM.recall_lessons(self.db, self.repo, "zqboth doubly", hindsight=adapter)
        ids = [s["id"] for s in recall["selected"]]
        self.assertEqual(ids.count(lid), 1, "one canonical lesson is one recall entry")
        self.assertEqual(recall["source"], "fts5+hindsight")
        # premise: the lesson genuinely keyword-matches — it is doubly found
        local = MEM.recall_lessons(self.db, self.repo, "zqboth doubly")
        self.assertIn(lid, [s["id"] for s in local["selected"]],
                      "premise: the fixture lesson is a local hit too")


class TestReconcileCleanupRegression(HindsightCase):
    """F3: withdrawal cleanup covers every bank ever reached, and owed work
    is never reported as in-sync."""

    def test_withdrawal_error_merge_preserves_cleanup_pending(self):
        # the exact round-1 orphan path: re-bank with failed old-bank cleanup,
        # then withdrawal with partial failure — the pending bank must survive
        lid = self.lesson("orphan probe zqorphan", evidence="attempt:ev-o")
        adapter = self.adapter()
        repo_bank = self.repo_bank()
        # publish to the repo bank FIRST — the old-bank copy must exist for
        # re-bank cleanup to owe anything
        HS.reconcile_publications(self.db, adapter)
        self.assertIn((repo_bank, lid), self.fake.docs, "premise: repo-bank copy exists")
        MEM.associate_workspace(self.db, self.repo, "wq-orphan", actor="t", rationale="t")
        ws_row = MEM.resolve_workspace(self.db, self.repo)
        prop = MEM.propose_promotion(self.db, lid, "workspace", actor="t", rationale="t")
        MEM.decide_promotion(self.db, prop["promotion_id"], True, actor="t", rationale="t")
        ws_bank = HS.bank_for_scope("workspace", ws_row["id"])
        # re-bank pass: publish to ws bank, old-bank delete fails -> cleanup_pending
        self.fake.fail_delete = HS.HindsightError("connection", "flaky")
        HS.reconcile_publications(self.db, adapter)
        pub = self.db.execute("SELECT * FROM remote_publications WHERE lesson_id=?", (lid,)).fetchone()
        detail = json.loads(pub["detail"] or "{}")
        self.assertIn(repo_bank, detail.get("cleanup_pending") or [],
                      "premise: the failed delete is owed as cleanup_pending")
        # withdraw, then a pass where deletes fail again — pending must survive
        MEM.withdraw_lesson(self.db, lid, actor="t", rationale="t")
        HS.reconcile_publications(self.db, adapter)
        pub = self.db.execute("SELECT * FROM remote_publications WHERE lesson_id=?", (lid,)).fetchone()
        detail = json.loads(pub["detail"] or "{}")
        self.assertIn(repo_bank, detail.get("cleanup_pending") or [],
                      "partial withdrawal failure never orphans a pending bank")
        self.assertIn("cleanup_error", detail)
        # recovery: deletes succeed — every copy everywhere is cleaned
        self.fake.fail_delete = None
        HS.reconcile_publications(self.db, adapter)
        remaining = [key for key in self.fake.docs if key[1] == lid]
        self.assertEqual(remaining, [], "recovery cleans every reached bank")

    def test_stale_cleanup_failure_reports_failed(self):
        # publish exiting 0 while copies lingered was the silent half of F3
        lid = self.lesson("stale probe zqstale", evidence="attempt:ev-s")
        adapter = self.adapter()
        # publish to the repo bank first so re-bank cleanup owes the old copy
        HS.reconcile_publications(self.db, adapter)
        self.assertIn((self.repo_bank(), lid), self.fake.docs, "premise: repo-bank copy exists")
        MEM.associate_workspace(self.db, self.repo, "wq-stale", actor="t", rationale="t")
        prop = MEM.propose_promotion(self.db, lid, "workspace", actor="t", rationale="t")
        MEM.decide_promotion(self.db, prop["promotion_id"], True, actor="t", rationale="t")
        # publish succeeds, old-bank delete fails persistently
        self.fake.fail_delete = HS.HindsightError("connection", "down")
        report = HS.reconcile_publications(self.db, adapter)
        self.assertIn(lid, report["failed"],
                      "copies left behind mean the pass failed — never 'in sync'")

    def test_crash_window_withdrawal_covers_canonical_bank(self):
        # narrow but real: retain succeeded, crash before bookkeeping, withdrawal
        # before the next pass — cleanup derivation must not need the pub row
        lid = self.lesson("crash window zqcrash", evidence="attempt:ev-c")
        repo_bank = self.repo_bank()
        # simulate: service holds the copy, bookkeeping row absent entirely
        self.fake.docs[(repo_bank, lid)] = {"content": "x", "metadata": {}}
        self.assertIsNone(self.db.execute(
            "SELECT lesson_id FROM remote_publications WHERE lesson_id=?", (lid,)).fetchone(),
            "premise: no bookkeeping row exists — the crash window shape")
        MEM.withdraw_lesson(self.db, lid, actor="t", rationale="t")
        adapter = self.adapter()
        HS.reconcile_publications(self.db, adapter)
        self.assertNotIn((repo_bank, lid), self.fake.docs,
                         "canonical-scope derivation cleans copies bookkeeping never knew")


# --- transport: the real client against loopback socket servers ----------------


class _OneShotServer:
    """A threaded one-shot loopback HTTP server for transport tests. These are
    scratch fixtures on ephemeral ports — the no-live-service invariant covers
    real Hindsight deployments, not the client's own wire honesty, which can
    only be tested through real HTTP."""

    def __init__(self, response_bytes, capture=None):
        import socket
        import threading
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.socket.bind(("127.0.0.1", 0))
        self.socket.listen(1)
        self.port = self.socket.getsockname()[1]
        self._response = response_bytes
        self._capture = capture if capture is not None else {}
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def _serve(self):
        try:
            conn, _ = self.socket.accept()
            conn.settimeout(2)
            data = b""
            try:
                while b"\r\n\r\n" not in data:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    data += chunk
            except OSError:
                pass
            # read any body bytes already announced
            headers, _, rest = data.partition(b"\r\n\r\n")
            length = 0
            for line in headers.split(b"\r\n"):
                if line.lower().startswith(b"content-length:"):
                    length = int(line.split(b":", 1)[1].strip())
            body = rest
            while len(body) < length:
                try:
                    chunk = conn.recv(4096)
                except OSError:
                    break
                if not chunk:
                    break
                body += chunk
            self._capture["request"] = headers
            self._capture["body"] = body
            conn.sendall(self._response)
            conn.close()
        except OSError:
            pass
        finally:
            self.socket.close()

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._thread.join(timeout=3)
        return False


def _http_response(status, body=b"", extra_headers=b""):
    reason = {200: b"OK", 302: b"Found", 404: b"Not Found", 500: b"Server Error"}[status]
    return (b"HTTP/1.1 " + str(status).encode() + b" " + reason + b"\r\n"
            b"Content-Type: application/json\r\n"
            + extra_headers
            + b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)


class TestClientTransport(unittest.TestCase):
    """The real HindsightClient over real loopback HTTP: wire shapes, error
    normalization, redirect/proxy refusal. F7 regression battery."""

    def _client(self, server):
        return HS.HindsightClient(f"http://127.0.0.1:{server.port}", timeout_seconds=5)

    def test_health_roundtrip(self):
        capture = {}
        with _OneShotServer(_http_response(200, b'{"status":"healthy"}'), capture) as srv:
            out = self._client(srv).health()
        self.assertEqual(out["status"], "healthy")
        self.assertIn(b"GET /health/ready", capture["request"])

    def test_retain_wire_shape(self):
        capture = {}
        body = b'{"success": true, "bank_id": "b", "items_count": 1, "async": false}'
        with _OneShotServer(_http_response(200, body), capture) as srv:
            out = self._client(srv).retain("subr-repo-x", "lesson content", "les-1",
                                           metadata={"kind": "fix"}, timestamp="2026-01-01T00:00:00Z")
        self.assertTrue(out["success"])
        payload = json.loads(capture["body"].decode())
        self.assertEqual(payload["async"], False, "synchronous retain is the idempotency contract")
        item = payload["items"][0]
        self.assertEqual(item["document_id"], "les-1")
        self.assertEqual(item["content"], "lesson content")
        self.assertIn(b"/v1/default/banks/subr-repo-x/memories", capture["request"])

    def test_recall_wire_shape_carries_types_filter(self):
        capture = {}
        body = b'{"results": []}'
        with _OneShotServer(_http_response(200, body), capture) as srv:
            self._client(srv).recall("subr-repo-x", "the query")
        payload = json.loads(capture["body"].decode())
        # F6 regression: observations carry no document linkage — asking for
        # them burns retrieval budget on structurally unresolvable noise
        self.assertEqual(payload.get("types"), ["world", "experience"],
                         "only document-linked fact types are ever useful candidates")
        self.assertEqual(payload["query"], "the query")

    def test_delete_escapes_document_id(self):
        capture = {}
        with _OneShotServer(_http_response(200, b"{}"), capture) as srv:
            self._client(srv).delete_document("subr-repo-x", "les odd/id")
        self.assertIn(b"DELETE /v1/default/banks/subr-repo-x/documents/les%20odd%2Fid",
                      capture["request"], "path interpolation never lets an id escape its segment")

    def test_truncated_response_normalizes_to_hindsight_error(self):
        # announces a long body then closes — IncompleteRead, the exact F1 escape
        body = b'{"partial": true}'
        raw = (b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
               b"Content-Length: 5000\r\n\r\n" + body)
        with _OneShotServer(raw) as srv:
            with self.assertRaises(HS.HindsightError) as ctx:
                self._client(srv).health()
        self.assertEqual(ctx.exception.kind, "connection",
                         "a truncated body degrades — it never escapes as a raw exception")

    def test_redirect_is_never_followed(self):
        raw = _http_response(302, b"", extra_headers=b"Location: http://8.8.8.8/evil\r\n")
        with _OneShotServer(raw) as srv:
            with self.assertRaises(HS.HindsightError) as ctx:
                self._client(srv).health()
        self.assertEqual(ctx.exception.kind, "http")
        self.assertEqual(ctx.exception.status, 302,
                         "a redirect degrades as an http error — memory content never chases it off-host")

    def test_http_error_status_is_structural(self):
        with _OneShotServer(_http_response(500, b"server error")) as srv:
            with self.assertRaises(HS.HindsightError) as ctx:
                self._client(srv).health()
        self.assertEqual((ctx.exception.kind, ctx.exception.status), ("http", 500))

    def test_invalid_json_normalizes(self):
        with _OneShotServer(_http_response(200, b"this is not json")) as srv:
            with self.assertRaises(HS.HindsightError) as ctx:
                self._client(srv).health()
        self.assertEqual(ctx.exception.kind, "invalid")

    def test_connection_refused_normalizes(self):
        client = HS.HindsightClient("http://127.0.0.1:1", timeout_seconds=2)
        with self.assertRaises(HS.HindsightError) as ctx:
            client.health()
        self.assertEqual(ctx.exception.kind, "connection")

    def test_malformed_status_line_normalizes(self):
        with _OneShotServer(b"garbage bytes that are not HTTP at all\r\n\r\n") as srv:
            with self.assertRaises(HS.HindsightError) as ctx:
                self._client(srv).health()
        self.assertIn(ctx.exception.kind, ("connection", "invalid"),
                      "a non-HTTP answer degrades — never a raw traceback")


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
        # the chain continues past v9 — assert the terminal version and the
        # v9 artifacts, never a hardcoded intermediate version that silently
        # invalidates when the next migration lands
        self.assertEqual(TS.schema_version(self.db), TS.SCHEMA_VERSION)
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
        self.assertEqual(TS.schema_version(self.db), TS.SCHEMA_VERSION)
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
        self.assertEqual(recall["source"], "fts5+hindsight",
                         "the enabled adapter augments the local chain — union architecture")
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


    def test_publication_failure_at_completion_surfaces_in_stderr(self):
        # F5 regression: the reconcile report at completion is never silently
        # absorbed — mirror trouble surfaces exactly like consolidation trouble
        MEM.record_lesson(
            self.db, "repository", self.repo, "fix",
            "zqhsurf publication failure surfacing probe",
            evidence_ref="attempt:seed-h4", actor="test")
        tid, action, detail = self._harness.start(
            "implement zqhsurf publication failure flow")
        self.assertEqual(action, "dispatched", detail)
        # fail every retain before driving completion
        self.fake.fail_retain = HS.HindsightError("connection", "service down mid-completion")
        task = TS.get_task(self.db, tid)
        from tests.test_execute import supervised_resume
        guard = 0
        errbuf = io.StringIO()
        with redirect_stderr(errbuf):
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
                         f"driver premise: completion despite the outage (state={task['state']})")
        self.assertIn("hindsight mirror:", errbuf.getvalue(),
                      "publication failure at completion is reported, never silently absorbed")
        self.assertTrue([c for c in self.fake.calls if c[0] == "retain"],
                        "premise: publication was attempted and failed")
        self.assertEqual(self.fake.docs, {}, "premise: every retain failed — nothing mirrored")


# --- CLI surface -----------------------------------------------------------------


class TestHindsightCli(HindsightCase):
    def _run_cli(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_status_reports_unverified_when_disabled(self):
        disabled_cfg = {"orchestration": {"hindsight": {
            "enabled": False, "llm_provider": "ollama",
            "base_url": "http://127.0.0.1:8888", "timeout_seconds": 5}},
            "subscriptions": {}}
        # premise controlled explicitly: the disabled declaration, not inherited
        # absence — the suite must pass under any operator enablement state
        with patch("subr.cli.store.load_config", return_value=disabled_cfg):
            code, out, _ = self._run_cli(["memory", "hindsight", "status"])
        self.assertEqual(code, 1, "a disabled adapter is not verified — fail closed reporting")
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

    def test_publish_exits_nonzero_when_service_unreachable(self):
        # F8 regression: a skipped pass is owed work — exiting 0 would claim
        # synchronization the mirror does not have
        self.lesson("owed publication zqcliowed")
        real_cfg = {"orchestration": {"hindsight": {
            "enabled": True, "llm_provider": "ollama",
            "base_url": "http://127.0.0.1:8888", "timeout_seconds": 5}},
            "subscriptions": {}}
        unreachable = FakeHindsightClient()
        unreachable.fail_health = HS.HindsightError("connection", "refused")
        with patch("subr.cli.store.load_config", return_value=real_cfg), \
                patch("subr.hindsight.HindsightClient", return_value=unreachable):
            code, out, err = self._run_cli(["memory", "hindsight", "publish"])
        self.assertEqual(code, 1, f"an unreachable service means the mirror is owed — exit 1, got {code}: {out}{err}")
        # control discrimination: with a HEALTHY service the same command exits 0 —
        # the nonzero exit is the skip semantics, not the command shape
        healthy = FakeHindsightClient()
        with patch("subr.cli.store.load_config", return_value=real_cfg), \
                patch("subr.hindsight.HindsightClient", return_value=healthy):
            code2, out2, _ = self._run_cli(["memory", "hindsight", "publish"])
        self.assertEqual(code2, 0, f"control: healthy service reconciles cleanly: {out2}")
        self.assertTrue(any(c[0] == "retain" and c[1] == self.repo_bank() for c in healthy.calls),
                        "control premise: the healthy pass really published to the repo bank")


    def test_publish_refuses_when_disabled(self):
        disabled_cfg = {"orchestration": {"hindsight": {
            "enabled": False, "llm_provider": "ollama",
            "base_url": "http://127.0.0.1:8888", "timeout_seconds": 5}},
            "subscriptions": {}}
        with patch("subr.cli.store.load_config", return_value=disabled_cfg):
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
