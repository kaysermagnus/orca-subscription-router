"""Terminal-outcome normalization: fake stream/process/session evidence only."""

import json
import os
import tempfile
import time
import unittest

from subr import terminal as TM


REAL_EXHAUSTION_ERROR = ("5-hour third-party usage limit reached. Switch to Gemini models "
                         "or wait for your limit to reset. Resets in 4h47m24s. "
                         "(response may be truncated)")


def init_event(cwd="/checkout", model="gemini-4-neon-high", conversation="conv-1"):
    return {"event": "init", "conversation_id": conversation,
            "init": {"cwd": cwd, "model": model, "permission_mode": "request-review", "tools": []}}


def result_success(usage=None):
    return {"event": "result", "result": {
        "conversation_id": "conv-1", "status": "SUCCESS", "response": "done",
        "num_turns": 3, "duration_seconds": 42.0,
        "usage": usage or {"input_tokens": 1000, "output_tokens": 200,
                           "thinking_tokens": 50, "cache_read_tokens": 0, "total_tokens": 1200}}}


def result_error(error, finished="error"):
    return {"event": "result", "result": {
        "conversation_id": "conv-1", "status": "ERROR", "error": error,
        "finished_reason": finished, "response": "", "num_turns": 1, "duration_seconds": 10.0,
        "usage": {"input_tokens": 500, "output_tokens": 10, "thinking_tokens": 0,
                  "cache_read_tokens": 0, "total_tokens": 510}}}


def tool_step(name, index=5, state="DONE"):
    return {"event": "step_update", "step_update": {
        "conversation_id": "conv-1", "step_index": index, "state": state,
        "step_type": "tool", "tool_name": name, "tool_info": {"name": name, "parameters": {}}}}


def usage_step(index=2):
    return {"event": "step_update", "step_update": {
        "conversation_id": "conv-1", "step_index": index, "state": "DONE",
        "step_type": "agent_response", "duration_seconds": 3.0,
        "usage": {"input_tokens": 100, "output_tokens": 20, "thinking_tokens": 5,
                  "cache_read_tokens": 0, "total_tokens": 120}}}


class TerminalCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def write_stream(self, events, name="stream.jsonl", raw_lines=None):
        path = os.path.join(self.tmp, name)
        with open(path, "w") as f:
            for event in events:
                f.write(json.dumps(event) + "\n")
            for line in (raw_lines or []):
                f.write(line + "\n")
        return path

    def row(self):
        return {"id": "att-1", "agent": "antigravity", "model": "gemini-4-neon"}

    def evidence(self, stream, handle="term_fake"):
        return {"receipt": {"handle": handle, "runtime_pin": {
            "method": "agy-stream-json-init", "status": "verified",
            "pin": "gemini-4-neon-high", "stream_log": stream}}}

    def probe(self, state, **extra):
        def fn(receipt, evidence, checkout):
            return {"state": state, **extra}
        return fn


class TestErrorClassification(TerminalCase):
    def test_resource_exhausted_literal_is_usage_limit(self):
        result = TM.classify_provider_error("googleapi: Error 429: RESOURCE_EXHAUSTED quota")
        self.assertEqual(result["class"], "usage-limit")

    def test_real_observed_exhaustion_shape_is_usage_limit_with_reset_evidence(self):
        result = TM.classify_provider_error(REAL_EXHAUSTION_ERROR)
        self.assertEqual(result["class"], "usage-limit")
        self.assertEqual(result["reset_evidence"], "Resets in 4h47m24s")
        self.assertIn("5-hour", result["window_evidence"])

    def test_bare_429_is_generic_not_exhaustion(self):
        for text in ("HTTP 429 from provider", "429 too many requests",
                     "rate limit exceeded, try again"):
            with self.subTest(text=text):
                result = TM.classify_provider_error(text)
                self.assertEqual(result["class"], "generic")
                self.assertTrue(result["rate_limited"])

    def test_429_with_explicit_quota_exhaustion_is_usage_limit(self):
        result = TM.classify_provider_error("error 429: quota exhausted for this window")
        self.assertEqual(result["class"], "usage-limit")

    def test_generic_error_is_generic(self):
        result = TM.classify_provider_error("model output was cut off unexpectedly")
        self.assertEqual(result["class"], "generic")
        self.assertFalse(result["rate_limited"])

    def test_empty_and_nonstring_errors_are_unclassified(self):
        self.assertIsNone(TM.classify_provider_error(""))
        self.assertIsNone(TM.classify_provider_error(None))


