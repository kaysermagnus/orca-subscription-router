"""Normalized terminal-outcome reconciliation for launched workers.

Each integration normalizes worker terminal evidence as ``running``,
``succeeded``, ``failed``, ``capacity-exhausted`` or ``ambiguous``, with raw
usage counters and mutating-action evidence when available. The coordinator
consults this contract independently of result artifacts so dead artifactless
workers cannot wait forever and ambiguous evidence never triggers a duplicate.
Nothing here launches, cancels or otherwise affects a worker; every function
only reads evidence.
"""

import json
import math
import os
import re
import sqlite3
import subprocess
import time

OUTCOMES = ("running", "succeeded", "failed", "capacity-exhausted", "ambiguous")

# Antigravity stream-json tools whose invocation cannot mutate the checkout or
# externally visible state. Anything not on this list is treated as potentially
# mutating so failover decisions never inherit an unproven read-only claim.
READONLY_AGY_TOOLS = frozenset({
    "read_file", "grep_search", "list_dir", "find_by_name",
    "read_resource", "list_resources", "read_url_content", "search_web",
    "list_permissions", "command_status",
})

# Mutable tools for which the current Antigravity permission engine is known
# to emit a pre-execution denial. Unknown future tools must stay fail-closed:
# their errors are effect-ambiguous until the integration evidence is updated.
PREEXECUTION_PERMISSIONED_AGY_TOOLS = frozenset({
    "run_command", "write_file", "edit_file",
})

# High-confidence exhaustion evidence: structured provider signals or tightly
# patterned usage-limit/quota text. Bare 429/rate-limit text is transient and
# deliberately absent here.
# Structured provider error codes never appear in English prose; prose patterns
# must be explicit usage-limit/quota evidence. Bare "resource exhausted" English
# (memory, file descriptors) is NOT capacity evidence and deliberately unlisted.
_USAGE_LIMIT_PATTERNS = tuple(re.compile(p, re.IGNORECASE) for p in (
    r"usage[ -]limit (?:has been )?(?:reached|exceeded|exhausted)",
    r"(?:reached|exceeded|exhausted) your(?: current)? usage[ -]limit",
    r"quota (?:has been )?(?:exhausted|exceeded)",
    r"exceeded your current quota",
    r"quota limit (?:reached|exceeded|exhausted)",
    r"resource_exhausted",
    r"quota_exceeded",
    r"insufficient_quota",
))
_RESET_PATTERN = re.compile(
    # horizontal whitespace only: multi-unit durations are single-line evidence,
    # and newline-separated numbers belong to unrelated text
    r"resets in ((?:\d+[ \t]*(?:hours?|days?|minutes?|seconds?|[dhms](?![a-z]))[ \t]*)+)",
    re.IGNORECASE)
_RATE_LIMIT_PATTERN = re.compile(
    r"\b429\b|rate[ -]?limit|too many requests", re.IGNORECASE)


def classify_provider_error(text):
    """Classify a provider error string for capacity-exhaustion evidence.

    Returns ``usage-limit`` only for high-confidence structured or tightly
    patterned exhaustion evidence; bare HTTP 429/rate-limiting stays generic.
    Reset evidence is preserved as raw provider text when present.
    """
    if not isinstance(text, str) or not text.strip():
        return None
    exhausted = "RESOURCE_EXHAUSTED" in text or any(
        p.search(text) for p in _USAGE_LIMIT_PATTERNS)
    reset = _RESET_PATTERN.search(text)
    if exhausted:
        return {
            "class": "usage-limit",
            "reset_evidence": reset.group(0).rstrip() if reset else None,
        }
    return {
        "class": "generic",
        "rate_limited": bool(_RATE_LIMIT_PATTERN.search(text)),
        "reset_evidence": None,
    }


def _finite_counter(value):
    """OverflowError-safe finite check: math.isfinite raises for ints too
    large to convert to float, and such counters are corrupt evidence anyway."""
    try:
        return math.isfinite(value)
    except (OverflowError, TypeError):
        return False


