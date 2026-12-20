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
import os
import re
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

# High-confidence exhaustion evidence: structured provider signals or tightly
# patterned usage-limit/quota text. Bare 429/rate-limit text is transient and
# deliberately absent here.
_USAGE_LIMIT_PATTERNS = tuple(re.compile(p, re.IGNORECASE) for p in (
    r"usage[ -]limit (?:has been )?(?:reached|exceeded|exhausted)",
    r"quota (?:has been )?(?:exhausted|exceeded)",
    r"quota limit (?:reached|exceeded|exhausted)",
    r"resource[ -]exhausted",
))
_RESET_PATTERN = re.compile(r"resets in ([0-9]+(?:h[0-9]*)?(?:m[0-9]*)?(?:s)?)", re.IGNORECASE)
_WINDOW_PATTERN = re.compile(r"(\d+)[ -](hour|day|week)(?:ly)?\b", re.IGNORECASE)
_RATE_LIMIT_PATTERN = re.compile(
    r"\b429\b|rate[ -]?limit|too many requests", re.IGNORECASE)


def classify_provider_error(text):
    """Classify a provider error string for capacity-exhaustion evidence.

    Returns ``usage-limit`` only for high-confidence structured or tightly
    patterned exhaustion evidence; bare HTTP 429/rate-limiting stays generic.
    Reset/window evidence is preserved as raw provider text when present.
    """
    if not isinstance(text, str) or not text.strip():
        return None
    exhausted = "RESOURCE_EXHAUSTED" in text or any(
        p.search(text) for p in _USAGE_LIMIT_PATTERNS)
    reset = _RESET_PATTERN.search(text)
    window = _WINDOW_PATTERN.search(text)
    if exhausted:
        return {
            "class": "usage-limit",
            "reset_evidence": reset.group(0) if reset else None,
            "window_evidence": window.group(0) if window else None,
        }
    return {
        "class": "generic",
        "rate_limited": bool(_RATE_LIMIT_PATTERN.search(text)),
        "reset_evidence": None,
        "window_evidence": None,
    }


def _valid_usage(raw):
    if not isinstance(raw, dict):
        return None
    usage = {}
    for key, value in raw.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        usage[str(key)] = value
    return usage or None


def scan_agy_stream(path):
    """Parse one Antigravity stream-json log into normalized evidence.

    Malformed lines are counted, never trusted. The first terminal result
    event is authoritative because the CLI emits it only when the session
    ends; step-level usage before it is partial evidence for the same session.
    """
    scan = {
        "path": path, "present": False, "malformed_events": 0,
        "init_seen": False, "terminal": None, "terminal_index": None,
        "usage": None, "partial_usage_observed": False,
        "mutating_actions": [], "conversation_id": None,
    }
    if not path or not os.path.exists(path):
        return scan
    scan["present"] = True
    try:
        with open(path, errors="replace") as f:
            lines = f.readlines()
    except OSError:
        scan["present"] = False
        return scan
    index = 0
    for line in lines:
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
            if step.get("usage"):
                scan["partial_usage_observed"] = True
            if (step.get("step_type") == "tool" and step.get("state") == "DONE"
                    and isinstance(step.get("tool_name"), str)
                    and step["tool_name"] not in READONLY_AGY_TOOLS):
                scan["mutating_actions"].append({
                    "tool": step["tool_name"],
                    "step_index": step.get("step_index"),
                })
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
    try:
        scan["mtime"] = os.lstat(path).st_mtime
    except OSError:
        scan["mtime"] = None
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
        evidence_out = {"state": "exited", "handle": handle}
        if isinstance(wait.get("exitCause"), dict):
            evidence_out["exit_cause"] = wait["exitCause"]
        return evidence_out
    error = payload.get("error") if isinstance(payload.get("error"), dict) else {}
    if error.get("code") == "timeout":
        return {"state": "running", "handle": handle}
    return {"state": "unknown", "handle": handle,
            "reason": error.get("message") or "terminal liveness is unprovable",
            "error_code": error.get("code")}


def normalize_agy_terminal(scan, process):
    """Normalize the Antigravity terminal outcome from stream + process evidence."""
    base = {
        "method": "agy-stream-json",
        "usage": scan.get("usage"),
        "partial_usage_observed": scan.get("partial_usage_observed", False),
        "mutating_actions": scan.get("mutating_actions", []),
        "malformed_events": scan.get("malformed_events", 0),
        "conversation_id": scan.get("conversation_id"),
        "stream_log": scan.get("path"),
    }
    terminal = scan.get("terminal")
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
        base["error_text"] = str(error)[:2000]
        base["finished_reason"] = terminal.get("finished_reason")
        if classification and classification["class"] == "usage-limit":
            base.update(outcome="capacity-exhausted", error_class="usage-limit",
                        reset_evidence=classification.get("reset_evidence"),
                        window_evidence=classification.get("window_evidence"),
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
        base.update(outcome="failed", error_class="unwitnessed-exit",
                    terminal_ts=scan.get("mtime"),
                    detail=("worker process exited without a terminal stream event"
                            + ("" if scan.get("present") else " (stream log is missing)")))
        return base
    reason = process.get("reason") if isinstance(process, dict) else None
    base.update(outcome="ambiguous",
                detail=("no terminal stream event and process liveness is unprovable"
                        + (f": {reason}" if reason else "")))
    return base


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
    if pin.get("method") != "devin-session-db" or not isinstance(session_id, str) or not session_id:
        return None
    from pathlib import Path
    import sqlite3
    path = Path(os.getenv("SUBR_DEVIN_DB") or "~/.local/share/devin/cli/sessions.db").expanduser()
    if not path.is_file():
        return None
    try:
        db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            row = db.execute(
                "SELECT last_activity_at FROM sessions WHERE id=?", (session_id,)).fetchone()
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
    return {"session_id": session_id, "last_activity_at": activity}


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
        outcome = normalize_agy_terminal(scan, process() if scan.get("terminal") is None else {})
    elif agent == "devin":
        probed = process()
        if probed.get("state") == "exited":
            # The first exit observation is durable evidence: session activity
            # postdating it on a later resume contradicts the death proof.
            prior_exit = (prior_observation or {}).get("exit_observed_ts") \
                if isinstance(prior_observation, dict) else None
            probed = dict(probed)
            probed["exit_observed_ts"] = prior_exit if isinstance(prior_exit, (int, float)) \
                and not isinstance(prior_exit, bool) else now
            probe_fn = session_probe or devin_session_probe
            try:
                session = probe_fn(receipt, evidence)
            except Exception:
                session = None
        else:
            session = None
        outcome = normalize_devin_terminal(probed, session or {})
        if probed.get("exit_observed_ts") is not None:
            outcome["exit_observed_ts"] = probed["exit_observed_ts"]
    else:
        return {"outcome": "ambiguous", "method": None,
                "detail": f"no terminal-outcome contract exists for agent {agent!r}"}
    outcome["agent"] = agent
    outcome["observed_ts"] = now
    outcome["process"] = process_cache.get("result")
    return outcome
