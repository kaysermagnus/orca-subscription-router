"""Release drill (spec task 7.2): the observed init-then-quota-exhaustion
failure shape exercised end-to-end through one coherent scenario — verified
init, quota exhaustion, automatic read-only failover, usage dedupe,
concurrent admission serialization, and deferred same-group alternatives.

Fake providers and fake launchers only — this drill never launches a live
worker. Each act asserts against the drill's own live database so the
composition is proven, not just the primitives in isolation."""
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
                                agy_result_error, capacity_kwargs, probe_state)


def drill_inventory():
    """gemini flash shares neon's quota group; claude is family-independent.
    gpt-5.5 adds a third group so concurrent load can exist in the drill world
    without contaminating the protagonist task's failover path."""
    return [frontier("antigravity", "gemini-4-neon", "google", 0.9, ctx=1000000),
            frontier("antigravity", "gemini-4-flash", "google", 0.9),
            frontier("antigravity", "claude-opus-5-5", "anthropic", 0.9),
            frontier("antigravity", "gpt-5.5", "openai", 0.9)]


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
                                          allow_supervised_read_only=True, **capacity_kwargs())
        self.assertEqual(action, "dispatched", detail)
        row = self.db.execute(
            "SELECT id, evidence, model FROM attempts WHERE task_id=?", (tid,)).fetchone()
        return tid, row, json.loads(row["evidence"])

    def resume_drill(self, tid, **extra):
        task = TS.get_task(self.db, tid)
        kwargs = {**capacity_kwargs(), **extra}
        return EX.resume(self.db, task, self.checkout, drill_inventory(), self.pol,
                         self.launcher, allow_supervised_read_only=True, **kwargs)

    def write_stream(self, evidence, events):
        path = evidence["receipt"]["runtime_pin"]["stream_log"]
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            for event in events:
                f.write(json.dumps(event) + "\n")
        return path

    def latest_attempt(self, tid):
        return self.db.execute(
            "SELECT * FROM attempts WHERE task_id=? ORDER BY started_ts DESC LIMIT 1",
            (tid,)).fetchone()

    def test_init_exhaustion_failover_dedupe_serialization_deferral(self):
        inv = drill_inventory()

        # ── Act 1: verified init, then quota exhaustion ──────────────────
        tid, row, evidence = self.start_drill_task()
        first_attempt = row["id"]
        self.assertEqual(row["model"], "gemini-4-neon",
                         "drill premise: research dispatches on the first frontier candidate")
        admission = self.db.execute(
            "SELECT * FROM capacity_admissions WHERE attempt_id=? AND status='final'",
            (first_attempt,)).fetchone()
        self.assertIsNotNone(admission, "metered frontier launch requires final admission")
        # verified init shape: init event matches the pinned model and checkout,
        # then the provider reports usage-limit exhaustion with no artifact
        self.write_stream(evidence, [agy_init_event(self.checkout),
                                     agy_result_error(REAL_EXHAUSTION_ERROR)])
        action, detail = self.resume_drill(tid, terminal_probe=probe_state("running"))
        self.assertEqual(action, "capacity-exhausted", detail)
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["corrections_total"], 0,
                         "capacity death never consumes correction budget")
        attempt = self.latest_attempt(tid)
        self.assertEqual(attempt["status"], "capacity-exhausted")
        # usage accounting engages even for the dead attempt
        usage = json.loads(attempt["usage"] or "{}")
        self.assertEqual(usage.get("input_tokens"), 500)
        exhaustion_rows = self.db.execute(
            "SELECT * FROM quota_observations WHERE kind='exhaustion'").fetchall()
        self.assertTrue(exhaustion_rows, "exhaustion quarantine must be durable")
        reservations = self.db.execute(
            "SELECT status FROM capacity_reservations WHERE attempt_id=?",
            (first_attempt,)).fetchall()
        self.assertTrue(all(r["status"] == "reconciled" for r in reservations),
                        "consumption-bearing death reconciles, never releases")

        # ── Act 2: automatic read-only failover into an independent group ──
        action, detail = self.resume_drill(tid, terminal_probe=probe_state("running"))
        self.assertEqual(action, "dispatched", detail)
        self.assertEqual(len(self.launched), 2)
        replacement = self.launched[-1]
        self.assertEqual(replacement["model"], "claude-opus-5-5",
                         "failover admits the family-independent group, never the quarantined one")
        replacement_id = replacement["metadata"]["attempt_id"]
        lineage = self.db.execute(
            "SELECT * FROM failover_lineage WHERE task_id=?", (tid,)).fetchall()
        self.assertEqual(len(lineage), 1)
        self.assertEqual(lineage[0]["exhausted_attempt_id"], first_attempt)
        self.assertEqual(lineage[0]["replacement_attempt_id"], replacement_id)
        self.assertEqual(lineage[0]["failover_index"], 1)
        first_group = admission["quota_group"]
        repl_admission = self.db.execute(
            "SELECT * FROM capacity_admissions WHERE attempt_id=? AND status='final'",
            (replacement_id,)).fetchone()
        self.assertIsNotNone(repl_admission)
        self.assertNotEqual(repl_admission["quota_group"], first_group)

        # ── Act 3: usage dedupe — replaying the close path double-counts nothing ──
        def usage_row_count():
            return self.db.execute(
                "SELECT COUNT(*) c FROM usage_observations WHERE attempt_id=?",
                (first_attempt,)).fetchone()["c"]

        count_after_close = usage_row_count()
        self.assertTrue(count_after_close >= 1, "the dead attempt recorded usage evidence")
        # repeated resume passes must not duplicate the ledger rows
        for _ in range(2):
            self.resume_drill(tid, terminal_probe=probe_state("running"))
        self.assertEqual(usage_row_count(), count_after_close,
                         "usage observations are exactly-once per attempt+session")
        distinct_keys = self.db.execute(
            "SELECT COUNT(DISTINCT attempt_id || '|' || COALESCE(session_identity,'')) c "
            "FROM usage_observations WHERE attempt_id=?", (first_attempt,)).fetchone()["c"]
        total_rows = self.db.execute(
            "SELECT COUNT(*) c FROM usage_observations WHERE attempt_id=? AND superseded_by IS NULL",
            (first_attempt,)).fetchone()["c"]
        self.assertLessEqual(total_rows, distinct_keys + 1,
                             "at most terminal+partial rows per session key, never duplicates")

        # burn-export dedupe: measured consumption reaches the manual-window
        # ledger exactly once per attempt key, however often the sweep replays
        from subr import store as burnstore
        burn_key = "subr-attempt:" + first_attempt

        def burn_count():
            return len([b for b in burnstore.load_burns() if b.get("key") == burn_key])

        burns_after_close = burn_count()
        self.assertEqual(burns_after_close, 1,
                         "the dead attempt's measured consumption exports exactly once")
        for _ in range(2):
            self.resume_drill(tid, terminal_probe=probe_state("running"))
        self.assertEqual(burn_count(), burns_after_close,
                         "replay never double-counts consumption into the burn ledger")

        # ── Act 4: concurrent same-group admissions serialize exactly once ──
        # elsewhere in the drill world, a second task's admissions race for the
        # gpt group. The invariant is ledger-level: exactly one admission may
        # charge the shared headroom. The protagonist task never touches this
        # group, so the race is concurrent load, not narrative contamination.
        tid2, _, _ = EX.run_task(self.db, "research the auth subsystem",
                                 self.checkout, inv, self.pol, self.launcher,
                                 allow_supervised_read_only=True, **capacity_kwargs())
        TS.record_attempt(self.db, tid2, "att-drill-racer", "research", "research",
                          "antigravity", "gpt-5.5")
        TS.record_attempt(self.db, tid2, "att-drill-racer-2", "research", "research",
                          "antigravity", "gpt-5.5")
        racer1 = "att-drill-racer"

        def racer_admission(admission_id, attempt_id):
            record = valid_admission(tid2, attempt_id)
            record["id"] = admission_id
            record["lineage_id"] = "adl-" + admission_id
            record["model"] = "gpt-5.5"
            record["family"] = "openai"
            record["role"] = "research"
            record["quota_group"] = "gpt-group"
            # headroom fits exactly one 0.1 charge — the first reservation
            # consumes it, so the second admission must lose the race
            for window, fraction in {"5h": 0.12, "weekly": 0.8}.items():
                record["windows"][window]["remaining_fraction"] = fraction
            return record

        first_rec = racer_admission("adm-drill-1", racer1)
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
        # exactly one admission wins the race — never both, never zero validly
        self.assertEqual(len(results), 1,
                         f"concurrent same-group admissions must serialize: {results} {errors}")
        self.assertEqual(len(errors), 1)
        self.assertTrue(any("insufficient" in b for b in getattr(errors[0], "blockers", []))
                        or "exclusive" in str(errors[0]) or "active" in str(errors[0]),
                        f"loser must see capacity truth, not a crash: {errors[0]}")
        charged = self.db.execute(
            "SELECT COUNT(*) c FROM capacity_reservations WHERE attempt_id IN (?,?)",
            (racer1, "att-drill-racer-2")).fetchone()["c"]
        self.assertEqual(charged, 2, "exactly one winner charges its two windows, never both")

        # ── Act 5: the replacement also exhausts — only same-group alternatives
        # remain, so the failover decision defers instead of retrying ──
        repl_row = self.latest_attempt(tid)
        repl_evidence = json.loads(repl_row["evidence"])
        self.write_stream(repl_evidence, [agy_init_event(self.checkout, model="claude-opus-5-5-high"),
                                          agy_result_error(REAL_EXHAUSTION_ERROR)])
        action, detail = self.resume_drill(tid, terminal_probe=probe_state("running"))
        self.assertEqual(action, "capacity-exhausted", detail)
        # failover index 2 is within the configured bound of 2, so the failover
        # decision is taken — but every remaining alternative shares the
        # quarantined gemini group, so admission defers
        action, detail = self.resume_drill(tid, terminal_probe=probe_state("running"))
        self.assertNotEqual(action, "dispatched", detail)
        task = TS.get_task(self.db, tid)
        self.assertIn(task["state"], ("deferred", "waiting_user"),
                      "same-group-only alternatives must defer: " + task["next_action"])
        # strict count, not a model filter: the drill world is deterministic,
        # so ANY third launch — especially gemini-4-flash in the quarantined
        # group — must fail here. A model filter would blind the test to the
        # exact violation it exists to catch.
        self.assertEqual(len(self.launched), 2,
                         "no third drill worker ever launches into the quarantined group: "
                         + str([l["model"] for l in self.launched]))
        self.assertNotIn("gemini-4-flash", [l["model"] for l in self.launched],
                         "the same-group alternative must never launch")
        # the deferral is stable across further passes — no retry storm
        for _ in range(2):
            self.resume_drill(tid, terminal_probe=probe_state("running"))
        self.assertEqual(len(self.launched), 2,
                         "the deferral is stable: " + str([l["model"] for l in self.launched]))
        # corrections never moved through the whole drill
        task = TS.get_task(self.db, tid)
        self.assertEqual(task["corrections_total"], 0)
        self.assertEqual(task["failure_counts"], {})


if __name__ == "__main__":
    unittest.main()