def _valid_usage(raw):
    if not isinstance(raw, dict):
        return None
    usage = {}
    for key, value in raw.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        if not _finite_counter(value) or value < 0:
            continue
        usage[str(key)] = value
    return usage or None


def _permission_denied_before_effect(step):
    """Whether one tool step ended in a proven pre-execution permission denial.

    The evidence is integration-specific and deliberately narrow: the terminal
    ERROR must be the permission checker itself, not arbitrary worker prose or
    a generic tool failure. Anything less exact remains effect-ambiguous.
    """
    if step.get("state") != "ERROR":
        return False
    info = step.get("tool_info") if isinstance(step.get("tool_info"), dict) else {}
    error = info.get("error") if isinstance(info.get("error"), dict) else {}
    message = error.get("message")
    if error.get("type") != "TOOL_ERROR" or not isinstance(message, str):
        return False
    text = message.lower()
    return (text.startswith("permission check failed for ") and
            ("matches user-configured deny rule" in text or "user denied permission" in text))


def scan_agy_stream(path):
    """Parse one Antigravity stream-json log into normalized evidence.

    Malformed lines are counted, never trusted. The first terminal result
    event is authoritative because the CLI emits it only when the session
    ends; step-level usage before it is partial evidence for the same session.
    """
    scan = {
        "path": path, "present": False, "malformed_events": 0,
        "init_seen": False, "terminal": None, "terminal_index": None,
        "usage": None, "partial_usage_observed": False, "partial_usage": None,
        "mutating_actions": [], "permission_denied_actions": [], "conversation_id": None,
        "contradictory_terminal": False, "scan_error": None,
    }
    tool_actions = {}
    if not path or not os.path.exists(path):
        return scan
    scan["present"] = True
    try:
        # JSON mandates UTF-8; an implicit locale encoding (POSIX/C) would
        # mangle valid content into U+FFFD and silently degrade every event
        # to malformed. Stream iteration avoids slurping multi-hour logs.
        f = open(path, encoding="utf-8", errors="replace")
    except OSError:
        scan["present"] = False
        return scan
    index = 0
    with f:
        try:
            for line in f:
                    if not line.strip():
                        continue
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        scan["malformed_events"] += 1
                        continue
                    if not isinstance(event, dict):
                        scan["malformed_events"] += 1
                        continue
                    index += 1
                    kind = event.get("event")
                    if kind == "init" and isinstance(event.get("init"), dict):
                        scan["init_seen"] = True
                        if not scan["conversation_id"] and isinstance(event.get("conversation_id"), str):
                            scan["conversation_id"] = event["conversation_id"]
                    elif kind == "step_update" and isinstance(event.get("step_update"), dict):
                        step = event["step_update"]
                        if not scan["conversation_id"]:
                            candidate = step.get("conversation_id") or event.get("conversation_id")
                            if isinstance(candidate, str) and candidate:
                                scan["conversation_id"] = candidate
                        if step.get("usage"):
                            scan["partial_usage_observed"] = True
                            partial = _valid_usage(step.get("usage"))
                            if partial:
                                # rolling latest partial counters: for a crashed
                                # worker these are the only consumption evidence
                                scan["partial_usage"] = partial
                        # Any observed invocation of a non-readonly tool is mutating-action
                        # evidence, including ACTIVE steps that never reached DONE: a worker
                        # killed mid-write leaves partial effects, and failover safety must
                        # not inherit a fantasy of zero mutation. A narrow exception is the
                        # integration's own pre-execution permission denial; ordering and
                        # completion are resolved after the stream has been scanned.
                        if (step.get("step_type") == "tool"
                                and (not isinstance(step.get("tool_name"), str)
                                     or step["tool_name"] not in READONLY_AGY_TOOLS)):
                            # Only scalar step identities may dedupe; unhashable or
                            # missing ones make each step distinct evidence rather
                            # than crashing the scan on malformed worker shapes.
                            idx, name = step.get("step_index"), step.get("tool_name")
                            scalar = (isinstance(idx, (int, str)) and not isinstance(idx, bool)
                                      and (name is None or isinstance(name, (str, int))))
                            key = (idx, name) if scalar else object()
                            action = tool_actions.get(key)
                            if action is None:
                                action = {
                                    "tool": step["tool_name"] if isinstance(step.get("tool_name"), str) else "<unnamed>",
                                    "step_index": step.get("step_index"),
                                    "completed": False,
                                    "last_state": None,
                                    "identity_valid": scalar,
                                    "permission_denial_seen": False,
                                    "effect_ambiguous": False,
                                }
                                tool_actions[key] = action
                            state = step.get("state")
                            if state == "DONE":
                                action["completed"] = True
                            elif state == "ACTIVE" and action["permission_denial_seen"]:
                                # A re-activated step after one denial is a new
                                # invocation whose effect is unknown.
                                action["effect_ambiguous"] = True
                            elif _permission_denied_before_effect(step):
                                action["permission_denial_seen"] = True
                            elif state != "ACTIVE":
                                # Generic errors and unknown states do not prove
                                # pre-execution denial. Keep this sticky: a later
                                # denial-shaped event cannot erase earlier effect
                                # ambiguity for the same step.
                                action["effect_ambiguous"] = True
                            action["last_state"] = state
                    elif kind == "result" and isinstance(event.get("result"), dict):
                        if scan["terminal"] is None:
                            scan["terminal"] = event["result"]
                            scan["terminal_index"] = index
                            usage = _valid_usage(event["result"].get("usage"))
                            if usage:
                                scan["usage"] = usage
                            if (not scan["conversation_id"]
                                    and isinstance(event["result"].get("conversation_id"), str)):
                                scan["conversation_id"] = event["result"]["conversation_id"]
                        elif (event["result"].get("status") != scan["terminal"].get("status")
                                or _valid_usage(event["result"].get("usage")) != scan["usage"]
                                or event["result"].get("error") != scan["terminal"].get("error")
                                or event["result"].get("conversation_id") != scan["terminal"].get("conversation_id")):
                            # A real CLI emits exactly one terminal result and then ends.
                            # Duplicates that contradict the first declaration on anything
                            # downstream evidence consumes — status, the usage counters
                            # consumption accounting treats as authoritative, the error
                            # text capacity classification parses, or the session identity
                            # accounting keys by — mean corrupted or tampered evidence:
                            # distrust the terminal declaration entirely. Duplicates
                            # identical on every consumed field stay benign.
                            scan["contradictory_terminal"] = True

        except OSError as exc:
            # A mid-read I/O error degrades the stream to what was scanned
            # so far — the same shape as a crash-truncated log — rather
            # than crashing every future resume of this attempt. The marker
            # keeps partial evidence distinguishable from a complete scan.
            scan["scan_error"] = f"stream read truncated: {exc}"
    try:
        scan["mtime"] = os.lstat(path).st_mtime
    except OSError:
        scan["mtime"] = None
    for action in tool_actions.values():
        public = {"tool": action["tool"], "step_index": action["step_index"],
                  "completed": action["completed"]}
        if (action["last_state"] == "ERROR" and action["permission_denial_seen"]
                and not action["completed"] and not action["effect_ambiguous"]
                and action["identity_valid"]
                and action["tool"] in PREEXECUTION_PERMISSIONED_AGY_TOOLS):
            scan["permission_denied_actions"].append(public)
        else:
            scan["mutating_actions"].append(public)
    return scan


