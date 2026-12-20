"""Real agent launching through Orca with fail-closed receipts.

The launcher contract is deliberately more precise than "a process exited":
callers receive structured evidence containing the Orca handle, the exact model
pin evidence and a recovery descriptor.  Transport failures after effects may
have occurred are ambiguous and must be reconciled; they never authorize a
second fresh launch.
"""

import json
import os
import shlex
import sqlite3
import subprocess
import time
from pathlib import Path

from . import integrations, providers

LAUNCHABLE = {"devin", "antigravity"}
CONFIRMED_PROMPT_OUTCOMES = {"journaled", "handed-to-terminal"}
PRE_EFFECT_ERROR_CODES = {
    "invalid_argument",
    "capability_unsupported",
    "agent_unconfigured",
    "incompatible_runtime",
}
REQUIRED_AGENT_LAUNCH_CAPABILITIES = {
    "agent.launch.v2",
    "agent.launch.replay-required.v1",
    "agent.launch.prompt-carry.v1",
    "agent.launch.prompt-unconfirmed.v1",
}


class LaunchError(RuntimeError):
    """A definite launch failure before effects, or a verified bad launch."""


class UnsupportedIntegration(LaunchError):
    """The agent/host integration cannot provide the required guarantees."""


class PinVerificationError(LaunchError):
    """The exact model pin could not be verified against a live catalog."""


class PinMismatchError(LaunchError):
    """Post-launch evidence contradicts the requested model pin."""


class AmbiguousLaunch(RuntimeError):
    """The launch may already have effects; reconcile before any retry."""

    def __init__(self, message, recovery=None, receipt=None):
        super().__init__(message)
        self.recovery = recovery or {"kind": "inspect-only"}
        self.receipt = receipt


def _decode(value):
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


def _parse_payload(out):
    """Parse Orca's JSON payload. stdout is canonical; stderr is a fallback."""
    stdout = _decode(getattr(out, "stdout", ""))
    stderr = _decode(getattr(out, "stderr", ""))
    text = stdout.strip() or stderr.strip()
    if not text:
        return None, ""
    try:
        return json.loads(text), text
    except json.JSONDecodeError:
        return None, text


def _find_key(obj, key):
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for value in obj.values():
            found = _find_key(value, key)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for value in obj:
            found = _find_key(value, key)
            if found is not None:
                return found
    return None


def _error_parts(obj):
    error = obj.get("error") if isinstance(obj, dict) else None
    if not isinstance(error, dict):
        return "runtime_error", "Orca launch failed without a structured error", {}
    data = error.get("data") if isinstance(error.get("data"), dict) else {}
    return (str(error.get("code") or "runtime_error"),
            str(error.get("message") or "Orca launch failed"), data)


def _with_operation(recovery, operation_id):
    updated = dict(recovery or {"kind": "inspect-only"})
    if operation_id:
        updated["operationId"] = operation_id
    return updated


def _raise_orca_error(obj, recovery):
    code, message, data = _error_parts(obj)
    operation_id = data.get("operationId") or _find_key(data, "operationId")
    if operation_id:
        recovery = _with_operation(recovery, operation_id)
    effects = data.get("effectsApplied")
    if code == "agent_session_operation_unknown":
        raise AmbiguousLaunch(message, recovery=recovery, receipt=obj)
    if code in PRE_EFFECT_ERROR_CODES or effects is False:
        raise LaunchError(f"{code}: {message}")
    # A transport/runtime error after possible effects is never a fresh-launch
    # authorization, even when Orca did not use the dedicated unknown code.
    raise AmbiguousLaunch(f"{code}: {message}", recovery=recovery, receipt=obj)


def verify_orca_agent_launch_capabilities():
    """Fail before effects unless the execution host supports safe replay."""
    try:
        payload = providers.probe(providers.orca(), "status")
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError,
            json.JSONDecodeError) as exc:
        raise UnsupportedIntegration(f"cannot verify Orca launch capabilities: {exc}") from exc
    runtime = payload.get("result", {}).get("runtime", {})
    if runtime.get("reachable") is not True:
        raise UnsupportedIntegration("Orca execution host is not reachable; no launch attempted")
    capabilities = set(runtime.get("capabilities") or [])
    missing = sorted(REQUIRED_AGENT_LAUNCH_CAPABILITIES - capabilities)
    if missing:
        raise UnsupportedIntegration(
            "Orca host lacks required launch capabilities: " + ", ".join(missing))


