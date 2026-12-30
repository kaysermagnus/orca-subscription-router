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

    def test_inflight_mutating_step_without_done_is_still_evidence(self):
        active_write = {"event": "step_update", "step_update": {
            "conversation_id": "conv-1", "step_index": 9, "state": "ACTIVE",
            "step_type": "tool", "tool_name": "write_file", "tool_info": {"name": "write_file"}}}
        path = self.write_stream([init_event(), active_write])
        scan = TM.scan_agy_stream(path)
        tools = [a["tool"] for a in scan["mutating_actions"]]
        self.assertIn("write_file", tools)
        action = [a for a in scan["mutating_actions"] if a["tool"] == "write_file"][0]
        self.assertFalse(action["completed"])

    def test_active_then_done_step_is_counted_once(self):
        path = self.write_stream([
            init_event(), tool_step("write_file", index=9, state="ACTIVE"),
            tool_step("write_file", index=9, state="DONE"), result_success()])
        scan = TM.scan_agy_stream(path)
        writes = [a for a in scan["mutating_actions"] if a["tool"] == "write_file"]
        self.assertEqual(len(writes), 1)
        self.assertTrue(writes[0]["completed"])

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



class TestReviewDrivenRegressions(TerminalCase):
    """Regression coverage for frontier-review findings on fe63b57."""

    def test_unwitnessed_exit_terminal_ts_is_observation_not_stale_mtime(self):
        path = self.write_stream([init_event(), usage_step()])
        ancient = time.time() - 7200
        os.utime(path, (ancient, ancient))
        observed = time.time() - 5
        def probe(receipt, evidence, checkout):
            return {"state": "exited", "observed_ts": observed}
        outcome = TM.normalize_terminal_outcome(
            "antigravity", self.row(), self.evidence(path), "/checkout",
            process_probe=probe, now=time.time())
        self.assertEqual(outcome["outcome"], "failed")
        self.assertEqual(outcome["terminal_ts"], observed)
        self.assertNotEqual(outcome["terminal_ts"], ancient)

    def test_unwitnessed_exit_falls_back_to_now_without_probe_timestamp(self):
        path = self.write_stream([init_event()])
        ancient = time.time() - 7200
        os.utime(path, (ancient, ancient))
        now = time.time()
        outcome = TM.normalize_terminal_outcome(
            "antigravity", self.row(), self.evidence(path), "/checkout",
            process_probe=self.probe("exited"), now=now)
        self.assertEqual(outcome["terminal_ts"], now)

    def test_devin_legitimate_pre_exit_activity_does_not_wedge_ambiguous(self):
        # probe observes exit at T+10 (post-wait stamp); session activity at T+5
        # legitimately precedes death and must not contradict it
        def probe(receipt, evidence, checkout):
            return {"state": "exited", "observed_ts": 110.0}
        def session_probe(receipt, evidence):
            return {"session_id": "sess-1", "last_activity_at": 105.0}
        row = {"id": "att-1", "agent": "devin", "model": "swe-2-1-high"}
        evidence = {"receipt": {"handle": "term_x", "runtime_pin": {
            "method": "devin-session-db", "status": "verified", "pin": "swe-2-1-high",
            "session_id": "sess-1", "working_directory": "/checkout"}}}
        outcome = TM.normalize_terminal_outcome(
            "devin", row, evidence, "/checkout",
            process_probe=probe, session_probe=session_probe, now=100.0)
        self.assertEqual(outcome["outcome"], "failed", outcome.get("detail"))
        self.assertEqual(outcome["exit_observed_ts"], 110.0)

    def test_memory_resource_exhausted_is_generic_not_capacity(self):
        for text in ("memory resource exhausted", "file descriptor resource exhausted",
                     "Resource exhausted: cannot allocate memory"):
            with self.subTest(text=text):
                self.assertEqual(TM.classify_provider_error(text)["class"], "generic")

    def test_structured_and_prose_quota_variants_classify(self):
        for text in ("error: resource_exhausted", "quota_exceeded",
                     "insufficient_quota: buy more tokens", "exceeded your current quota",
                     "reached your usage limit for this period"):
            with self.subTest(text=text):
                self.assertEqual(TM.classify_provider_error(text)["class"], "usage-limit", text)

    def test_reset_pattern_requires_units(self):
        self.assertIsNone(TM.classify_provider_error("usage limit reached. Resets in 30")["reset_evidence"])
        result = TM.classify_provider_error("usage limit reached. Resets in 4h47m24s.")
        self.assertIn("4h47m24s", result["reset_evidence"])

    def test_nonfinite_and_negative_usage_counters_dropped(self):
        bad = result_success(usage={"input_tokens": float("nan"), "output_tokens": -5,
                                    "total_tokens": float("inf"), "cache_read_tokens": 100})
        path = self.write_stream([init_event(), bad])
        scan = TM.scan_agy_stream(path)
        self.assertEqual(scan["usage"], {"cache_read_tokens": 100})

    def test_contradictory_terminal_events_are_never_trusted(self):
        path = self.write_stream([init_event(), result_success(),
                                  result_error("boom")])
        outcome = TM.normalize_terminal_outcome(
            "antigravity", self.row(), self.evidence(path), "/checkout",
            process_probe=self.probe("running"), now=time.time())
        self.assertEqual(outcome["outcome"], "ambiguous")
        self.assertIn("contradictor", outcome["detail"])

    def test_same_status_duplicate_results_are_not_contradictory(self):
        path = self.write_stream([init_event(), result_success(), result_success()])
        outcome = TM.normalize_terminal_outcome(
            "antigravity", self.row(), self.evidence(path), "/checkout",
            process_probe=self.probe("running"), now=time.time())
        self.assertEqual(outcome["outcome"], "succeeded")

    def test_same_status_divergent_error_duplicates_are_contradictory(self):
        # capacity classification parses the error text — duplicates that
        # disagree on it corrupt failover evidence exactly like divergent usage
        first = result_error("transient crash")
        divergent = result_error("5-hour third-party usage limit reached. Resets in 4h47m24s.")
        path = self.write_stream([init_event(), first, divergent])
        scan = TM.scan_agy_stream(path)
        self.assertTrue(scan["contradictory_terminal"],
                        "error-divergent duplicates must be distrusted: the wrong "
                        "classification would misroute failover")

    def test_same_status_divergent_usage_duplicates_are_contradictory(self):
        # consumption accounting treats terminal counters as authoritative —
        # same-status duplicates that disagree on usage corrupt the evidence
        # chain exactly like differing statuses do
        first = result_success()
        divergent = result_success()
        divergent["result"]["usage"] = dict(divergent["result"]["usage"],
                                            input_tokens=999999)
        path = self.write_stream([init_event(), first, divergent])
        scan = TM.scan_agy_stream(path)
        self.assertTrue(scan["contradictory_terminal"])
        outcome = TM.normalize_terminal_outcome(
            "antigravity", self.row(), self.evidence(path), "/checkout",
            process_probe=self.probe("running"), now=time.time())
        self.assertEqual(outcome["outcome"], "ambiguous")

    def test_unnamed_tool_step_is_potentially_mutating(self):
        unnamed = {"event": "step_update", "step_update": {
            "conversation_id": "conv-1", "step_index": 4, "state": "DONE", "step_type": "tool"}}
        path = self.write_stream([init_event(), unnamed, result_success()])
        scan = TM.scan_agy_stream(path)
        tools = [a["tool"] for a in scan["mutating_actions"]]
        self.assertIn("<unnamed>", tools)

    def test_error_state_tool_step_is_mutating_evidence(self):
        path = self.write_stream([init_event(), tool_step("write_file", state="ERROR"),
                                  result_success()])
        scan = TM.scan_agy_stream(path)
        tools = [a["tool"] for a in scan["mutating_actions"]]
        self.assertIn("write_file", tools)

    def permission_denied_step(self, name="run_command", index=6, state="ERROR"):
        step = tool_step(name, index=index, state=state)
        step["step_update"]["tool_info"]["error"] = {
            "type": "TOOL_ERROR",
            "message": ("permission check failed for command \"git status\": "
                        "Permission denied for command(git status). "
                        "Matches user-configured deny rule."),
        }
        return step

    def test_pre_execution_permission_denied_tool_is_not_mutating_evidence(self):
        """Regression: a command denied by the permission engine never ran;
        counting it as mutation blocks proven zero-effect recovery."""
        path = self.write_stream([
            init_event(),
            tool_step("run_command", index=6, state="ACTIVE"),
            self.permission_denied_step("run_command", index=6),
            result_success()])
        scan = TM.scan_agy_stream(path)
        self.assertEqual(scan["mutating_actions"], [])
        denied = [a["tool"] for a in scan["permission_denied_actions"]]
        self.assertEqual(denied, ["run_command"])

    def test_completed_then_denied_duplicate_remains_mutating_evidence(self):
        """A denial only proves non-effect when no completed execution for the
        same step exists; contradictory ordering must stay conservative."""
        path = self.write_stream([
            init_event(),
            tool_step("run_command", index=6, state="DONE"),
            self.permission_denied_step("run_command", index=6),
            result_success()])
        scan = TM.scan_agy_stream(path)
        tools = [a["tool"] for a in scan["mutating_actions"]]
        self.assertIn("run_command", tools)

    def test_unknown_future_tool_denial_remains_mutating_evidence(self):
        """Unknown future tools fail closed even if their error text resembles
        the current permission engine's pre-execution denial."""
        path = self.write_stream([
            init_event(),
            tool_step("mystery_future_tool", index=6, state="ACTIVE"),
            self.permission_denied_step("mystery_future_tool", index=6),
            result_success()])
        scan = TM.scan_agy_stream(path)
        self.assertIn("mystery_future_tool", [a["tool"] for a in scan["mutating_actions"]])
        self.assertEqual(scan["permission_denied_actions"], [])

    def test_generic_error_then_denial_remains_sticky_mutating_evidence(self):
        """A later denial-shaped event cannot erase an earlier generic error
        for the same step identity."""
        path = self.write_stream([
            init_event(),
            tool_step("run_command", index=6, state="ERROR"),
            self.permission_denied_step("run_command", index=6),
            result_success()])
        scan = TM.scan_agy_stream(path)
        self.assertIn("run_command", [a["tool"] for a in scan["mutating_actions"]])
        self.assertEqual(scan["permission_denied_actions"], [])

    def test_malformed_step_identity_denial_remains_mutating_evidence(self):
        step = self.permission_denied_step("run_command", index=6)
        step["step_update"]["step_index"] = [6]
        path = self.write_stream([init_event(), step, result_success()])
        scan = TM.scan_agy_stream(path)
        self.assertIn("run_command", [a["tool"] for a in scan["mutating_actions"]])
        self.assertEqual(scan["permission_denied_actions"], [])

    def test_unanchored_permission_text_is_not_preexecution_evidence(self):
        step = self.permission_denied_step("run_command", index=6)
        err = step["step_update"]["tool_info"]["error"]
        err["message"] = ("command stderr contained: " + err["message"])
        path = self.write_stream([init_event(), step, result_success()])
        scan = TM.scan_agy_stream(path)
        self.assertIn("run_command", [a["tool"] for a in scan["mutating_actions"]])
        self.assertEqual(scan["permission_denied_actions"], [])