def orca_process_probe(receipt, evidence, checkout, *, runner=None, timeout_ms=250):
    """Observe worker process liveness through the Orca terminal binding.

    ``wait --for exit`` is server-side process evidence: a satisfied wait
    proves the process exited, a timeout proves it had not exited as observed,
    and any other failure leaves liveness unknown. Never sends input.
    """
    runner = runner or subprocess.run
    receipt = receipt if isinstance(receipt, dict) else {}
    handle = receipt.get("handle")
    if not isinstance(handle, str) or not handle.startswith("term_"):
        return {"state": "unknown", "reason": "launch receipt has no usable terminal handle"}
    cmd = None
    try:
        from . import providers
        cmd = [providers.orca(), "terminal", "wait", "--terminal", handle,
               "--for", "exit", "--timeout-ms", str(int(timeout_ms)), "--json"]
        out = runner(cmd, capture_output=True, timeout=max(5, timeout_ms / 1000 + 4))
    except subprocess.TimeoutExpired:
        return {"state": "unknown", "handle": handle,
                "reason": "orca terminal wait itself timed out"}
    except OSError as exc:
        return {"state": "unknown", "handle": handle,
                "reason": f"could not execute Orca CLI: {exc}"}
    payload = None
    raw = getattr(out, "stdout", b"") or b""
    if isinstance(raw, bytes):
        raw = raw.decode(errors="replace")
    if not raw.strip():
        raw = getattr(out, "stderr", b"") or b""
        if isinstance(raw, bytes):
            raw = raw.decode(errors="replace")
    try:
        payload = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        payload = None
    if not isinstance(payload, dict):
        return {"state": "unknown", "handle": handle,
                "reason": "orca terminal wait returned malformed evidence"}
    result = payload.get("result")
    wait = result.get("wait") if isinstance(result, dict) else None
    if payload.get("ok") is True and isinstance(wait, dict) and wait.get("satisfied") is True:
        # The observation is stamped only now, after the blocking wait returns:
        # stamping the pre-wait instant would postdate legitimate pre-exit
        # activity and manufacture false evidence contradictions.
        evidence_out = {"state": "exited", "handle": handle, "observed_ts": time.time()}
        if isinstance(wait.get("exitCause"), dict):
            evidence_out["exit_cause"] = wait["exitCause"]
        return evidence_out
    error = payload.get("error") if isinstance(payload.get("error"), dict) else {}
    if error.get("code") == "timeout":
        return {"state": "running", "handle": handle}
    return {"state": "unknown", "handle": handle,
            "reason": error.get("message") or "terminal liveness is unprovable",
            "error_code": error.get("code")}


