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
  paths — verified empirically while building this module) on the assembly
  path this fixture exercises, so byte comparison across independent harness
  runs is exact, not canonicalized. Scope boundary, stated honestly: the
  fixture drives a medium-level lifecycle — metered frontier admission,
  correction/diagnose loops and the review diff-overflow re-assembly path
  (which embeds a run-specific diff reference path in the brief,
  subr/execute.py) never fire. The structural half of the proof — the
  single-channel analysis — is machinery-level and role-independent; the
  fixture spot-verifies the load-bearing premise at the four roles the
  medium matrix actually dispatches.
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
from subr import taskstore as TS

from tests.test_execute import ExecCase, supervised_resume

TASK_TEXT = "implement zqequiv probe feature for lifecycle"
# the real worker-dispatched phases; 'checks' is coordinator-internal and never
# rests, and no phase named 'validate' exists — an earlier draft listed one and
# the loop silently never matched it, which is exactly why this list is asserted
# against reality by the completion premise below
DRIVE_PHASES = ("research", "plan", "implement", "review", "correct")


def drive_lifecycle(h):
    """Drive a medium task to completion through the real phase machinery,
    capturing (brief_text, evidence_keys) per assembled role. Returns
    (task_id, captures, final_state)."""
    captures = []
    real = contexts.assemble_brief

    def spy(task, role, evidence=None, **kw):
        out = real(task, role, evidence, **kw)
        captures.append({"role": role, "brief": out["text"],
                         "keys": sorted((evidence or {}).keys())})
        return out

    with patch.object(contexts, "assemble_brief", spy):
        tid, action, detail = h.start(TASK_TEXT)
        assert action == "dispatched", detail
        task = TS.get_task(h.db, tid)
        guard = 0
        while task["state"] not in ("complete", "abandoned", "blocked", "deferred") and guard < 30:
            if task["state"] == "waiting_user":
                raise AssertionError(
                    "driver premise broken: the medium fixture reached an approval gate "
                    f"({task['next_action']}) — capacity or level drifted; approve through "
                    "TS.approve_plan/TS.approve_capacity deliberately rather than letting "
                    "the driver paper over it")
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
        # LIFO, always: nested harnesses layer env overrides and monkeypatches,
        # and undoing them in setup order corrupts the chain — FIFO leaves
        # SUBR_HOME pointing at a stale tmpdir and write_sandbox_available
        # permanently mocked for every later test in the process (verified
        # empirically: frontier review round 1, finding 0)
        for h in reversed(self._harnesses):
            h.tearDown()
        self._harnesses.clear()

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

    @staticmethod
    def roles(captures):
        return [c["role"] for c in captures]

    def test_inert_memory_matches_broken_memory_at_every_phase(self):
        # the strongest isolation shape: run A's memory is empty (nothing to
        # say) while run B's memory is POPULATED but unreachable (nothing
        # sayable) — both must produce the pre-memory surface exactly
        hA, tidA, capA, finalA = self.drive()
        hB, tidB, capB, finalB = self.drive(break_recall=True, seed_lesson=True)
        self.assertEqual(finalA, "complete", f"driver premise: empty-memory run completes ({finalA})")
        self.assertEqual(finalB, "complete",
                         "a broken memory layer never blocks execution — the degradation IS the report")
        self.assertEqual(self.roles(capA), ["research", "plan", "implement", "review"],
                         "driver premise: the fixture exercises the full medium-level matrix in order")
        self.assertEqual(self.roles(capA), self.roles(capB),
                         "memory state never changes the dispatch sequence itself")
        self.assertEqual(len(capA), len(capB))
        for i, (a, b) in enumerate(zip(capA, capB)):
            role = a["role"]
            self.assertEqual(a["keys"], b["keys"],
                             f"{role}#{i}: memory state never changes the evidence-key shape")
            self.assertNotIn("history", a["keys"],
                             f"{role}#{i}: the load-bearing premise — memory's only brief channel "
                             "stays closed when memory has nothing to say")
            self.assertNotIn("history", b["keys"],
                             f"{role}#{i}: even a POPULATED memory cannot reach the brief "
                             "when the recall layer is down")
            self.assertEqual(a["brief"], b["brief"],
                             f"{role}#{i}: byte-identical worker-facing brief across memory states")
        # launcher-level parity: the brief comparisons cover content; this
        # covers the dispatch itself — memory state never changes which
        # agent/model runs, in what order, or under what read-only constraint
        self.assertEqual(len(hA.launched), len(capA),
                         "driver premise: one launch per worker-dispatched phase in run A")
        self.assertEqual(len(hB.launched), len(capB),
                         "driver premise: one launch per worker-dispatched phase in run B")
        dispatchA = [(l["agent"], l["model"], l["metadata"].get("read_only")) for l in hA.launched]
        dispatchB = [(l["agent"], l["model"], l["metadata"].get("read_only")) for l in hB.launched]
        self.assertEqual(dispatchA, dispatchB,
                         "memory state never changes the workforce itself — same agents, same "
                         "models, same order, same constraints")

    def test_inert_memory_records_honest_empty_recall_observability(self):
        # the additive evidence distinction: recall RAN and reported empty —
        # the test above never passes because memory simply never executed.
        # per-dispatch completeness: every worker dispatch records recall
        # metadata, none silently drops it, none degrades in the healthy run
        h, tid, captures, final = self.drive()
        self.assertEqual(final, "complete", "driver premise")
        metas = [m for m in recall_meta_rows(h.db, tid) if m is not None]
        self.assertEqual(len(metas), len(captures),
                         f"every one of the {len(captures)} worker dispatches records recall "
                         "metadata — a silently dropped record is exactly the dishonesty "
                         "the spec's recording requirement exists to catch")
        for meta in metas:
            self.assertEqual(meta["source"], "fts5",
                             "healthy empty recall reports its real source, never error")
            self.assertEqual(meta["recall_selected_ids"], [])
            self.assertEqual(meta["token_estimate"], 0)
            self.assertFalse(meta["brief_section_included"],
                             "nothing was delivered to the brief — recorded as nothing delivered")
            self.assertIn("empty rather than padded", meta.get("detail") or "",
                          "every empty recall is recorded as empty, per the no-padding scenario")

    def test_broken_memory_records_degradation_without_blocking(self):
        h, tid, captures, final = self.drive(break_recall=True)
        self.assertEqual(final, "complete")
        metas = [m for m in recall_meta_rows(h.db, tid) if m is not None]
        self.assertEqual(len(metas), len(captures),
                         "every dispatch records the degradation — a missing record would "
                         "hide the outage exactly where it happened")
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
        self.assertEqual(finalC, "complete", f"driver premise: seeded run completes ({finalC})")
        self.assertEqual(finalA, "complete", f"driver premise: empty run completes ({finalA})")
        self.assertEqual(self.roles(capC), self.roles(capA),
                         "control premise: both runs drive the identical dispatch sequence")
        differing, history_roles = [], []
        for i, (c, a) in enumerate(zip(capC, capA)):
            if c["brief"] != a["brief"]:
                differing.append(c["role"])
            if "history" in c["keys"]:
                history_roles.append(c["role"])
        self.assertTrue(differing,
                        "control premise: a matching memory lesson visibly changes at least one "
                        "phase brief — the byte comparisons discriminate memory presence")
        self.assertEqual(sorted(differing), sorted(history_roles),
                         "every byte difference is exactly the history channel — nothing else "
                         "in the pipeline can see memory at all")
        for i, (c, a) in enumerate(zip(capC, capA)):
            if "history" not in c["keys"]:
                continue
            role = c["role"]
            self.assertIn("zqequiv probe feature lifecycle verified lesson", c["brief"],
                          f"{role}#{i}: the delivered content is the lesson, through the brief")
            # non-history byte invariance, exact rather than role-name-level:
            # stripping the trailing history section must reproduce the
            # memory-free brief byte for byte, and the evidence keys must
            # differ by the history key alone
            stripped = c["brief"].partition("\n\n## history\n")[0]
            self.assertNotEqual(stripped, c["brief"],
                                f"{role}#{i}: strip premise — the history section header is "
                                "present in the rendered brief, or the partition proves nothing")
            self.assertEqual(stripped, a["brief"],
                             f"{role}#{i}: everything outside the history section is "
                             "byte-identical to the memory-free brief")
            self.assertEqual([k for k in c["keys"] if k != "history"], a["keys"],
                             f"{role}#{i}: the evidence-key shape differs by the history key alone")


if __name__ == "__main__":
    unittest.main()