class TestSecondRoundRegressions(TerminalCase):
    """Regression coverage for delta-review findings on 472b4ad."""

    def test_unhashable_tool_step_shapes_never_crash_the_scan(self):
        events = [init_event(),
                  {"event": "step_update", "step_update": {
                      "conversation_id": "conv-1", "step_index": 3, "state": "DONE",
                      "step_type": "tool", "tool_name": {"unexpected": "dict"}}},
                  {"event": "step_update", "step_update": {
                      "conversation_id": "conv-1", "step_index": [1], "state": "DONE",
                      "step_type": "tool", "tool_name": "write_file"}},
                  result_success()]
        path = self.write_stream(events)
        scan = TM.scan_agy_stream(path)
        self.assertEqual(len(scan["mutating_actions"]), 2)
        self.assertEqual(scan["terminal"]["status"], "SUCCESS")

    def test_reset_pattern_spelled_out_and_compact_units(self):
        for text, fragment in (
                ("usage limit reached. Resets in 4h47m24s.", "4h47m24s"),
                ("usage limit reached. Resets in 30 minutes", "30 minutes"),
                ("usage limit reached. Resets in 2 days", "2 days"),
                ("usage limit reached. Resets in 1 hour", "1 hour")):
            with self.subTest(text=text):
                result = TM.classify_provider_error(text)
                self.assertIn(fragment, result["reset_evidence"])
                self.assertNotIn(fragment + " ", result["reset_evidence"] + "x")

    def test_reset_pattern_no_truncated_fragments(self):
        result = TM.classify_provider_error("usage limit reached. Resets in 30 minutes")
        self.assertNotEqual(result["reset_evidence"], "Resets in 30 m")

    def test_mid_read_oserror_degrades_to_partial_scan(self):
        from unittest import mock
        real_open = open
        path = self.write_stream([init_event(), result_success()])
        class ExplodingFile:
            def __init__(self, target):
                self._f = real_open(target, encoding="utf-8", errors="replace")
            def __enter__(self):
                return self
            def __exit__(self, *a):
                self._f.close()
                return False
            def __iter__(self):
                raise OSError("simulated device failure")
        with mock.patch("builtins.open", lambda *a, **k: ExplodingFile(path)):
            scan = TM.scan_agy_stream(path)
        # the scan survives with whatever was read — never a crash
        self.assertTrue(scan["present"])

    def test_devin_probe_requires_verified_binding_not_mere_shape(self):
        import sqlite3
        dbpath = os.path.join(self.tmp, "probe-gate.db")
        db = sqlite3.connect(dbpath)
        db.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, last_activity_at INTEGER)")
        db.execute("INSERT INTO sessions (id, last_activity_at) VALUES ('sess-x', 1700000000)")
        db.commit()
        db.close()
        old_env = os.environ.get("SUBR_DEVIN_DB")
        os.environ["SUBR_DEVIN_DB"] = dbpath
        try:
            receipt = {"runtime_pin": {"method": "devin-session-db", "status": "pending",
                                       "pin": "swe-2-1-high", "session_id": "sess-x",
                                       "working_directory": "/checkout"}}
            self.assertIsNone(TM.devin_session_probe(receipt, {}),
                              "a pending pin carrying a session shape must never bind")
            receipt["runtime_pin"]["status"] = "verified"
            self.assertEqual(TM.devin_session_probe(receipt, {}),
                             {"session_id": "sess-x", "last_activity_at": 1700000000.0},
                             "a verified pin with the same shape must bind")
        finally:
            if old_env is None:
                os.environ.pop("SUBR_DEVIN_DB", None)
            else:
                os.environ["SUBR_DEVIN_DB"] = old_env