def normalize_agy_terminal(scan, process, now=None):
    """Normalize the Antigravity terminal outcome from stream + process evidence."""
    now = time.time() if now is None else now
    base = {
        "method": "agy-stream-json",
        "usage": scan.get("usage"),
        "partial_usage": scan.get("partial_usage"),
        "partial_usage_observed": scan.get("partial_usage_observed", False),
        "mutating_actions": scan.get("mutating_actions", []),
        "malformed_events": scan.get("malformed_events", 0),
        "scan_error": scan.get("scan_error"),
        "conversation_id": scan.get("conversation_id"),
        "stream_log": scan.get("path"),
    }
    terminal = scan.get("terminal")
    if scan.get("contradictory_terminal"):
        base.update(outcome="ambiguous",
                    detail="stream contains contradictory terminal result events; "
                           "the evidence chain is untrusted")
        return base
    if terminal is not None:
        # The stream's own terminal declaration is authoritative: the CLI
        # emits it only when the session is over, regardless of teardown lag.
        base["terminal_ts"] = scan.get("mtime")
        status = terminal.get("status")
        if status == "SUCCESS":
            base.update(outcome="succeeded",
                        detail="stream-json terminal result reports SUCCESS")
            return base
        error = terminal.get("error") or terminal.get("status") or "terminal result"
        classification = classify_provider_error(str(error))
        base["error_text"] = str(error)[:10000]
        base["finished_reason"] = terminal.get("finished_reason")
        if classification and classification["class"] == "usage-limit":
            base.update(outcome="capacity-exhausted", error_class="usage-limit",
                        reset_evidence=classification.get("reset_evidence"),
                        detail=f"stream-json terminal result is high-confidence exhaustion: {error}")
        else:
            base.update(outcome="failed", error_class="generic",
                        detail=f"stream-json terminal result is a failure: {error}")
        return base
    # No terminal stream event: process evidence decides between an active
    # worker, an unwitnessed death and genuine ambiguity.
    state = process.get("state") if isinstance(process, dict) else "unknown"
    if state == "running":
        base.update(outcome="running",
                    detail="no terminal stream event and the worker process is alive")
        return base
    if state == "exited":
        # Death happened unseen between the last stream write and now. Anchoring
        # terminal_ts at the observation is the conservative choice: a stale
        # stream mtime would let window resets or probes supersede deductions
        # for consumption that may have continued past them.
        exit_ts = process.get("observed_ts") if isinstance(process, dict) else None
        valid_ts = (isinstance(exit_ts, (int, float)) and not isinstance(exit_ts, bool)
                    and math.isfinite(exit_ts) and exit_ts > 0)
        base.update(outcome="failed", error_class="unwitnessed-exit",
                    terminal_ts=exit_ts if valid_ts else now,
                    detail=("worker process exited without a terminal stream event"
                            + ("" if scan.get("present") else " (stream log is missing)")))
        return base
    reason = process.get("reason") if isinstance(process, dict) else None
    base.update(outcome="ambiguous",
                detail=("no terminal stream event and process liveness is unprovable"
                        + (f": {reason}" if reason else "")))
    return base