def verify_model_pin(agent, model):
    """Validate the exact pinned model against the live provider catalog."""
    if agent == "devin":
        try:
            models = providers.free_swe_models()
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError,
                AttributeError, json.JSONDecodeError) as exc:
            raise PinVerificationError(f"cannot verify Devin model catalog: {exc}") from exc
        entry = models.get(model)
        if not entry:
            raise PinVerificationError(
                f"Devin model '{model}' is not a standalone SWE variant currently marked Free")
        return {
            "method": "devin-cli-catalog",
            "catalog": "devin models list --format json",
            "verified_free": True,
            "model": model,
            "family": entry.get("family"),
            "level": entry.get("level"),
            "max_context_tokens": entry.get("max_context_tokens"),
        }
    if agent == "antigravity":
        try:
            payload = providers.probe(providers.orca(), "agent", "models", "--agent", "antigravity")
            result = payload["result"]
            models = {m.get("id"): m for m in result.get("models", []) if isinstance(m, dict)}
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError,
                AttributeError, json.JSONDecodeError) as exc:
            raise PinVerificationError(f"cannot verify Antigravity model catalog: {exc}") from exc
        entry = models.get(model)
        if not entry:
            raise PinVerificationError(
                f"Antigravity model '{model}' is not an exact id in the current Orca catalog")
        return {
            "method": "orca-agent-models",
            "catalog": "orca agent models --agent antigravity --json",
            "model": model,
            "label": entry.get("label"),
            "origin": result.get("origin"),
            "fetched_at": result.get("fetchedAt"),
        }
    raise UnsupportedIntegration(f"agent '{agent}' has no supported pinned launch integration")


def _model_echoes(result):
    """Conservative extraction of explicitly reported selected-model fields."""
    if not isinstance(result, dict):
        return []
    paths = [
        ("result.model", result.get("model")),
        ("result.sessionOptions.model", (result.get("sessionOptions") or {}).get("model")
         if isinstance(result.get("sessionOptions"), dict) else None),
        ("result.outcome.model", (result.get("outcome") or {}).get("model")
         if isinstance(result.get("outcome"), dict) else None),
        ("result.receipt.model", (result.get("receipt") or {}).get("model")
         if isinstance(result.get("receipt"), dict) else None),
    ]
    return [{"path": path, "model": value} for path, value in paths
            if isinstance(value, str) and value]


def _check_model_echo(result, model):
    echoes = _model_echoes(result)
    mismatches = [e for e in echoes if e["model"] != model]
    if mismatches:
        raise PinMismatchError(
            "launched model evidence does not match pin " + repr(model) + ": " +
            "; ".join(f"{e['path']}={e['model']}" for e in mismatches))
    if echoes:
        return {"status": "verified", "fields": echoes}
    return {"status": "not-reported", "fields": []}


def _validate_agent_success(obj, model, recovery):
    result = obj.get("result") if isinstance(obj, dict) else None
    if not isinstance(result, dict):
        raise AmbiguousLaunch("malformed Orca launch success response", recovery=recovery, receipt=obj)
    echo = _check_model_echo(result, model)
    outcome = result.get("outcome")
    if not isinstance(outcome, dict) or not isinstance(outcome.get("handle"), str) or not outcome["handle"]:
        raise AmbiguousLaunch("Orca launch response has no usable outcome handle",
                              recovery=_with_operation(recovery, result.get("operationId")),
                              receipt=obj)
    prompt = result.get("prompt")
    if not isinstance(prompt, dict) or prompt.get("outcome") not in CONFIRMED_PROMPT_OUTCOMES:
        operation_id = result.get("operationId") or _find_key(result, "operationId")
        raise AmbiguousLaunch(
            "Orca could not confirm prompt delivery "
            f"(outcome={prompt.get('outcome') if isinstance(prompt, dict) else 'missing'})",
            recovery=_with_operation(recovery, operation_id), receipt=obj)
    return {
        "format": "orca-agent-launch",
        "outcome": outcome,
        "handle": outcome["handle"],
        "operationId": result.get("operationId"),
        "worktreeId": result.get("worktreeId"),
        "receipt": result.get("receipt"),
        "prompt": prompt,
        "warning": result.get("warning"),
        "model_echo": echo,
    }


def _same_path(left, right):
    try:
        return os.path.realpath(left) == os.path.realpath(right)
    except (OSError, TypeError):
        return left == right


def _validate_terminal_success(obj, title, checkout, recovery):
    result = obj.get("result") if isinstance(obj, dict) else None
    terminal = result.get("terminal") if isinstance(result, dict) else None
    if not isinstance(terminal, dict) or not isinstance(terminal.get("handle"), str) or not terminal["handle"]:
        raise AmbiguousLaunch("Orca terminal-create response has no usable terminal handle",
                              recovery=recovery, receipt=obj)
    worktree_path = terminal.get("worktreePath")
    if worktree_path and not _same_path(worktree_path, checkout):
        raise AmbiguousLaunch(
            f"terminal was created in unexpected checkout {worktree_path!r}",
            recovery=recovery, receipt=obj)
    return {
        "format": "orca-terminal-create",
        "terminal": terminal,
        "handle": terminal["handle"],
        "title": title,
        "model_echo": {"status": "not-reported", "fields": []},
    }