class TestAgyStreamScan(TerminalCase):
    def test_success_after_init_extracts_usage_and_terminal(self):
        path = self.write_stream([init_event(), usage_step(), result_success()])
        scan = TM.scan_agy_stream(path)
        self.assertIsNotNone(scan["terminal"])
        self.assertEqual(scan["terminal"]["status"], "SUCCESS")
        self.assertEqual(scan["usage"]["input_tokens"], 1000)
        self.assertEqual(scan["usage"]["total_tokens"], 1200)
        self.assertTrue(scan["partial_usage_observed"])
        self.assertEqual(scan["conversation_id"], "conv-1")
        self.assertTrue(scan["init_seen"])

    def test_terminal_result_after_init_is_found(self):
        events = [init_event()] + [usage_step(i) for i in range(2, 40)] + [result_error("boom")]
        path = self.write_stream(events)
        scan = TM.scan_agy_stream(path)
        self.assertIsNotNone(scan["terminal"])
        self.assertEqual(scan["terminal"]["error"], "boom")

    def test_malformed_lines_are_counted_never_trusted(self):
        path = self.write_stream([init_event()], raw_lines=[
            "{not json", '{"event": "result", "result": {"status": "SUCC',
            '[1,2,3]', json.dumps({"event": "result", "result": "string-not-dict"})])
        scan = TM.scan_agy_stream(path)
        self.assertIsNone(scan["terminal"])
        self.assertGreaterEqual(scan["malformed_events"], 3)

    def test_mutating_actions_exclude_readonly_allowlist(self):
        path = self.write_stream([
            init_event(), tool_step("read_file"), tool_step("write_file"),
            tool_step("run_command"), tool_step("grep_search"), tool_step("mystery_future_tool"),
            result_success()])
        scan = TM.scan_agy_stream(path)
        tools = [a["tool"] for a in scan["mutating_actions"]]
        self.assertIn("write_file", tools)
        self.assertIn("run_command", tools)
        self.assertIn("mystery_future_tool", tools)
        self.assertNotIn("read_file", tools)
        self.assertNotIn("grep_search", tools)

    def test_missing_stream_is_absent_not_crash(self):
        scan = TM.scan_agy_stream(os.path.join(self.tmp, "nope.jsonl"))
        self.assertFalse(scan["present"])
        self.assertIsNone(scan["terminal"])

    def test_invalid_usage_counters_are_dropped(self):
        bad = result_success(usage={"input_tokens": "lots", "output_tokens": True, "total_tokens": 5})
        path = self.write_stream([init_event(), bad])
        scan = TM.scan_agy_stream(path)
        self.assertEqual(scan["usage"], {"total_tokens": 5})