def _read_log_tail(path, max_bytes=65536):
    """Tail of a log file as text; absent/unreadable evidence contributes nothing."""
    if not isinstance(path, str) or not path or not os.path.isfile(path):
        return ""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
            return f.read().decode("utf-8", "replace")
    except OSError:
        return ""


def devin_log_exhaustion(receipt):
    """Classify high-confidence quota exhaustion in Devin CLI output logs.

    Only the exact launch-pinned stdout/stderr evidence files are consulted,
    and only tightly patterned usage-limit/quota text reclassifies — bare
    rate-limit noise never manufactures a capacity-exhausted outcome.
    """
    pin = receipt.get("runtime_pin") if isinstance(receipt, dict) else None
    pin = pin if isinstance(pin, dict) else {}
    text = ""
    for key in ("stdout_log", "stderr_log"):
        text += "\n" + _read_log_tail(pin.get(key))
    if not text.strip():
        return None
    return classify_provider_error(text)


def normalize_devin_terminal(process, session):
    """Normalize the Devin terminal outcome from process + session evidence.

    Process death is the primary terminal proof. Session activity evidence can
    only contradict: activity recorded after a proven exit means the evidence
    chain is inconsistent, so the outcome stays ambiguous rather than picking
    a winner.
    """
    base = {"method": "devin-process-session"}
    state = process.get("state") if isinstance(process, dict) else "unknown"
    if state == "running":
        base.update(outcome="running", detail="the worker process is alive")
        return base
    if state == "exited":
        exit_ts = process.get("exit_observed_ts")
        activity = session.get("last_activity_at") if isinstance(session, dict) else None
        if (exit_ts is not None and isinstance(activity, (int, float))
                and not isinstance(activity, bool) and activity > exit_ts):
            base.update(outcome="ambiguous",
                        detail=("session activity postdates the observed process exit; "
                                "the evidence chain is inconsistent"))
            base["session"] = session
            return base
        base.update(outcome="failed", error_class="process-exit",
                    terminal_ts=exit_ts,
                    detail="worker process exited without producing completion evidence")
        if isinstance(session, dict):
            base["session"] = session
            if isinstance(session.get("usage"), dict):
                base["usage"] = session["usage"]
            if isinstance(session.get("session_id"), str) and session["session_id"]:
                base["conversation_id"] = session["session_id"]
        return base
    reason = process.get("reason") if isinstance(process, dict) else None
    base.update(outcome="ambiguous",
                detail="process liveness is unprovable"
                       + (f": {reason}" if reason else ""))
    return base


