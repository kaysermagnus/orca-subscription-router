"""Release drill (spec task 7.2): the observed init-then-quota-exhaustion
failure shape exercised end-to-end through one coherent scenario — verified
init, quota exhaustion, automatic read-only failover, usage dedupe,
concurrent admission serialization, and deferred same-group alternatives.

Fake providers and fake launchers only — this drill never launches a live
worker. Honesty properties, verified empirically during development:

- the runtime pin receipt is flipped to 'pending' before close, so the
  close-time audit genuinely parses the drill-written stream — a wrong-model
  init produces pin-mismatch, not a pass (see the discrimination test);
- the drill capacity probe maps every inventory model with correct production
  topology (gemini group vs claude+GPT group), so act 4's deferral is driven
  by quarantine, not by unmapped-model exclusion;
- the dedupe act replays record_usage_observations directly — identical
  reapplication must no-op and conflicting counters must flag corruption;
- the serialization race runs in an inventory-consistent group and the
  winner's reservation releases through the real reconcile path.
"""
import json
import os
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from subr import capacity as CAP
from subr import execute as EX
from subr import policy as P
from subr import taskstore as TS

from tests.test_plan import frontier
from tests.test_capacity import valid_admission
from tests.test_execute import (ExecCase, REAL_EXHAUSTION_ERROR, agy_init_event,
                                agy_result_error, probe_state)


def drill_inventory():
    """Correct production topology: gemini models share one quota group,
    claude and gpt share the other — exactly as the agy probe reports them."""
    return [frontier("antigravity", "gemini-4-neon", "google", 0.9, ctx=1000000),
            frontier("antigravity", "gemini-4-flash", "google", 0.9),
            frontier("antigravity", "claude-opus-5-5", "anthropic", 0.9),
            frontier("antigravity", "gpt-5.5", "openai", 0.9)]


def drill_probe():
    """Capacity probe mapping every drill model with correct group topology —
    unlike the shared fake, which leaves non-standard models unmapped."""
    def probe(timeout=10):
        return {
            "integration": "antigravity", "probe_ts": time.time(),
            "groups": {
                "Gemini Models": {
                    "5h": {"remaining_fraction": 0.9, "reset_ts": None},
                    "weekly": {"remaining_fraction": 0.9, "reset_ts": None},
                },
                "Claude and GPT models": {
                    "5h": {"remaining_fraction": 0.9, "reset_ts": None},
                    "weekly": {"remaining_fraction": 0.9, "reset_ts": None},
                },
            },
            "models": {"gemini-4-neon": "Gemini Models",
                       "gemini-4-flash": "Gemini Models",
                       "claude-opus-5-5": "Claude and GPT models",
                       "gpt-5.5": "Claude and GPT models"},
            "catalog_models": {"gemini-4-neon": "Gemini Neon",
                               "gemini-4-flash": "Gemini Flash",
                               "claude-opus-5-5": "Claude Opus 5.5",
                               "gpt-5.5": "GPT 5.5"},
            "unmapped_models": {}, "group_labels": {}, "problems": [],
        }
    return probe


def drill_kwargs():
    return {"capacity_probe": drill_probe(), "quota_probe_cache": CAP.QuotaProbeCache()}


def drill_policy():
    # failover_count 2 is inside the configurable 0..3 range and lets the
    # drill reach the second failover decision, where only same-group
    # alternatives remain
    return P.load_policy({"orchestration": {"capacity": {"failover_count": 2}}})