class FakeCompleted:
    def __init__(self, stdout="", returncode=0):
        self.stdout = stdout
        self.returncode = returncode


class TestOrcaProcessProbe(TerminalCase):
    def probe_with(self, payload):
        def runner(cmd, **kwargs):
            return FakeCompleted(stdout=json.dumps(payload))
        return TM.orca_process_probe({"handle": "term_abc"}, {}, "/checkout", runner=runner)

    def test_satisfied_wait_is_exited_with_post_wait_timestamp(self):
        before = time.time()
        result = self.probe_with({"ok": True, "result": {"wait": {
            "satisfied": True, "status": "exited", "exitCause": {"kind": "unknown"}}}})
        self.assertEqual(result["state"], "exited")
        self.assertGreaterEqual(result["observed_ts"], before)
        self.assertLessEqual(result["observed_ts"], time.time())

    def test_timeout_error_is_running(self):
        result = self.probe_with({"ok": False, "error": {"code": "timeout", "message": "timeout"}})
        self.assertEqual(result["state"], "running")

    def test_stale_handle_is_unknown(self):
        result = self.probe_with({"ok": False, "error": {"code": "terminal_handle_stale",
                                                         "message": "no such terminal"}})
        self.assertEqual(result["state"], "unknown")

    def test_malformed_payload_is_unknown(self):
        def runner(cmd, **kwargs):
            return FakeCompleted(stdout="not json at all")
        result = TM.orca_process_probe({"handle": "term_abc"}, {}, "/checkout", runner=runner)
        self.assertEqual(result["state"], "unknown")

    def test_runner_timeout_is_unknown(self):
        import subprocess as sp
        def runner(cmd, **kwargs):
            raise sp.TimeoutExpired(cmd, 5)
        result = TM.orca_process_probe({"handle": "term_abc"}, {}, "/checkout", runner=runner)
        self.assertEqual(result["state"], "unknown")

    def test_non_term_handle_never_spawns_subprocess(self):
        def exploding(cmd, **kwargs):
            raise AssertionError("must not spawn")
        result = TM.orca_process_probe({"handle": "receipt-1"}, {}, "/checkout", runner=exploding)
        self.assertEqual(result["state"], "unknown")

    def test_bytes_stdout_is_decoded(self):
        def runner(cmd, **kwargs):
            return FakeCompleted(stdout=json.dumps(
                {"ok": False, "error": {"code": "timeout"}}).encode())
        result = TM.orca_process_probe({"handle": "term_abc"}, {}, "/checkout", runner=runner)
        self.assertEqual(result["state"], "running")