def devin_session_probe(receipt, evidence):
    """Best-effort activity evidence for the bound Devin session.

    The session binding comes from verified runtime pin evidence only; an
    unbound or unreadable journal contributes nothing rather than guessing.
    """
    pin = receipt.get("runtime_pin") if isinstance(receipt, dict) else None
    pin = pin if isinstance(pin, dict) else {}
    session_id = pin.get("session_id")
    if (pin.get("method") != "devin-session-db" or pin.get("status") != "verified"
            or not isinstance(session_id, str) or not session_id):
        return None
    from pathlib import Path
    import sqlite3
    path = Path(os.getenv("SUBR_DEVIN_DB") or "~/.local/share/devin/cli/sessions.db").expanduser()
    if not path.is_file():
        return None
    try:
        db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            columns = {r[1] for r in db.execute("PRAGMA table_info(sessions)").fetchall()}
            row = db.execute(
                "SELECT last_activity_at FROM sessions WHERE id=?", (session_id,)).fetchone()
            # usage extraction is schema-detected, never invented: when the
            # journal carries no counters, reservations reconcile on their
            # estimates (never zero cost).
            usage = None
            if "usage_json" in columns:
                usage_row = db.execute(
                    "SELECT usage_json FROM sessions WHERE id=?", (session_id,)).fetchone()
                usage = _devin_usage_counters(usage_row[0] if usage_row else None)
            if usage is None:
                tables = {r[0] for r in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                if "message_nodes" in tables:
                    usage = _devin_message_usage(db, session_id)
        finally:
            db.close()
    except sqlite3.Error:
        return None
    if row is None or row[0] is None:
        return None
    try:
        activity = float(row[0])
    except (TypeError, ValueError):
        return None
    probe = {"session_id": session_id, "last_activity_at": activity}
    if usage:
        probe["usage"] = usage
    return probe


def _devin_usage_counters(usage_json):
    """Raw counters from devin session usage evidence when the schema carries
    them — preserved verbatim, never invented, so conversion configuration
    decides what the units mean. Absent or malformed evidence yields nothing
    rather than zero cost."""
    if not isinstance(usage_json, str) or not usage_json.strip():
        return None
    try:
        parsed = json.loads(usage_json)
    except (TypeError, json.JSONDecodeError):
        return None
    if not isinstance(parsed, dict):
        return None
    counters = {key: value for key, value in parsed.items()
                if isinstance(value, (int, float)) and not isinstance(value, bool)
                and value >= 0 and _finite_counter(value)}
    return counters or None


def _devin_message_usage(db, session_id):
    """Aggregate exact per-message token counters for one Devin session.

    The CLI journal replicates the same assistant message across multiple
    node rows; counters must dedupe by provider message identity. Identical
    duplicates count once. Conflicting duplicates are evidence corruption:
    the whole extraction degrades to None rather than inventing a total.
    Unparseable rows are skipped — they carry no verified metrics.
    """
    try:
        rows = db.execute(
            "SELECT chat_message FROM message_nodes WHERE session_id=?", (session_id,)).fetchall()
    except sqlite3.Error:
        return None
    keys = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens")
    by_message = {}
    conflict = False
    for (raw,) in rows:
        if not isinstance(raw, str):
            continue
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        metrics = ((msg.get("metadata") or {}).get("metrics")
                   if isinstance(msg.get("metadata"), dict) else None)
        if not isinstance(metrics, dict):
            continue
        values = {}
        found = False
        for key in keys:
            value = metrics.get(key)
            # Token counters are integral evidence. Fractional, non-finite or
            # negative values are malformed: they contribute nothing rather
            # than being truncated or crashing the whole extraction.
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            if not _finite_counter(value) or value < 0 or int(value) != value:
                continue
            values[key] = int(value)
            found = True
        if not found:
            continue
        message_id = msg.get("message_id")
        if not isinstance(message_id, str) or not message_id:
            # No provider identity: the row cannot be deduplicated safely, so
            # aggregating it could double count. Treat as unverifiable.
            conflict = True
            continue
        if message_id in by_message and by_message[message_id] != values:
            conflict = True
            continue
        by_message[message_id] = values
    if conflict or not by_message:
        return None
    totals = {key: sum(values.get(key, 0) for values in by_message.values()) for key in keys}
    if not any(totals.values()):
        return None
    return totals


def normalize_terminal_outcome(agent, row, evidence, checkout, *,
                               process_probe=None, session_probe=None, now=None,
                               prior_observation=None):
    """Normalize one pending attempt's terminal outcome.

    ``process_probe`` defaults to the production Orca terminal binding probe;
    tests inject fake evidence. The probe is consulted lazily: authoritative
    stream-terminal evidence never waits on a subprocess.
    """
    now = time.time() if now is None else now
    process_probe = process_probe or orca_process_probe
    evidence = evidence if isinstance(evidence, dict) else {}
    receipt = evidence.get("receipt") if isinstance(evidence.get("receipt"), dict) else {}
    process_cache = {}

    def process():
        if "result" not in process_cache:
            try:
                probed = process_probe(receipt, evidence, checkout)
            except Exception as exc:  # a broken probe is unknown liveness, never death
                probed = {"state": "unknown", "reason": f"process probe failed: {exc}"}
            if not isinstance(probed, dict) or probed.get("state") not in ("running", "exited", "unknown"):
                probed = {"state": "unknown", "reason": "process probe returned malformed evidence"}
            process_cache["result"] = probed
        return process_cache["result"]

    if agent == "antigravity":
        pin = receipt.get("runtime_pin") if isinstance(receipt.get("runtime_pin"), dict) else {}
        stream_path = pin.get("stream_log")
        if not isinstance(stream_path, str) or not stream_path:
            evidence_dir = evidence.get("evidence_dir")
            attempt = row["id"] if row else None
            if evidence_dir and attempt:
                stream_path = os.path.join(evidence_dir, f"{attempt}.agy-stream.jsonl")
        scan = scan_agy_stream(stream_path)
        outcome = normalize_agy_terminal(scan, process() if scan.get("terminal") is None else {},
                                         now=now)
    elif agent == "devin":
        probed = process()
        if probed.get("state") == "exited":
            # The first exit observation is durable evidence: session activity
            # postdating it on a later resume contradicts the death proof.
            prior_exit = (prior_observation or {}).get("exit_observed_ts") \
                if isinstance(prior_observation, dict) else None
            probed = dict(probed)
            finite = lambda v: (isinstance(v, (int, float)) and not isinstance(v, bool)
                                and math.isfinite(v) and v > 0)
            if finite(prior_exit):
                probed["exit_observed_ts"] = prior_exit
            elif finite(probed.get("observed_ts")):
                probed["exit_observed_ts"] = probed["observed_ts"]
            else:
                probed["exit_observed_ts"] = now
            probe_fn = session_probe or devin_session_probe
            try:
                session = probe_fn(receipt, evidence)
            except Exception:
                session = None
        else:
            session = None
        outcome = normalize_devin_terminal(probed, session or {})
        if (outcome.get("outcome") == "failed"
                and outcome.get("error_class") in ("process-exit", "unwitnessed-exit")):
            # The CLI writes provider exhaustion to its output logs and then
            # exits without completion evidence. High-confidence usage-limit
            # text reclassifies the death; anything less stays a plain failure.
            try:
                classification = devin_log_exhaustion(receipt)
            except Exception:
                classification = None
            if classification and classification.get("class") == "usage-limit":
                outcome.update(outcome="capacity-exhausted", error_class="usage-limit",
                               reset_evidence=classification.get("reset_evidence"),
                               detail=("worker process exited with high-confidence "
                                       "usage-limit evidence in the launch logs"))
        if probed.get("exit_observed_ts") is not None:
            outcome["exit_observed_ts"] = probed["exit_observed_ts"]
    else:
        return {"outcome": "ambiguous", "method": None,
                "detail": f"no terminal-outcome contract exists for agent {agent!r}"}
    outcome["agent"] = agent
    outcome["observed_ts"] = now
    outcome["process"] = process_cache.get("result")
    return outcome