def _devin_session_pin(prompt, checkout, model, timeout=2.0):
    """Best-effort post-launch model audit using the private Devin CLI schema.

    The schema is private, so schema errors are reported as unverified rather
    than trusted.  A contradictory row is a hard mismatch; absence is not proof
    of failure because prompt journaling can lag terminal creation.
    """
    path = Path(os.getenv("SUBR_DEVIN_DB") or "~/.local/share/devin/cli/sessions.db").expanduser()
    if not path.is_file():
        return {"status": "unverified", "reason": "Devin session database is absent"}
    deadline = time.time() + timeout
    reason = "no matching prompt journal row yet"
    while time.time() <= deadline:
        try:
            db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
            try:
                rows = db.execute(
                    """
                    SELECT s.id, s.model, s.agent_mode, s.working_directory, p.timestamp
                    FROM prompt_history p JOIN sessions s ON s.id = p.session_id
                    WHERE p.content = ? AND COALESCE(p.is_shell, 0) = 0
                    ORDER BY p.timestamp DESC LIMIT 5
                    """, (prompt,)).fetchall()
            finally:
                db.close()
        except sqlite3.Error as exc:
            return {"status": "unverified", "reason": f"Devin session schema unreadable: {exc}"}
        if rows:
            sid, actual_model, agent_mode, workdir, timestamp = rows[0]
            if workdir and not _same_path(workdir, checkout):
                return {"status": "unverified",
                        "reason": f"matching prompt belongs to another checkout: {workdir}"}
            evidence = {"session_id": sid, "model": actual_model,
                        "agent_mode": agent_mode, "timestamp": timestamp}
            if actual_model != model:
                raise PinMismatchError(
                    f"Devin session {sid} used model {actual_model!r}, not pinned model {model!r}")
            return {"status": "verified", **evidence}
        time.sleep(0.15)
    return {"status": "unverified", "reason": reason}


def _run_orca(cmd, checkout, runner, recovery):
    try:
        return runner(cmd, capture_output=True, timeout=60, cwd=checkout)
    except subprocess.TimeoutExpired as exc:
        raise AmbiguousLaunch("timed out waiting for the Orca launch receipt",
                              recovery=recovery) from exc
    except OSError as exc:
        raise LaunchError(f"could not execute Orca CLI: {exc}") from exc


def _interpret_launch_result(out, recovery, validate):
    payload, raw = _parse_payload(out)
    if payload is None:
        raise AmbiguousLaunch(
            "Orca launch outcome is unknown because the receipt was not valid JSON"
            + (f": {raw[:200]}" if raw else ""), recovery=recovery)
    if getattr(out, "returncode", 1) != 0 or payload.get("ok") is not True:
        _raise_orca_error(payload, recovery)
    return validate(payload)


def orca_launcher(agent, model, prompt, checkout, *, attempt_id=None, read_only=False,
                  supervised=False, catalog_verifier=None, capability_verifier=None,
                  runner=None):
    """Launch one worker and return structured dispatch evidence.

    ``runner``/``catalog_verifier`` are test seams.  Production callers use the
    defaults, which probe live catalogs and then issue exactly one Orca launch.
    """
    runner = runner or subprocess.run
    catalog_verifier = catalog_verifier or verify_model_pin
    capability_verifier = capability_verifier or verify_orca_agent_launch_capabilities
    verification = catalog_verifier(agent, model)

    if agent == "devin":
        if any(ord(c) < 32 and c != "\n" for c in prompt):
            raise LaunchError("unsafe control characters in prompt")
        devin_cmd = ["devin", "--model", model]
        if read_only and supervised:
            # Not a read-only proof: it makes writes visible/confirmable while
            # the supervising user watches. The checkout fingerprint remains mandatory.
            devin_cmd.extend(["--permission-mode", "normal"])
        devin_cmd.extend(["--", prompt])
        title = f"subr-{attempt_id}" if attempt_id else "subr-worker"
        cmd = [providers.orca(), "terminal", "create", "--title", title,
               "--command", shlex.join(devin_cmd), "--keep-open", "--json"]
        if read_only and supervised:
            cmd.append("--focus")
        recovery = {"kind": "terminal-title", "title": title, "command": cmd}
        out = _run_orca(cmd, checkout, runner, recovery)
        receipt = _interpret_launch_result(
            out, recovery,
            lambda payload: _validate_terminal_success(payload, title, checkout, recovery))
        receipt["model_verification"] = verification
        receipt["devin_session"] = _devin_session_pin(prompt, checkout, model)
        receipt["recovery"] = recovery
        return receipt

    if agent == "antigravity":
        capability_verifier()
        cmd = [providers.orca(), "agent", "launch", "--agent", "antigravity",
               "--model", model, "--prompt", prompt, "--json"]
        if read_only and supervised:
            cmd.append("--focus")
        recovery = {"kind": "orca-agent-retry", "command": cmd}
        out = _run_orca(cmd, checkout, runner, recovery)
        receipt = _interpret_launch_result(
            out, recovery,
            lambda payload: _validate_agent_success(payload, model, recovery))
        receipt["model_verification"] = verification
        receipt["recovery"] = _with_operation(recovery, receipt.get("operationId"))
        return receipt

    raise UnsupportedIntegration(f"agent '{agent}' is not launchable through Orca on this machine")