class TestReleaseDrill(ExecCase):
    """One coherent drill narrative in sequential acts."""

    def setUp(self):
        super().setUp()
        self.pol = drill_policy()

    def start_drill_task(self):
        tid, action, detail = EX.run_task(self.db, "implement a small feature", self.checkout,
                                          drill_inventory(), self.pol, self.launcher,
                                          allow_supervised_read_only=True, **drill_kwargs())
        self.assertEqual(action, "dispatched", detail)
        row = self.db.execute(
            "SELECT id, evidence, model FROM attempts WHERE task_id=?", (tid,)).fetchone()
        return tid, row, json.loads(row["evidence"])

    def resume_drill(self, tid, **extra):
        task = TS.get_task(self.db, tid)
        kwargs = {**drill_kwargs(), **extra}
        return EX.resume(self.db, task, self.checkout, drill_inventory(), self.pol,
                         self.launcher, allow_supervised_read_only=True, **kwargs)

    def write_stream(self, evidence, events):
        path = evidence["receipt"]["runtime_pin"]["stream_log"]
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            for event in events:
                f.write(json.dumps(event) + "\n")
        return path

    def force_stream_audit(self, row):
        """Flip the pre-verified receipt pin to 'pending' so the close-time
        audit genuinely parses the stream instead of trusting the fake
        launcher's attestation — the difference between exercising init
        verification and merely asserting it."""
        row = self.db.execute("SELECT id, evidence FROM attempts WHERE id=?",
                              (row["id"],)).fetchone()
        evidence = json.loads(row["evidence"])
        evidence["receipt"]["runtime_pin"] = dict(evidence["receipt"]["runtime_pin"])
        evidence["receipt"]["runtime_pin"]["status"] = "pending"
        self.db.execute("UPDATE attempts SET evidence=? WHERE id=?",
                        (json.dumps(evidence), row["id"]))
        self.db.commit()
        return evidence

    def latest_attempt(self, tid):
        return self.db.execute(
            "SELECT * FROM attempts WHERE task_id=? ORDER BY started_ts DESC LIMIT 1",
            (tid,)).fetchone()

    def test_init_exhaustion_failover_dedupe_serialization_deferral(self):
        # ── Act 0: concurrent same-group admissions serialize exactly once ──
        # before the protagonist starts, two admissions race for the gemini
        # group — concurrent load in the drill world. Exactly one may charge
        # the shared headroom. The winner's reservation then releases through
        # the real reconcile path, freeing the group for the narrative.
        tid0 = TS.create_task(self.db, TS.resolve_repo(self.db, self.checkout),
                              "scenery parallel task")
        TS.record_attempt(self.db, tid0, "att-drill-racer", "research", "research",
                          "antigravity", "gemini-4-flash")
        TS.record_attempt(self.db, tid0, "att-drill-racer-2", "research", "research",
                          "antigravity", "gemini-4-flash")

        def racer_admission(admission_id, attempt_id):
            record = valid_admission(tid0, attempt_id)
            record["id"] = admission_id
            record["lineage_id"] = "adl-" + admission_id
            record["model"] = "gemini-4-flash"
            record["family"] = "google"
            record["role"] = "research"
            record["quota_group"] = "Gemini Models"
            # headroom fits exactly one 0.1 charge — the first reservation
            # consumes it, so the second admission must lose the race
            for window, fraction in {"5h": 0.12, "weekly": 0.8}.items():
                record["windows"][window]["remaining_fraction"] = fraction
            return record

        first_rec = racer_admission("adm-drill-1", "att-drill-racer")
        second_rec = racer_admission("adm-drill-2", "att-drill-racer-2")
        results, errors = [], []
        barrier = threading.Barrier(3)

        def worker(record):
            db = TS.connect()
            try:
                barrier.wait(timeout=5)
                CAP.finalize_admission(db, record)
                results.append(record["id"])
            except CAP.CapacityAdmissionRejected as exc:
                errors.append(exc)
            except Exception as exc:  # serialization conflicts surface as errors too
                errors.append(exc)
            finally:
                db.close()

        threads = [threading.Thread(target=worker, args=(rec,))
                   for rec in (first_rec, second_rec)]
        for thread in threads:
            thread.start()
        barrier.wait(timeout=5)
        for thread in threads:
            thread.join(timeout=10)
        self.assertEqual(len(results), 1,
                         f"concurrent same-group admissions must serialize: {results} {errors}")
        self.assertEqual(len(errors), 1)
        self.assertTrue(any("insufficient" in b for b in getattr(errors[0], "blockers", [])),
                        f"loser must see insufficient headroom, not a crash: {errors[0]}")
        winner_attempt = ("att-drill-racer" if results[0] == "adm-drill-1" else "att-drill-racer-2")
        charged = self.db.execute(
            "SELECT COUNT(*) c FROM capacity_reservations WHERE attempt_id IN (?,?)",
            ("att-drill-racer", "att-drill-racer-2")).fetchone()["c"]
        self.assertEqual(charged, 2, "exactly one winner charges its two windows, never both")
        # the winner's reservation releases through the real reconcile path —
        # zero-effect proof required, exactly-once — freeing the group
        outcome = CAP.reconcile_attempt_reservations(
            self.db, winner_attempt, terminal=True, zero_usage=True,
            proof={"kind": "verified-pre-effect-launch-refusal"}, terminal_ts=time.time())
        self.assertEqual(outcome["status"], "released")
        self.assertEqual(self.db.execute(
            "SELECT COUNT(*) c FROM capacity_reservations WHERE status='active'").fetchone()["c"], 0,
            "the drill world starts its narrative with no active reservations")

        # ── Act 1: verified init, then quota exhaustion ──────────────────
        tid, row, evidence = self.start_drill_task()
        first_attempt = row["id"]
        self.assertEqual(row["model"], "gemini-4-neon",
                         "drill premise: research dispatches on the first frontier candidate")
        admission = self.db.execute(
            "SELECT * FROM capacity_admissions WHERE attempt_id=? AND status='final'",
            (first_attempt,)).fetchone()
        self.assertIsNotNone(admission, "metered frontier launch requires final admission")
        # force the real stream audit: the close must parse the init event
        # rather than trusting the fake launcher's pre-verified receipt
        evidence = self.force_stream_audit(row)
        self.write_stream(evidence, [agy_init_event(self.checkout),
                                     agy_result_error(REAL_EXHAUSTION_ERROR)])
        action, detail = self.resume_drill(tid, terminal_probe=probe_state("running"))
        self.assertEqual(action, "capacity-exhausted", detail)
        # the audit genuinely verified the drill-written init — a wrong-model
        # init would have produced pin-mismatch instead (discrimination proven
        # in the sibling test)
        attempt = self.latest_attempt(tid)
        stored = json.loads(attempt["evidence"])
        pin_status = (stored.get("receipt", {}).get("runtime_pin", {}) or {}).get("status")
        self.assertEqual(pin_status, "verified",
                         "the stream audit must verify the correct init, not rubber-stamp")
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["corrections_total"], 0,
                         "capacity death never consumes correction budget")
        self.assertEqual(attempt["status"], "capacity-exhausted")
        usage = json.loads(attempt["usage"] or "{}")
        self.assertEqual(usage.get("input_tokens"), 500)
        exhaustion_rows = self.db.execute(
            "SELECT * FROM quota_observations WHERE kind='exhaustion'").fetchall()
        self.assertTrue(exhaustion_rows, "exhaustion quarantine must be durable")
        reservations = self.db.execute(
            "SELECT status FROM capacity_reservations WHERE attempt_id=?",
            (first_attempt,)).fetchall()
        self.assertEqual(len(reservations), 2,
                         "the admitted launch carries both window reservations — "
                         "an empty set would make the reconciliation check vacuous")
        self.assertTrue(all(r["status"] == "reconciled" for r in reservations),
                        "consumption-bearing death reconciles, never releases")

        # ── Act 2: automatic read-only failover into the non-quarantined group ──
        action, detail = self.resume_drill(tid, terminal_probe=probe_state("running"))
        self.assertEqual(action, "dispatched", detail)
        self.assertEqual(len(self.launched), 2)
        replacement = self.launched[-1]
        self.assertIn(replacement["model"], ("claude-opus-5-5", "gpt-5.5"),
                      "failover admits a non-quarantined group candidate, never the exhausted one")
        replacement_id = replacement["metadata"]["attempt_id"]
        lineage = self.db.execute(
            "SELECT * FROM failover_lineage WHERE task_id=?", (tid,)).fetchall()
        self.assertEqual(len(lineage), 1)
        self.assertEqual(lineage[0]["exhausted_attempt_id"], first_attempt)
        self.assertEqual(lineage[0]["replacement_attempt_id"], replacement_id)
        self.assertEqual(lineage[0]["failover_index"], 1)
        repl_admission = self.db.execute(
            "SELECT * FROM capacity_admissions WHERE attempt_id=? AND status='final'",
            (replacement_id,)).fetchone()
        self.assertIsNotNone(repl_admission)
        self.assertNotEqual(repl_admission["quota_group"], admission["quota_group"])

        # ── Act 3: usage dedupe — identical replay no-ops, conflict is corruption ──
        # the exhaustion close already persisted exactly one usage row keyed
        # (attempt, conv-test, terminal-cumulative) with the stream-extracted
        # counters — the dedupe act replays against that durable row
        rows_before = self.db.execute(
            "SELECT COUNT(*) c FROM usage_observations WHERE attempt_id=?",
            (first_attempt,)).fetchone()["c"]
        self.assertEqual(rows_before, 1,
                         "the exhaustion close persists exactly one terminal-cumulative row")
        close_row = self.db.execute(
            "SELECT id FROM usage_observations WHERE attempt_id=? AND kind='terminal-cumulative'",
            (first_attempt,)).fetchone()
        # identical reapplication is a true no-op — same row, no duplicates,
        # no conflict. the replayed counters must be the exact close-extracted
        # shape: a hand-shaped subset would be a conflicting rewrite, not a
        # reapplication, since the durable row carries every usage key
        terminal_counters = usage
        first_pass = CAP.record_usage_observations(
            self.db, first_attempt, "antigravity", admission["quota_group"],
            "conv-test", terminal_usage=terminal_counters)
        self.assertEqual(first_pass.get("terminal_id"), close_row["id"],
                         "reapplication binds the close-written durable row, not a new one")
        self.assertFalse(first_pass.get("conflict"), "identical replay is not a conflict")
        second_pass = CAP.record_usage_observations(
            self.db, first_attempt, "antigravity", admission["quota_group"],
            "conv-test", terminal_usage=terminal_counters)
        rows_after_second = self.db.execute(
            "SELECT COUNT(*) c FROM usage_observations WHERE attempt_id=?",
            (first_attempt,)).fetchone()["c"]
        self.assertEqual(rows_after_second, 1,
                         "identical reapplication must never duplicate ledger rows")
        self.assertEqual(second_pass.get("terminal_id"), close_row["id"])
        self.assertFalse(second_pass.get("conflict"), "identical replay is not a conflict")
        # conflicting counters for the same key are evidence corruption —
        # flagged as such, no fractions produced, durable counters never
        # silently rewritten, and no shadow rows created
        conflict_pass = CAP.record_usage_observations(
            self.db, first_attempt, "antigravity", admission["quota_group"],
            "conv-test", terminal_usage={"input_tokens": 99999, "output_tokens": 0})
        self.assertTrue(conflict_pass.get("conflict"),
                        "a conflicting terminal rewrite must flag evidence corruption")
        # fraction immutability under conflict is only discriminating with
        # configured conversion rates — covered in test_capacity; here the
        # drill asserts the corruption flag and exact counter preservation
        rows_after_conflict = self.db.execute(
            "SELECT COUNT(*) c FROM usage_observations WHERE attempt_id=?",
            (first_attempt,)).fetchone()["c"]
        self.assertEqual(rows_after_conflict, 1,
                         "conflicting rewrites never create shadow rows")
        durable = self.db.execute(
            "SELECT counters FROM usage_observations WHERE id=?",
            (close_row["id"],)).fetchone()
        self.assertEqual(json.loads(durable["counters"]), terminal_counters,
                         "durable counters survive the conflicting rewrite exactly — "
                         "never silently rewritten, even partially")
        # burn-export dedupe: measured consumption reaches the manual-window
        # ledger at most once per attempt key across repeated resume passes
        from subr import store as burnstore
        burn_key = "subr-attempt:" + first_attempt
        for _ in range(2):
            self.resume_drill(tid, terminal_probe=probe_state("running"))
        burn_rows = len([b for b in burnstore.load_burns() if b.get("key") == burn_key])
        self.assertEqual(burn_rows, 1,
                         "consumption exports exactly once and replay never double-counts it")

        # ── Act 4: the replacement also exhausts — every remaining alternative
        # is same-group-quarantined, so the failover decision defers ──
        repl_row = self.latest_attempt(tid)
        repl_evidence = self.force_stream_audit(repl_row)
        repl_model = json.loads(repl_row["evidence"])["receipt"]["runtime_pin"]["pin"]
        self.write_stream(repl_evidence, [agy_init_event(self.checkout, model=repl_model),
                                          agy_result_error(REAL_EXHAUSTION_ERROR)])
        action, detail = self.resume_drill(tid, terminal_probe=probe_state("running"))
        self.assertEqual(action, "capacity-exhausted", detail)
        # failover index 2 is within the configured bound of 2, so the failover
        # decision is taken — but gemini-4-flash shares the quarantined gemini
        # group and the remaining claude+GPT-group sibling shares the
        # now-quarantined replacement group. The drill probe maps every model,
        # so exclusion is genuinely quarantine-driven, never unmapped-model
        # absence.
        action, detail = self.resume_drill(tid, terminal_probe=probe_state("running"))
        self.assertNotEqual(action, "dispatched", detail)
        self.assertIn("quarantined", detail,
                      "the deferral must be quarantine-driven: " + detail)
        # every single alternative must be quarantine-rejected — a substring
        # match on the joined detail would still pass if one model were
        # excluded as unmapped while the others stayed quarantined
        deferred_event = self.db.execute(
            "SELECT data FROM events WHERE task_id=? AND kind='capacity-deferred' "
            "ORDER BY id DESC LIMIT 1", (tid,)).fetchone()
        self.assertIsNotNone(deferred_event,
                             "the failover deferral must persist a capacity-deferred event")
        alternatives = (json.loads(deferred_event["data"]) or {}).get("alternatives", [])
        self.assertEqual({a["model"] for a in alternatives},
                         {"gemini-4-neon", "gemini-4-flash", "claude-opus-5-5", "gpt-5.5"},
                         "every inventory model is evaluated — dead models included: "
                         + json.dumps(alternatives)[:300])
        for alt in alternatives:
            self.assertIn("quarantined", alt.get("rejected_reason", ""),
                          f"every alternative's exclusion is quarantine-driven: {alt}")
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["state"], "deferred",
                         "same-group-only alternatives must defer: " + task["next_action"])
        rows = self.db.execute(
            "SELECT failover_index, status FROM failover_lineage WHERE task_id=?",
            (tid,)).fetchall()
        self.assertIn((2, "deferred"), [(r["failover_index"], r["status"]) for r in rows],
                      "the second failover decision is recorded as deferred")
        # strict launch count: the drill world is deterministic, so ANY third
        # launch — especially a same-group alternative — must fail here
        self.assertEqual(len(self.launched), 2,
                         "no third drill worker ever launches: "
                         + str([l["model"] for l in self.launched]))
        self.assertNotIn("gemini-4-flash", [l["model"] for l in self.launched],
                         "the gemini-group alternative must never launch — it was never eligible")
        # the deferral is stable across further passes — no retry storm
        for _ in range(2):
            self.resume_drill(tid, terminal_probe=probe_state("running"))
        self.assertEqual(len(self.launched), 2)
        # corrections never moved through the whole drill
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["corrections_total"], 0)
        self.assertEqual(task["failure_counts"], {})

    def test_drill_pin_audit_rejects_wrong_init(self):
        """Discrimination proof for act 1: the forced stream audit is live —
        a wrong-model init event produces pin-mismatch, not a pass. Without
        this property the drill's 'verified init' claim would be vacuous."""
        tid, row, evidence = self.start_drill_task()
        evidence = self.force_stream_audit(row)
        wrong = agy_init_event(self.checkout, model="gpt-5.5-low")
        self.write_stream(evidence, [wrong, agy_result_error(REAL_EXHAUSTION_ERROR)])
        action, detail = self.resume_drill(tid, terminal_probe=probe_state("running"))
        self.assertEqual(action, "pin-mismatch",
                         "a wrong-model init must dominate terminal classification: " + detail)


if __name__ == "__main__":
    unittest.main()