class TestAgyTerminalOutcome(TerminalCase):
    def normalize(self, events, probe_state="running", **probe_extra):
        path = self.write_stream(events)
        return TM.normalize_terminal_outcome(
            "antigravity", self.row(), self.evidence(path), "/checkout",
            process_probe=self.probe(probe_state, **probe_extra), now=time.time())

    def test_init_then_success_is_succeeded(self):
        outcome = self.normalize([init_event(), result_success()])
        self.assertEqual(outcome["outcome"], "succeeded")
        self.assertIsNotNone(outcome["terminal_ts"])
        self.assertEqual(outcome["usage"]["input_tokens"], 1000)

    def test_init_then_generic_error_is_failed(self):
        outcome = self.normalize([init_event(), result_error("provider exploded")])
        self.assertEqual(outcome["outcome"], "failed")
        self.assertEqual(outcome["error_class"], "generic")

    def test_init_then_usage_limit_error_is_capacity_exhausted(self):
        outcome = self.normalize([init_event(), result_error(REAL_EXHAUSTION_ERROR)])
        self.assertEqual(outcome["outcome"], "capacity-exhausted")
        self.assertEqual(outcome["error_class"], "usage-limit")
        self.assertEqual(outcome["reset_evidence"], "Resets in 4h47m24s")
        self.assertIn("5-hour", outcome["window_evidence"])
        self.assertEqual(outcome["usage"]["input_tokens"], 500)

    def test_bare_429_error_is_failed_not_exhausted(self):
        outcome = self.normalize([init_event(), result_error("HTTP 429 slow down")])
        self.assertEqual(outcome["outcome"], "failed")
        self.assertNotEqual(outcome.get("error_class"), "usage-limit")

    def test_no_terminal_event_with_live_process_is_running(self):
        outcome = self.normalize([init_event(), usage_step()], probe_state="running")
        self.assertEqual(outcome["outcome"], "running")

    def test_no_terminal_event_with_exited_process_is_unwitnessed_failure(self):
        outcome = self.normalize([init_event(), usage_step()], probe_state="exited")
        self.assertEqual(outcome["outcome"], "failed")
        self.assertEqual(outcome["error_class"], "unwitnessed-exit")

    def test_no_terminal_event_with_unknown_process_is_ambiguous(self):
        outcome = self.normalize([init_event()], probe_state="unknown",
                                 reason="terminal handle missing")
        self.assertEqual(outcome["outcome"], "ambiguous")
        self.assertIn("terminal handle missing", outcome["detail"])

    def test_terminal_stream_evidence_never_waits_on_process_probe(self):
        path = self.write_stream([init_event(), result_success()])
        def exploding_probe(receipt, evidence, checkout):
            raise AssertionError("process probe must not run for stream-terminal workers")
        outcome = TM.normalize_terminal_outcome(
            "antigravity", self.row(), self.evidence(path), "/checkout",
            process_probe=exploding_probe, now=time.time())
        self.assertEqual(outcome["outcome"], "succeeded")

    def test_broken_probe_is_ambiguous_never_death(self):
        def broken(receipt, evidence, checkout):
            raise RuntimeError("orca exploded")
        path = self.write_stream([init_event()])
        outcome = TM.normalize_terminal_outcome(
            "antigravity", self.row(), self.evidence(path), "/checkout",
            process_probe=broken, now=time.time())
        self.assertEqual(outcome["outcome"], "ambiguous")

    def test_malformed_only_stream_with_exited_process_is_unwitnessed_failure(self):
        path = self.write_stream([], raw_lines=["{garbage", "more garbage{"])
        outcome = TM.normalize_terminal_outcome(
            "antigravity", self.row(), self.evidence(path), "/checkout",
            process_probe=self.probe("exited"), now=time.time())
        self.assertEqual(outcome["outcome"], "failed")
        self.assertEqual(outcome["error_class"], "unwitnessed-exit")
        self.assertGreaterEqual(outcome["malformed_events"], 2)

    def test_error_before_init_is_still_terminal_evidence(self):
        outcome = self.normalize([result_error(REAL_EXHAUSTION_ERROR)])
        self.assertEqual(outcome["outcome"], "capacity-exhausted")