class TestDevinSessionProbe(TerminalCase):
    def test_binds_only_verified_session_identity(self):
        self.assertIsNone(TM.devin_session_probe({"runtime_pin": {"method": "devin-session-db"}}, {}))
        self.assertIsNone(TM.devin_session_probe({}, {}))
        self.assertIsNone(TM.devin_session_probe({"runtime_pin": {"method": "agy-stream-json-init",
                                                                  "session_id": "x"}}, {}))



class TestDevinSessionProbeDb(TerminalCase):
    """devin_session_probe against a temp sqlite journal — never the host db."""

    def setUp(self):
        super().setUp()
        import sqlite3
        self.dbpath = os.path.join(self.tmp, "devin-sessions.db")
        db = sqlite3.connect(self.dbpath)
        db.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, last_activity_at INTEGER)")
        db.execute("INSERT INTO sessions (id, last_activity_at) VALUES ('sess-a', 1700000000)")
        db.commit()
        db.close()
        self._old = os.environ.get("SUBR_DEVIN_DB")
        os.environ["SUBR_DEVIN_DB"] = self.dbpath

    def tearDown(self):
        if self._old is None:
            os.environ.pop("SUBR_DEVIN_DB", None)
        else:
            os.environ["SUBR_DEVIN_DB"] = self._old
        super().tearDown()

    def bound_receipt(self, session_id="sess-a"):
        return {"runtime_pin": {"method": "devin-session-db", "status": "verified",
                                "pin": "swe-2-1-high", "session_id": session_id,
                                "working_directory": "/checkout"}}

    def test_reads_last_activity_for_bound_session(self):
        result = TM.devin_session_probe(self.bound_receipt(), {})
        self.assertEqual(result, {"session_id": "sess-a", "last_activity_at": 1700000000.0})

    def test_unknown_session_contributes_nothing(self):
        self.assertIsNone(TM.devin_session_probe(self.bound_receipt("sess-missing"), {}))

    def test_pending_pin_never_binds(self):
        receipt = {"runtime_pin": {"method": "devin-session-db", "status": "pending",
                                   "pin": "swe-2-1-high"}}
        self.assertIsNone(TM.devin_session_probe(receipt, {}))

    def test_missing_db_contributes_nothing(self):
        os.environ["SUBR_DEVIN_DB"] = os.path.join(self.tmp, "absent.db")
        self.assertIsNone(TM.devin_session_probe(self.bound_receipt(), {}))

    def test_schema_error_contributes_nothing(self):
        bad = os.path.join(self.tmp, "bad.db")
        with open(bad, "w") as f:
            f.write("not a sqlite database at all")
        os.environ["SUBR_DEVIN_DB"] = bad
        self.assertIsNone(TM.devin_session_probe(self.bound_receipt(), {}))


if __name__ == "__main__":
    unittest.main()