def _retry_agent_launch(recovery, checkout, runner):
    operation_id = recovery.get("operationId")
    if not operation_id:
        raise AmbiguousLaunch(
            "the lost agent launch has no Orca operation id; inspect the original session "
            "without sending input before deciding what happened", recovery=recovery)
    cmd = list(recovery.get("command") or [])
    if not cmd:
        raise AmbiguousLaunch("the recovery record does not contain the original launch command",
                              recovery=recovery)
    if "--retry-launch" not in cmd:
        cmd.extend(["--retry-launch", operation_id])
    out = _run_orca(cmd, checkout, runner, recovery)
    # The retry response uses the same success/error contract.  Model echo is
    # checked again; the original exact command carries the pin.
    model = cmd[cmd.index("--model") + 1] if "--model" in cmd else ""
    return _interpret_launch_result(
        out, recovery,
        lambda payload: _validate_agent_success(payload, model, recovery))


def _recover_terminal_by_title(recovery, checkout, runner):
    title = recovery.get("title")
    if not title:
        raise AmbiguousLaunch("the terminal recovery record has no unique title", recovery=recovery)
    cmd = [providers.orca(), "terminal", "list", "--json"]
    try:
        out = runner(cmd, capture_output=True, timeout=20, cwd=checkout)
    except subprocess.TimeoutExpired as exc:
        raise AmbiguousLaunch("timed out while listing terminals for launch recovery",
                              recovery=recovery) from exc
    except OSError as exc:
        raise LaunchError(f"could not execute Orca CLI: {exc}") from exc
    payload, raw = _parse_payload(out)
    if payload is None or getattr(out, "returncode", 1) != 0 or payload.get("ok") is not True:
        raise AmbiguousLaunch("could not reconcile the lost terminal-create receipt",
                              recovery=recovery, receipt=payload or raw[:200])
    terminals = payload.get("result", {}).get("terminals")
    if not isinstance(terminals, list):
        raise AmbiguousLaunch("terminal inventory response was malformed",
                              recovery=recovery, receipt=payload)
    matches = []
    for terminal in terminals:
        if not isinstance(terminal, dict) or terminal.get("title") != title:
            continue
        path = terminal.get("worktreePath")
        if path and not _same_path(path, checkout):
            continue
        matches.append(terminal)
    if len(matches) == 1:
        terminal = matches[0]
        if not terminal.get("handle"):
            raise AmbiguousLaunch("matching terminal has no usable handle",
                                  recovery=recovery, receipt=payload)
        return {"format": "orca-terminal-create", "terminal": terminal,
                "handle": terminal["handle"], "title": title, "recovered": True,
                "model_echo": {"status": "not-reported", "fields": []}}
    if matches:
        raise AmbiguousLaunch(f"multiple terminals match recovery title {title!r}",
                              recovery=recovery, receipt=payload)
    raise AmbiguousLaunch(f"no terminal matches recovery title {title!r}",
                          recovery=recovery, receipt=payload)


def orca_recovery(recovery, checkout, *, runner=None):
    """Reconcile one ambiguous launch without starting a fresh worker."""
    runner = runner or subprocess.run
    if not isinstance(recovery, dict):
        raise AmbiguousLaunch("missing structured recovery evidence")
    kind = recovery.get("kind")
    if kind == "orca-agent-retry":
        return _retry_agent_launch(recovery, checkout, runner)
    if kind == "terminal-title":
        return _recover_terminal_by_title(recovery, checkout, runner)
    raise AmbiguousLaunch(
        "no automatic recovery is safe for this launch; inspect worktree/terminal state "
        "without sending input before deciding what happened", recovery=recovery)
