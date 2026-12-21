"""Memory-release equivalence (memory spec task 5.2): execution with memory
inert matches the pre-memory behavior exactly — verified through the real
dispatch machinery end to end.

What "exactly" means here, and why the proof is shaped this way:

- memory can reach the worker-facing brief through exactly one channel:
  evidence["history"], written only when recall produces non-empty text
  (subr/execute.py) and consumed only as a non-mandatory final section
  (subr/contexts.py). assemble_brief is a pure function of its inputs, so if
  the evidence keys are the pre-memory set, the brief is byte-identical to
  the pre-memory brief by construction. These tests verify the load-bearing
  premise empirically at every assembly of a full task lifecycle rather than
  asserting the conclusion.
- briefs carry no run-specific content (no attempt ids, task ids or tmp
  paths — verified empirically while building this module), so byte
  comparison across independent harness runs is exact, not canonicalized.
- recall metadata in attempt evidence is coordinator-side observability the
  spec REQUIRES ("Selected lesson IDs, omissions, retrieval source and token
  estimates SHALL be recorded") — additive evidence keys are not behavior.
  Behavior is what the worker receives and how execution proceeds; both runs
  here reach state=complete through the identical phase sequence.

Fake launchers only — this module never launches a live worker.
"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from unittest.mock import patch

from subr import memory as MEM
from subr import contexts
from subr import execute as EX
from subr import taskstore as TS

from tests.test_execute import ExecCase, supervised_resume

TASK_TEXT = "implement zqequiv probe feature for lifecycle"
DRIVE_PHASES = ("research", "plan", "implement", "validate", "review", "correct")


def drive_lifecycle(h):
    """Drive a medium task to completion through the real phase machinery,
    capturing (brief_text, evidence_keys) per assembled role. Returns
    (task_id, captures, final_state)."""
    captures = {}
    real = contexts.assemble_brief

    def spy(task, role, evidence=None, **kw):
        out = real(task, role, evidence, **kw)
        captures[role] = {"brief": out["text"], "keys": sorted((evidence or {}).keys())}
        return out

    with patch.object(contexts, "assemble_brief", spy):
        tid, action, detail = h.start(TASK_TEXT)
        assert action == "dispatched", detail
        task = TS.get_task(h.db, tid)
        guard = 0
        while task["state"] not in ("complete", "abandoned", "blocked", "deferred") and guard < 30:
            if task["state"] == "waiting_user":
                EX.approve(h.db, task, actor="test")
                task = TS.get_task(h.db, tid)
                continue
            phase = task["phase"]
            if phase not in DRIVE_PHASES:
                break
            h.artifact(task, phase)
            supervised_resume(h.db, task, h.checkout, h.inv, h.pol, h.launcher)
            task = TS.get_task(h.db, tid)
            guard += 1
    return tid, captures, TS.get_task(h.db, tid)["state"]


def recall_meta_rows(db, tid):
    rows = db.execute(
        "SELECT evidence FROM attempts WHERE task_id=? ORDER BY started_ts", (tid,)).fetchall()
    return [json.loads(r["evidence"]).get("recall") for r in rows]


class TestMemoryInertEquivalence(unittest.TestCase):
    """5.2 exact: memory-inert execution is indistinguishable from memory-
    broken execution at every worker-facing surface, and neither carries any
    memory-derived content — the two states that both must equal pre-memory
    behavior (nothing to say, and nothing sayable)."""

    def setUp(self):
        self._harnesses = []

    def tearDown(self):
        for h in self._harnesses:
            h.tearDown()

    def harness(self):
        h = ExecCase(methodName="run")
        h.setUp()
        self._harnesses.append(h)
        return h

    def drive(self, break_recall=False, seed_lesson=False):
        h = self.harness()
        if seed_lesson:
            repo = TS.resolve_repo(h.db, h.checkout)
            MEM.record_lesson(
                h.db, "repository", repo, "fix",
                "zqequiv probe feature lifecycle verified lesson for the probe feature",
                evidence_ref="attempt:seed-equiv", actor="test")
        if break_recall:
            with patch.object(MEM, "recall_lessons",
                              side_effect=RuntimeError("memory layer down")):
                tid, captures, final = drive_lifecycle(h)
        else:
            tid, captures, final = drive_lifecycle(h)
        return h, tid, captures, final

    def test_inert_memory_matches_broken_memory_at_every_phase(self):
        hA, tidA, capA, finalA = self.drive()
        hB, tidB, capB, finalB = self.drive(break_recall=True)
        self.assertEqual(finalA, "complete", f"driver premise: empty-memory run completes ({finalA})")
        self.assertEqual(finalB, "complete",
                         "a broken memory layer never blocks execution — the degradation IS the report")
        self.assertEqual(sorted(capA), sorted(capB),
                         "both runs assemble the same phase sequence")
        self.assertEqual(sorted(capA), ["implement", "plan", "research", "review"],
                         "driver premise: the fixture exercises the full medium-level matrix")
        for role in sorted(capA):
            self.assertEqual(capA[role]["keys"], capB[role]["keys"],
                             f"{role}: memory state never changes the evidence-key shape")
            self.assertNotIn("history", capA[role]["keys"],
                             f"{role}: the load-bearing premise — memory's only brief channel "
                             "stays closed when memory has nothing to say")
            self.assertEqual(capA[role]["brief"], capB[role]["brief"],
                             f"{role}: byte-identical worker-facing brief across memory states")

    def test_inert_memory_records_honest_empty_recall_observability(self):
        # the additive evidence distinction: recall RAN and reported empty —
        # the test above never passes because memory simply never executed
        h, tid, captures, final = self.drive()
        metas = [m for m in recall_meta_rows(h.db, tid) if m is not None]
        self.assertTrue(metas, "recall metadata is recorded at dispatch — non-vacuity premise")
        for meta in metas:
            self.assertEqual(meta["recall_selected_ids"], [])
            self.assertEqual(meta["token_estimate"], 0)
            self.assertFalse(meta["brief_section_included"],
                             "nothing was delivered to the brief — recorded as nothing delivered")
        self.assertTrue(any("empty rather than padded" in (m.get("detail") or "") for m in metas),
                        "empty recall is recorded as empty, per the spec's no-padding scenario")

    def test_broken_memory_records_degradation_without_blocking(self):
        h, tid, captures, final = self.drive(break_recall=True)
        self.assertEqual(final, "complete")
        metas = [m for m in recall_meta_rows(h.db, tid) if m is not None]
        self.assertTrue(metas, "the degradation is evidence, recorded rather than absent")
        self.assertTrue(all(m["source"] == "error" for m in metas),
                        "a raising memory layer degrades to source=error at every dispatch")
        self.assertTrue(all("recall degraded" in (m.get("detail") or "") for m in metas))
        task = TS.get_task(h.db, tid)
        self.assertEqual(task["corrections_total"], 0,
                         "memory trouble never consumes correction budget — advisory means advisory")

    def test_control_seeded_lesson_reaches_the_brief_proving_discrimination(self):
        # non-vacuity control: when memory DOES have a matching lesson, the
        # brief must differ — otherwise the byte comparisons above compare
        # nothing. the lesson shares the task text's distinctive content terms.
        hC, tidC, capC, finalC = self.drive(seed_lesson=True)
        hA, tidA, capA, finalA = self.drive()
        differing = [role for role in sorted(capC)
                     if capC[role]["brief"] != capA.get(role, {}).get("brief")]
        self.assertTrue(differing,
                        "control premise: a matching memory lesson visibly changes at least one "
                        "phase brief — the byte comparisons discriminate memory presence")
        history_keys = [role for role in sorted(capC) if "history" in capC[role]["keys"]]
        self.assertEqual(sorted(differing), sorted(history_keys),
                         "every byte difference is exactly the history channel — nothing else "
                         "in the pipeline can see memory at all")
        for role in history_keys:
            self.assertIn("zqequiv probe feature lifecycle verified lesson", capC[role]["brief"],
                          f"{role}: the delivered content is the lesson, through the brief")


if __name__ == "__main__":
    unittest.main()