class TestDevinTerminalOutcome(TerminalCase):
    def devin_evidence(self, session="sess-1"):
        return {"receipt": {"handle": "term_fake", "runtime_pin": {
            "method": "devin-session-db", "status": "verified",
            "pin": "swe-2-1-high", "session_id": session,
            "working_directory": "/checkout"}}}

    def row(self):
        return {"id": "att-1", "agent": "devin", "model": "swe-2-1-high"}

    def normalize(self, probe_state, session=None, prior=None, now=None, **probe_extra):
        now = time.time() if now is None else now
        def probe(receipt, evidence, checkout):
            return {"state": probe_state, **probe_extra}
        def session_probe(receipt, evidence):
            return session
        return TM.normalize_terminal_outcome(
            "devin", self.row(), self.devin_evidence(), "/checkout",
            process_probe=probe, session_probe=session_probe, now=now,
            prior_observation=prior)

    def test_live_process_is_running(self):
        outcome = self.normalize("running")
        self.assertEqual(outcome["outcome"], "running")

    def test_exited_process_is_terminal_failure(self):
        outcome = self.normalize("exited")
        self.assertEqual(outcome["outcome"], "failed")
        self.assertEqual(outcome["error_class"], "process-exit")
        self.assertIsNotNone(outcome.get("exit_observed_ts"))

    def test_unknown_process_is_ambiguous(self):
        outcome = self.normalize("unknown", reason="terminal gone")
        self.assertEqual(outcome["outcome"], "ambiguous")

    def test_session_activity_postdating_exit_observation_is_contradictory(self):
        # exit was first observed at t=100; session activity at t=150 contradicts the death proof
        outcome = self.normalize(
            "exited", session={"session_id": "sess-1", "last_activity_at": 150.0},
            prior={"exit_observed_ts": 100.0}, now=200.0)
        self.assertEqual(outcome["outcome"], "ambiguous")
        self.assertIn("inconsistent", outcome["detail"])

    def test_session_activity_before_exit_observation_is_consistent(self):
        outcome = self.normalize(
            "exited", session={"session_id": "sess-1", "last_activity_at": 90.0},
            prior={"exit_observed_ts": 100.0}, now=200.0)
        self.assertEqual(outcome["outcome"], "failed")

    def test_first_exit_observation_uses_current_time(self):
        outcome = self.normalize("exited", session={"session_id": "sess-1", "last_activity_at": 90.0},
                                 now=200.0)
        self.assertEqual(outcome["outcome"], "failed")
        self.assertEqual(outcome["exit_observed_ts"], 200.0)

    def test_prior_observation_is_preserved_across_resumes(self):
        outcome = self.normalize("exited", prior={"exit_observed_ts": 100.0}, now=200.0)
        self.assertEqual(outcome["exit_observed_ts"], 100.0)

    def test_missing_session_evidence_does_not_contradict(self):
        outcome = self.normalize("exited", session=None)
        self.assertEqual(outcome["outcome"], "failed")

    def test_broken_session_probe_does_not_crash(self):
        def probe(receipt, evidence, checkout):
            return {"state": "exited"}
        def broken_session(receipt, evidence):
            raise RuntimeError("db gone")
        outcome = TM.normalize_terminal_outcome(
            "devin", self.row(), self.devin_evidence(), "/checkout",
            process_probe=probe, session_probe=broken_session, now=time.time())
        self.assertEqual(outcome["outcome"], "failed")

    def test_unsupported_agent_is_ambiguous(self):
        outcome = TM.normalize_terminal_outcome(
            "claude-code", {"id": "a", "agent": "claude-code"}, {}, "/checkout",
            process_probe=lambda *a: {"state": "running"}, now=time.time())
        self.assertEqual(outcome["outcome"], "ambiguous")


class TestObservedFailureShape(TerminalCase):
    """Regression: verified init followed by ERROR and no artifact must not wait forever."""

    def test_verified_init_then_error_is_terminal_not_running(self):
        path = self.write_stream([init_event(), usage_step(), result_error(REAL_EXHAUSTION_ERROR)])
        outcome = TM.normalize_terminal_outcome(
            "antigravity", self.row(), self.evidence(path), "/checkout",
            process_probe=self.probe("running"), now=time.time())
        self.assertIn(outcome["outcome"], ("failed", "capacity-exhausted"))
        self.assertNotEqual(outcome["outcome"], "running")
        self.assertNotEqual(outcome["outcome"], "ambiguous")


if __name__ == "__main__":
    unittest.main()
