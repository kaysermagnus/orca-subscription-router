"""Real agent launching through Orca with fail-closed receipts.

The launcher contract is deliberately more precise than "a process exited":
callers receive structured evidence containing the Orca handle, exact model-pin
evidence, runtime model evidence and a recovery descriptor. Transport failures
after effects may have occurred are ambiguous and must be reconciled; they
never authorize a second fresh launch.
"""

import hashlib
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import time
from pathlib import Path

from . import capacity as CAP
from . import contexts, integrations, providers

LAUNCHABLE = {"devin", "antigravity"}
PRE_EFFECT_ERROR_CODES = {
    "invalid_argument",
    "capability_unsupported",
    "agent_unconfigured",
    "incompatible_runtime",
    # terminal-create resolves the target worktree before any terminal exists.
    "selector_not_found",
}


class LaunchError(RuntimeError):
    """A definite launch failure before effects, or a verified bad launch."""


class UnsupportedIntegration(LaunchError):
    """The agent/host integration cannot provide the required guarantees."""


class PinVerificationError(LaunchError):
    """The exact model pin could not be verified against a live catalog."""


class RuntimePreflightError(PinVerificationError):
    """The agent runtime verifiably cannot start a worker turn."""

    def __init__(self, message, evidence=None):
        super().__init__(message)
        self.evidence = evidence or {}


class PinMismatchError(LaunchError):
    """Post-launch evidence contradicts the requested model pin."""


class CapacityAdmissionError(LaunchError):
    """A metered frontier launch lacks valid final capacity admission."""


class AmbiguousLaunch(RuntimeError):
    """The launch may already have effects; reconcile before any retry."""

    def __init__(self, message, recovery=None, receipt=None):
        super().__init__(message)
        self.recovery = recovery or {"kind": "inspect-only"}
        self.receipt = receipt




def _validate_capacity_admission(admission, agent, model, prompt, attempt_id):
    """Fail closed before catalog or process effects without final admission."""
    if admission is None:
        raise CapacityAdmissionError(
            f"metered frontier launch for {agent}/{model} requires final capacity admission")
    problems = CAP.validate_admission(admission)
    if admission.get("status") != "final":
        problems.append("capacity admission status must be final")
    for key, expected in (("agent", agent), ("integration", agent),
                          ("model", model), ("attempt_id", attempt_id)):
        if admission.get(key) != expected:
            problems.append(f"capacity admission {key} does not match the launch")
    if isinstance(prompt, str):
        fingerprint = hashlib.sha256(prompt.encode()).hexdigest()
        if admission.get("instruction_fingerprint") != fingerprint:
            problems.append("capacity admission instruction fingerprint does not match the exact prompt")
    else:
        problems.append("prompt must be a string for capacity admission binding")
    if problems:
        raise CapacityAdmissionError("; ".join(problems))
    return {
        "id": admission["id"],
        "lineage_id": admission["lineage_id"],
        "version": admission["version"],
        "probe_ts": admission["probe_ts"],
        "integration": admission["integration"],
        "quota_group": admission["quota_group"],
        "instruction_fingerprint": admission["instruction_fingerprint"],
    }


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
    raise AmbiguousLaunch(f"{code}: {message}", recovery=recovery, receipt=obj)


def executable_path(name, description):
    path = shutil.which(name)
    if not path:
        raise PinVerificationError(f"{description} executable is not installed on PATH")
    return os.path.realpath(path)


def antigravity_executable():
    return executable_path("agy", "agy")


def devin_executable():
    return executable_path("devin", "Devin")


def _parse_devin_version(text):
    """Version evidence anchored to the devin product line, never bare semver noise.

    Observed formats are single-purpose lines — ``devin 3000.18.13 (hash)`` for the
    CLI and ``devin daemon 3000.18.13+hash running (pid N), N sessions loaded`` for
    the daemon — so the version immediately follows the product token at line
    start. Session, model or runtime versions elsewhere in a status report are
    not the CLI/daemon version: noise must neither satisfy nor contradict the
    comparison."""
    match = re.search(
        r"(?im)^devin\s+(?:daemon\s+)?(\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?)\b",
        text or "")
    if not match:
        return None
    return match.group(1)


def _version_core(version):
    return (version or "").split("+", 1)[0]


def devin_runtime_preflight(devin_path=None, runner=None, timeout=8):
    """Verify the Devin daemon and CLI can start a turn together.

    A running daemon behind the CLI version blocks new sessions before prompt
    submission. The check is read-only and returns structured evidence when the
    runtime is usable; mismatch or uninspectable runtime state fails closed.
    """
    path = devin_path or devin_executable()
    runner = runner or subprocess.run
    evidence = {
        "method": "devin-cli-daemon-version-preflight",
        "devin_path": path,
        "checked_ts": time.time(),
    }
    commands = {
        "cli": [path, "--version"],
        "daemon": [path, "daemon", "status"],
    }
    texts = {}
    for name, cmd in commands.items():
        try:
            out = runner(cmd, capture_output=True, timeout=timeout)
        except (OSError, subprocess.SubprocessError) as exc:
            evidence[f"{name}_error"] = str(exc)
            raise RuntimePreflightError(
                f"cannot inspect Devin {name} runtime version: {exc}", evidence) from exc
        evidence[f"{name}_command"] = cmd
        evidence[f"{name}_returncode"] = out.returncode
        text = (_decode(out.stdout) + "\n" + _decode(out.stderr)).strip()
        # parsing consumes the full output; only the stored evidence is truncated
        texts[name] = text
        evidence[f"{name}_output_excerpt"] = text[:240]
        if out.returncode != 0:
            raise RuntimePreflightError(
                f"cannot inspect Devin {name} runtime version (exit {out.returncode}): "
                f"{text[:160] or 'no output'}", evidence)

    cli_version = _parse_devin_version(texts["cli"])
    if not cli_version:
        raise RuntimePreflightError(
            "cannot parse the Devin CLI version; runtime launch capability is unverifiable",
            evidence)
    evidence["cli_version"] = cli_version

    daemon_text = texts["daemon"]
    daemon_version = _parse_devin_version(daemon_text)
    if not daemon_version:
        # the not-running bypass exists only when no version evidence exists at
        # all: a parseable version IS the running daemon reporting itself. And
        # even then a positive running indicator anywhere in the output (a pid
        # line, loaded sessions) dominates negation words that may be noise
        # from session summaries — doubt always fails closed, never open
        lowered = daemon_text.lower()
        positive_running = (re.search(r"running\s*\(pid", lowered) is not None
                            or "sessions loaded" in lowered)
        # anchored to the explicit daemon state line observed in practice
        # ("devin daemon is not running"): state words anywhere else in the
        # output — session summaries, worker noise — are not daemon state
        negated = re.search(
            r"(?im)^devin\s+daemon\s+is\s+(?:not\s+running|stopped)\b", daemon_text) is not None
        if negated and not positive_running:
            evidence["daemon_running"] = False
            evidence["compatible"] = True
            evidence["detail"] = "no stale running daemon; a new launch starts the current CLI runtime"
            return evidence
        raise RuntimePreflightError(
            "cannot parse the running Devin daemon version; runtime launch capability is unverifiable",
            evidence)
    evidence.update(daemon_running=True, daemon_version=daemon_version)
    if _version_core(daemon_version) != _version_core(cli_version):
        evidence["compatible"] = False
        raise RuntimePreflightError(
            "Devin daemon/CLI version mismatch: "
            f"daemon {daemon_version}, CLI {cli_version}. New sessions can freeze before "
            "prompt submission; run `devin daemon stop` and retry — the daemon restarts "
            "at the CLI version on demand.", evidence)
    evidence["compatible"] = True
    return evidence


def _require_devin_launch_capabilities():
    try:
        out = subprocess.run([devin_executable(), "--help"], capture_output=True, timeout=12)
    except (OSError, subprocess.SubprocessError) as exc:
        raise PinVerificationError(f"cannot inspect Devin launch capabilities: {exc}") from exc
    if out.returncode != 0:
        raise PinVerificationError("cannot inspect Devin launch capabilities")
    text = _decode(out.stdout) + "\n" + _decode(out.stderr)
    flags = set(re.findall(r"(?<!\S)--[a-z0-9-]+", text))
    missing = [flag for flag in ("--process-model", "--permission-mode", "--model", "--print",
                                 "--respect-workspace-trust")
               if flag not in flags]
    for required in ("in-process", "dangerous"):
        if required not in text:
            missing.append(required)
    if missing:
        raise PinVerificationError(
            "Devin lacks launch capabilities required for pinned enforcement: " + ", ".join(missing))


def _require_antigravity_launch_capabilities():
    try:
        out = subprocess.run([antigravity_executable(), "--help"], capture_output=True, timeout=12)
    except (OSError, subprocess.SubprocessError) as exc:
        raise PinVerificationError(f"cannot inspect agy launch capabilities: {exc}") from exc
    if out.returncode != 0:
        raise PinVerificationError("cannot inspect agy launch capabilities")
    text = _decode(out.stdout) + "\n" + _decode(out.stderr)
    flags = set(re.findall(r"(?<!\S)--[a-z0-9-]+", text))
    missing = [flag for flag in ("--no-server", "--settings", "--output-format", "--print")
               if flag not in flags]
    if "stream-json" not in text:
        missing.append("stream-json")
    if missing:
        raise PinVerificationError(
            "agy lacks launch capabilities required for pinned enforcement: " + ", ".join(missing))


def antigravity_cli_models():
    """Return agy's exact launchable model slugs and display labels.

    `agy models` intentionally has no JSON mode in agy 1.6.x; its stdout contract
    is tab-separated `<slug>\t<label>` lines. The command is read-only.
    """
    _require_antigravity_launch_capabilities()
    try:
        out = subprocess.run([antigravity_executable(), "models"], capture_output=True, timeout=12)
    except (OSError, subprocess.SubprocessError) as exc:
        raise PinVerificationError(f"cannot query agy model catalog: {exc}") from exc
    if out.returncode != 0:
        detail = _decode(out.stderr).strip()[:200]
        raise PinVerificationError(f"cannot query agy model catalog: {detail or out.returncode}")
    stdout = _decode(out.stdout)
    models = {}
    for line in stdout.splitlines():
        if not line.strip():
            continue
        slug, sep, label = line.partition("\t")
        if not sep or not slug.strip() or not label.strip():
            raise PinVerificationError("agy model catalog output was malformed")
        models[slug.strip()] = label.strip()
    if not models:
        raise PinVerificationError("agy model catalog is empty")
    return models


def _effort_values(entry):
    values = []
    for item in entry.get("efforts") or []:
        value = item.get("value") if isinstance(item, dict) else item
        if isinstance(value, str) and value:
            values.append(value.lower())
    return values


def resolve_antigravity_cli_model(model, entry, cli_models):
    """Resolve Orca's effort-independent id to one exact `agy --model` slug."""
    if model in cli_models:
        return {"cli_model": model, "cli_label": cli_models[model],
                "effort": None, "resolution": "exact-cli-slug"}
    declared = entry.get("declaredDefaultEffort") or entry.get("defaultEffort")
    if declared:
        declared = str(declared).lower()
        candidate = f"{model}-{declared}"
        if candidate in cli_models:
            return {"cli_model": candidate, "cli_label": cli_models[candidate],
                    "effort": declared, "resolution": "provider-default-effort"}
        raise PinVerificationError(
            f"Antigravity model '{model}' declares default effort '{declared}', "
            f"but exact agy slug '{candidate}' is not currently launchable")
    candidate = f"{model}-high"
    if candidate in cli_models:
        return {"cli_model": candidate, "cli_label": cli_models[candidate],
                "effort": "high", "resolution": "subr-default-high-effort"}
    efforts = ",".join(_effort_values(entry)) or "none reported"
    raise PinVerificationError(
        f"Antigravity model '{model}' has no exact agy CLI slug at the pinned "
        f"resolution (efforts: {efforts})")


def verify_model_pin(agent, model):
    """Validate the exact pinned model against live provider catalogs."""
    if agent == "devin":
        runtime_preflight = devin_runtime_preflight()
        _require_devin_launch_capabilities()
        try:
            models = providers.free_swe_models()
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError,
                AttributeError, json.JSONDecodeError) as exc:
            raise PinVerificationError(f"cannot verify Devin model catalog: {exc}") from exc
        entry = models.get(model)
        if entry:
            return {
                "method": "devin-cli-catalog",
                "catalog": "devin models list --format json",
                "verified_free": True,
                "model": model,
                "family": entry.get("family"),
                "level": entry.get("level"),
                "max_context_tokens": entry.get("max_context_tokens"),
                "devin_path": devin_executable(),
                "runtime_preflight": runtime_preflight,
            }
        # Governed metered frontier: exact catalog verification plus explicit
        # operator opt-in. Both must hold; catalog presence alone is never
        # sufficient to launch a metered variant.
        governed = providers.governed_devin_frontier_model(model)
        if governed is not None:
            try:
                variant = providers.devin_catalog_variants().get(model)
            except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError,
                    AttributeError, json.JSONDecodeError) as exc:
                raise PinVerificationError(f"cannot verify Devin model catalog: {exc}") from exc
            if (variant is not None
                    and variant.get("hosted_family") == governed.get("hosted_family")
                    and providers.valid_metered_catalog_variant(variant)):
                return {
                    "method": "devin-cli-catalog",
                    "catalog": "devin models list --format json",
                    "verified_free": False,
                    "metered_frontier": True,
                    "model": model,
                    "family": governed.get("family"),
                    "level": governed.get("effort"),
                    "hosted_family": governed.get("hosted_family"),
                    "cost_tier": variant.get("cost_tier"),
                    "cost_summary": variant.get("cost_summary"),
                    "max_context_tokens": variant.get("max_context_tokens"),
                    "devin_path": devin_executable(),
                    "runtime_preflight": runtime_preflight,
                }
        raise PinVerificationError(
            f"Devin model '{model}' is neither a standalone SWE variant currently marked Free "
            "nor an operator-enabled metered frontier variant verified in the live catalog")
    if agent == "antigravity":
        try:
            payload = providers.probe(providers.orca(), "agent", "models", "--agent", "antigravity")
            result = payload["result"]
            if isinstance(result, dict):
                raw_models = result.get("models", [])
                origin = result.get("origin")
                fetched_at = result.get("fetchedAt")
            else:
                agent_entry = next((a for a in result if a.get("agent") == "antigravity"), {})
                raw_models = agent_entry.get("models", [])
                origin = agent_entry.get("origin")
                fetched_at = agent_entry.get("fetchedAt")
            models = {m.get("id"): m for m in raw_models if isinstance(m, dict)}
            cli_models = antigravity_cli_models()
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError,
                AttributeError, json.JSONDecodeError, PinVerificationError) as exc:
            if isinstance(exc, PinVerificationError):
                raise
            raise PinVerificationError(f"cannot verify Antigravity model catalog: {exc}") from exc
        entry = models.get(model)
        if not entry:
            raise PinVerificationError(
                f"Antigravity model '{model}' is not an exact id in the current Orca catalog")
        resolved = resolve_antigravity_cli_model(model, entry, cli_models)
        return {
            "method": "orca-agent-models+agy-cli-catalog",
            "catalog": "orca agent models --agent antigravity --json; agy models",
            "model": model,
            "label": entry.get("label"),
            "origin": origin,
            "fetched_at": fetched_at,
            "agy_path": antigravity_executable(),
            **resolved,
        }
    raise UnsupportedIntegration(f"agent '{agent}' has no supported pinned launch integration")


def _same_path(left, right):
    """Canonical absolute-path equality; empty/relative evidence never binds."""
    if not isinstance(left, str) or not isinstance(right, str):
        return False
    if not left or not right or not os.path.isabs(left) or not os.path.isabs(right):
        return False
    try:
        return os.path.realpath(left) == os.path.realpath(right)
    except (OSError, TypeError, ValueError):
        return False


def _path_within(path, parent):
    try:
        real_path = os.path.realpath(path)
        real_parent = os.path.realpath(parent)
        return os.path.commonpath([real_path, real_parent]) == real_parent
    except (OSError, TypeError, ValueError):
        return False


def _terminal_worktree_path(terminal):
    """Best-effort canonical checkout binding from current Orca receipt shapes."""
    direct = terminal.get("worktreePath")
    if isinstance(direct, str) and direct:
        return direct
    worktree_id = terminal.get("worktreeId")
    if isinstance(worktree_id, str) and "::" in worktree_id:
        candidate = worktree_id.split("::", 1)[1]
        if candidate:
            return candidate
    return None


def _validate_terminal_success(obj, title, checkout, recovery):
    result = obj.get("result") if isinstance(obj, dict) else None
    terminal = result.get("terminal") if isinstance(result, dict) else None
    if not isinstance(terminal, dict) or not isinstance(terminal.get("handle"), str) or not terminal["handle"]:
        raise AmbiguousLaunch("Orca terminal-create response has no usable terminal handle",
                              recovery=recovery, receipt=obj)
    worktree_path = _terminal_worktree_path(terminal)
    if not worktree_path or not _same_path(worktree_path, checkout):
        raise AmbiguousLaunch(
            f"terminal was created without a verified binding to checkout {checkout!r}",
            recovery=recovery, receipt=obj)
    return {
        "format": "orca-terminal-create",
        "terminal": terminal,
        "handle": terminal["handle"],
        "title": title,
    }


def _devin_session_pin(prompt, checkout, model, timeout=2.0):
    """Audit the private Devin CLI journal for the exact prompt and model.

    The schema is private, so schema errors are unsupported rather than trusted.
    A contradictory row for this checkout is a hard mismatch; absence is pending
    because prompt journaling can lag terminal creation.
    """
    path = Path(os.getenv("SUBR_DEVIN_DB") or "~/.local/share/devin/cli/sessions.db").expanduser()
    if not path.is_file():
        return {"status": "pending", "reason": "Devin session database is absent; the journal may not be initialized yet"}
    deadline = time.time() + timeout
    while True:
        try:
            db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
            try:
                rows = db.execute(
                    """
                    SELECT s.id, s.model, s.agent_mode, s.working_directory, p.timestamp
                    FROM prompt_history p JOIN sessions s ON s.id = p.session_id
                    WHERE p.content = ? AND COALESCE(p.is_shell, 0) = 0
                    ORDER BY p.timestamp DESC LIMIT 10
                    """, (prompt,)).fetchall()
            finally:
                db.close()
        except sqlite3.OperationalError as exc:
            detail = str(exc).lower()
            if "locked" in detail or "busy" in detail:
                return {"status": "pending", "reason": f"Devin session database is temporarily locked: {exc}"}
            return {"status": "unsupported", "reason": f"Devin session schema unreadable: {exc}"}
        except sqlite3.Error as exc:
            return {"status": "unsupported", "reason": f"Devin session schema unreadable: {exc}"}
        wrong_checkout = 0
        for sid, actual_model, agent_mode, workdir, timestamp in rows:
            if not workdir or not _same_path(workdir, checkout):
                wrong_checkout += 1
                continue
            evidence = {"session_id": sid, "observed_model": actual_model,
                        "agent_mode": agent_mode, "timestamp": timestamp,
                        "working_directory": workdir}
            if actual_model != model:
                raise PinMismatchError(
                    f"Devin session {sid} used model {actual_model!r}, not pinned model {model!r}")
            return {"status": "verified", **evidence}
        if time.time() >= deadline:
            reason = "no matching prompt journal row yet"
            if wrong_checkout:
                reason += f" ({wrong_checkout} identical prompt row(s) belonged to other checkouts)"
            return {"status": "pending", "reason": reason}
        time.sleep(0.15)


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
    if not isinstance(payload, dict):
        raise AmbiguousLaunch(
            "Orca launch outcome is unknown because the receipt JSON was not an object",
            recovery=recovery, receipt=payload)
    if getattr(out, "returncode", 1) != 0 or payload.get("ok") is not True:
        _raise_orca_error(payload, recovery)
    return validate(payload)


def _validate_prompt(prompt):
    if any(ord(c) < 32 and c not in "\n\t\r" for c in prompt):
        raise LaunchError("unsafe control characters in prompt")


def _require_evidence_metadata(artifact_path, evidence_dir, instructions_path, pin_evidence_path):
    missing = [name for name, value in [
        ("artifact_path", artifact_path), ("evidence_dir", evidence_dir),
        ("instructions_path", instructions_path), ("pin_evidence_path", pin_evidence_path)]
        if not value]
    if missing:
        raise UnsupportedIntegration(
            "coordinator evidence metadata missing: " + ", ".join(missing))


def _validate_readonly_evidence_outside(checkout, paths):
    inside = [os.path.realpath(p) for p in paths if p and _path_within(p, checkout)]
    if inside:
        raise UnsupportedIntegration(
            "read-only completion evidence must live outside the checkout; refusing an "
            "artifact/inventory path that would itself change the fingerprint: " + inside[0])


def _write_json_once(path, data, description):
    try:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with open(path, "x") as f:
            json.dump(data, f, indent=1, sort_keys=True)
            f.write("\n")
    except FileExistsError as exc:
        raise LaunchError(f"{description} already exists for this attempt: {path}") from exc
    except (OSError, TypeError, ValueError) as exc:
        raise LaunchError(f"could not write {description}: {exc}") from exc


def _write_pin_evidence(path, agent, model, prompt, verification, checkout, attempt_id):
    _write_json_once(path, {
        "schema": 1,
        "agent": agent,
        "model": model,
        "attempt_id": attempt_id,
        "checkout": os.path.realpath(checkout),
        "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
        "recorded_ts": time.time(),
        "verification": verification,
    }, "pre-launch pin evidence")


def _write_text_once(path, text, description):
    try:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with open(path, "x") as f:
            f.write(text)
    except FileExistsError as exc:
        raise LaunchError(f"{description} already exists for this attempt: {path}") from exc
    except OSError as exc:
        raise LaunchError(f"could not write {description}: {exc}") from exc


def _sandbox_safe_path(path, description):
    real = os.path.realpath(path)
    if not real or '"' in real or "\\" in real or any(ord(c) < 32 for c in real):
        raise UnsupportedIntegration(
            f"{description} cannot be represented safely in a sandbox-exec profile: {real!r}")
    return real


def _write_sandbox_profile(path, checkout, protected_paths=(), denied_subpaths=()):
    """Write a process-wide macOS checkout-write denial profile.

    The profile intentionally uses ``allow default`` plus path-scoped write
    denials: read-only enforcement guarantees checkout integrity, not confinement
    of every write anywhere on the machine. Child processes, hooks and the agent
    host process all inherit the denial. Git metadata directories are explicit
    because linked worktrees store them outside the visible checkout.
    """
    real = _sandbox_safe_path(checkout, "checkout path")
    protected = [_sandbox_safe_path(item, "coordinator evidence path")
                 for item in protected_paths]
    extra_subpaths = []
    for item in denied_subpaths:
        real_item = _sandbox_safe_path(item, "git metadata path")
        if real_item != real and real_item not in extra_subpaths:
            extra_subpaths.append(real_item)
    profile = "(version 1)\n(allow default)\n"
    for item in protected:
        profile += f"(deny file-write*\n  (literal \"{item}\"))\n"
    for item in extra_subpaths:
        if not _path_within(item, real):
            profile += f"(deny file-write*\n  (subpath \"{item}\"))\n"
    profile += f"(deny file-write*\n  (subpath \"{real}\"))\n"
    _write_text_once(path, profile, "sandbox-exec profile")
    return {
        "path": path,
        "sha256": hashlib.sha256(profile.encode()).hexdigest(),
        "checkout": real,
        "git_metadata": extra_subpaths,
    }


def _permission_path(path, description):
    real = os.path.realpath(path)
    safe = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789/._-+")
    if not real or any(c not in safe for c in real):
        raise UnsupportedIntegration(
            f"{description} cannot be represented safely in an agy permission rule: {real!r}")
    return real


def _write_file_rule(path, description):
    return f"write_file({_permission_path(path, description)})"


def _read_file_rule(path, description):
    return f"read_file({_permission_path(path, description)})"


def _write_agy_settings(path, checkout, artifact_path, read_only, protected_paths,
                        extra_deny_paths=(), readable_paths=()):
    artifact_rule = _write_file_rule(artifact_path, "result artifact path")
    allow = [artifact_rule, _read_file_rule(artifact_path, "result artifact path")]
    for item in readable_paths or ():
        rule = _read_file_rule(item, "coordinator input path")
        if rule not in allow:
            allow.append(rule)
    protected = []
    for item in protected_paths:
        if item and os.path.realpath(item) != os.path.realpath(artifact_path):
            rule = _write_file_rule(item, "coordinator evidence path")
            if rule not in protected:
                protected.append(rule)
    deny = list(protected)
    if read_only:
        checkout_rule = _write_file_rule(checkout, "checkout path")
        if checkout_rule not in deny:
            deny.append(checkout_rule)
        for item in extra_deny_paths:
            rule = _write_file_rule(item, "git metadata path")
            if rule not in deny:
                deny.append(rule)
        deny.extend(rule for rule in ("command(*)", "mcp(*)") if rule not in deny)
    settings = {
        "agentMode": "" if read_only else "auto",
        "toolPermission": "request-review",
        "enableTerminalSandbox": True,
        "permissions": {
            "allow": allow,
            "deny": deny,
        },
    }
    _write_json_once(path, settings, "agy session settings")
    return settings


def _terminal_worker_exit_command(shell_command):
    """Bind Orca terminal-process liveness to the worker command.

    Orca types --command into an interactive login shell. Without this wrapper
    the shell returns to its prompt when the worker exits, so `terminal wait
    --for exit` can keep reporting liveness forever for an artifactless dead
    worker. The braces are significant: the interactive shell itself must exit
    after the foreground worker/pipeline finishes, while preserving its status.
    """
    return "{ " + shell_command + "; subr_status=$?; exit $subr_status; }"


def _terminal_create_command(title, shell_command, checkout, supervised=False):
    cmd = [providers.orca(), "terminal", "create",
           "--worktree", "path:" + os.path.abspath(checkout),
           "--title", title, "--command", _terminal_worker_exit_command(shell_command),
           "--keep-open", "--json"]
    if supervised:
        cmd.append("--focus")
    return cmd


def _copy_launch_evidence(recovery, verification, runtime_pin):
    recovery = dict(recovery)
    recovery["model_verification"] = verification
    recovery["runtime_pin"] = runtime_pin
    return recovery


def _merge_runtime_audit(runtime, audit):
    merged = dict(runtime)
    for key, value in audit.items():
        if key not in ("method", "pin"):
            merged[key] = value
    return merged


def _readonly_git_write_paths(checkout):
    """Resolve and validate repository-wide git metadata for a read-only launch."""
    try:
        root = contexts.canonical_checkout(checkout)
    except RuntimeError as exc:
        raise UnsupportedIntegration(
            f"read-only execution requires a usable git checkout root: {exc}") from exc
    if root != os.path.realpath(checkout):
        raise UnsupportedIntegration(
            "read-only execution checkout must be the git worktree root; "
            f"run from {root!r} rather than subdirectory {checkout!r}")
    try:
        return contexts.git_write_paths(root)
    except RuntimeError as exc:
        raise UnsupportedIntegration(f"cannot resolve git metadata write paths: {exc}") from exc


def _launch_devin(model, prompt, checkout, attempt_id, read_only, supervised,
                  verification, artifact_path, evidence_dir, instructions_path,
                  pin_evidence_path, runner, extra_protected_paths=(),
                  capacity_admission=None):
    _validate_prompt(prompt)
    attempt = attempt_id or "worker"
    use_sandbox = read_only and not supervised and integrations.write_sandbox_available()
    if read_only and not supervised and not use_sandbox:
        raise UnsupportedIntegration(
            "unattended Devin read-only execution requires the verified macOS "
            "sandbox-exec checkout-write boundary; run explicitly supervised instead")
    git_write_paths = _readonly_git_write_paths(checkout) if read_only else []
    devin_cmd = [verification.get("devin_path") or "devin"]
    runtime_pin = {"method": "devin-session-db", "status": "pending", "pin": model}
    sandbox = None
    stdout_path = stderr_path = None
    if use_sandbox:
        stdout_path = os.path.realpath(os.path.join(evidence_dir, f"{attempt}.devin-stdout.log"))
        stderr_path = os.path.realpath(os.path.join(evidence_dir, f"{attempt}.devin-stderr.log"))
        sandbox_path = os.path.realpath(os.path.join(evidence_dir, f"{attempt}.devin-sandbox.sb"))
        protected = ([stdout_path, stderr_path, instructions_path, pin_evidence_path, sandbox_path] +
                     list(extra_protected_paths or ()))
        _write_pin_evidence(pin_evidence_path, "devin", model, prompt, verification, checkout, attempt)
        sandbox = _write_sandbox_profile(sandbox_path, checkout, protected,
                                         denied_subpaths=git_write_paths)
        devin_cmd.extend([
            "--process-model", "in-process",
            "--permission-mode", "dangerous",
            "--respect-workspace-trust", "false",
            "--model", model,
            "-p", "--", prompt,
        ])
        launch_cmd = [integrations.MACOS_SANDBOX_EXEC, "-f", sandbox_path] + devin_cmd
        shell_command = (shlex.join(launch_cmd) + " < /dev/null > " + shlex.quote(stdout_path) +
                         " 2> " + shlex.quote(stderr_path))
        runtime_pin.update(stdout_log=stdout_path, stderr_log=stderr_path,
                           sandbox_profile=sandbox_path)
    else:
        devin_cmd.extend(["--model", model])
        if read_only and supervised:
            # supervised normal mode may need interactive permission answers;
            # keep the session interactive so the watching operator can answer
            devin_cmd.extend(["--permission-mode", "normal"])
            devin_cmd.extend(["--", prompt])
        elif not read_only:
            # dangerous mode has no interactive permission prompts to answer.
            # Print mode makes the CLI exit after the assigned turn, which is
            # what lets terminal liveness distinguish a finished artifactless
            # mutable worker from one that is still genuinely working.
            devin_cmd.extend(["--permission-mode", "dangerous"])
            devin_cmd.extend(["-p", "--", prompt])
        else:
            devin_cmd.extend(["--", prompt])
        shell_command = shlex.join(devin_cmd)
        _write_pin_evidence(pin_evidence_path, "devin", model, prompt, verification, checkout, attempt)
    title = f"subr-{attempt_id}" if attempt_id else "subr-worker"
    recovery = _copy_launch_evidence(
        {"kind": "terminal-title", "title": title, "command": None},
        verification, runtime_pin)
    cmd = _terminal_create_command(title, shell_command, checkout, supervised=read_only and supervised)
    recovery["command"] = cmd
    out = _run_orca(cmd, checkout, runner, recovery)
    receipt = _interpret_launch_result(
        out, recovery,
        lambda payload: _validate_terminal_success(payload, title, checkout, recovery))
    session = _devin_session_pin(prompt, checkout, model)
    runtime_pin = _merge_runtime_audit(runtime_pin, session)
    receipt["model_verification"] = verification
    receipt["runtime_pin"] = runtime_pin
    recovery["runtime_pin"] = runtime_pin
    if use_sandbox:
        receipt["permission_evidence"] = {
            "sandbox_profile": sandbox,
            "stdout_log": stdout_path,
            "stderr_log": stderr_path,
            "boundary": ("the sandboxed in-process CLI cannot write the checkout; bypass "
                         "permissions are used only so the coordinator artifact can be "
                         "written without interactive approval"),
        }
    receipt["recovery"] = recovery
    receipt["capacity_admission"] = capacity_admission
    return receipt


def _launch_antigravity(model, prompt, checkout, attempt_id, read_only, supervised,
                        verification, artifact_path, evidence_dir, instructions_path,
                        pin_evidence_path, runner, extra_protected_paths=(),
                        capacity_admission=None):
    _validate_prompt(prompt)
    cli_model = verification.get("cli_model")
    if not isinstance(cli_model, str) or not cli_model:
        raise PinVerificationError(
            "Antigravity catalog verification did not resolve an exact agy CLI model slug")
    attempt = attempt_id or "worker"
    git_write_paths = _readonly_git_write_paths(checkout) if read_only else []
    stream_path = os.path.realpath(os.path.join(evidence_dir, f"{attempt}.agy-stream.jsonl"))
    stderr_path = os.path.realpath(os.path.join(evidence_dir, f"{attempt}.agy-stderr.log"))
    settings_path = os.path.realpath(os.path.join(evidence_dir, f"{attempt}.agy-settings.json"))
    sandbox_path = os.path.realpath(os.path.join(evidence_dir, f"{attempt}.agy-sandbox.sb"))
    use_sandbox = read_only and integrations.write_sandbox_available()
    if read_only and not supervised and not use_sandbox:
        raise UnsupportedIntegration(
            "unattended Antigravity read-only execution requires the verified macOS "
            "sandbox-exec checkout-write boundary; run explicitly supervised instead")
    _write_pin_evidence(pin_evidence_path, "antigravity", model, prompt, verification, checkout, attempt)
    protected = ([stream_path, stderr_path, settings_path, instructions_path, pin_evidence_path,
                  sandbox_path] + list(extra_protected_paths or ()))
    sandbox = (_write_sandbox_profile(sandbox_path, checkout, protected,
                                      denied_subpaths=git_write_paths)
               if use_sandbox else None)
    settings = _write_agy_settings(
        settings_path, checkout, artifact_path, read_only, protected,
        extra_deny_paths=git_write_paths, readable_paths=extra_protected_paths)
    agy_cmd = [verification.get("agy_path") or "agy"]
    if read_only:
        agy_cmd.append("--no-server")
    agy_cmd.extend([
        "--model", cli_model,
        "--output-format", "stream-json",
        "--settings", settings_path,
        "--print=" + prompt,
    ])
    launch_cmd = ([integrations.MACOS_SANDBOX_EXEC, "-f", sandbox_path] + agy_cmd) if sandbox is not None else agy_cmd
    if read_only and supervised and sandbox is None:
        # A supervised fallback must be observable. Keep the stream-json events
        # on the focused terminal and tee the same bytes into the protected
        # runtime-pin evidence file. stderr remains in its evidence file so it
        # cannot corrupt the newline-delimited JSON stream.
        shell_command = (shlex.join(launch_cmd) + " < /dev/null 2> " + shlex.quote(stderr_path) +
                         " | tee " + shlex.quote(stream_path))
    else:
        shell_command = (shlex.join(launch_cmd) + " < /dev/null > " + shlex.quote(stream_path) +
                         " 2> " + shlex.quote(stderr_path))
    runtime_pin = {
        "method": "agy-stream-json-init",
        "status": "pending",
        "pin": cli_model,
        "stream_log": stream_path,
        "stderr_log": stderr_path,
        "settings": settings_path,
        "sandbox_profile": sandbox_path if sandbox is not None else None,
    }
    title = f"subr-{attempt_id}" if attempt_id else "subr-worker"
    recovery = _copy_launch_evidence(
        {"kind": "terminal-title", "title": title, "command": None},
        verification, runtime_pin)
    cmd = _terminal_create_command(title, shell_command, checkout, supervised=supervised)
    recovery["command"] = cmd
    out = _run_orca(cmd, checkout, runner, recovery)
    receipt = _interpret_launch_result(
        out, recovery,
        lambda payload: _validate_terminal_success(payload, title, checkout, recovery))
    receipt["model_verification"] = verification
    receipt["runtime_pin"] = runtime_pin
    if sandbox is not None:
        boundary = ("the sandboxed process cannot write the checkout; checkout write_file "
                    "actions, all shell commands and all MCP tools are also denied, while "
                    "only the coordinator artifact may be written")
    elif read_only:
        boundary = ("no OS write sandbox is available; supervised read-only execution relies on "
                    "agy session write rules, visible stream output and post-phase fingerprinting")
    else:
        boundary = "mutable auto mode; only coordinator evidence streams are protected"
    receipt["permission_evidence"] = {
        "settings_path": settings_path,
        "settings": settings,
        "sandbox_profile": sandbox,
        "boundary": boundary,
    }
    receipt["recovery"] = recovery
    receipt["capacity_admission"] = capacity_admission
    return receipt


def orca_launcher(agent, model, prompt, checkout, *, attempt_id=None, read_only=False,
                  supervised=False, artifact_path=None, evidence_dir=None,
                  instructions_path=None, pin_evidence_path=None,
                  protected_paths=None, catalog_verifier=None, runner=None,
                  capacity_admission=None):
    """Launch one worker and return structured dispatch evidence.

    ``runner``/``catalog_verifier`` are test seams. Production callers use the
    defaults, which probe live catalogs and then issue exactly one Orca terminal
    creation. Catalog evidence is written before the effect so a lost receipt is
    still reconcilable without trusting worker-supplied data.
    """
    if agent not in LAUNCHABLE:
        raise UnsupportedIntegration(f"agent '{agent}' is not launchable through Orca on this machine")
    _require_evidence_metadata(artifact_path, evidence_dir, instructions_path, pin_evidence_path)
    if read_only:
        _validate_readonly_evidence_outside(
            checkout, [artifact_path, evidence_dir, instructions_path, pin_evidence_path])
    if (agent in LAUNCHABLE and read_only and not supervised
            and not integrations.write_sandbox_available()):
        raise UnsupportedIntegration(
            f"unattended {agent} read-only execution requires the verified macOS "
            "sandbox-exec checkout-write boundary; run explicitly supervised instead")
    # Antigravity hosted launches are always metered: admission validates
    # before even the read-only catalog probe runs. For Devin the catalog
    # verdict itself decides whether the exact pin is metered, so its probe
    # runs first — but admission still validates before the first effect (the
    # terminal creation), and a governed metered frontier pin without final
    # admission fails closed rather than silently launching unadmitted.
    bound_admission = None
    if agent == "antigravity":
        bound_admission = _validate_capacity_admission(
            capacity_admission, agent, model, prompt, attempt_id)
    runner = runner or subprocess.run
    catalog_verifier = catalog_verifier or verify_model_pin
    verification = catalog_verifier(agent, model)
    if agent == "devin" and verification.get("metered_frontier"):
        bound_admission = _validate_capacity_admission(
            capacity_admission, agent, model, prompt, attempt_id)
    if agent == "devin":
        return _launch_devin(model, prompt, checkout, attempt_id, read_only, supervised,
                             verification, artifact_path, evidence_dir, instructions_path,
                             pin_evidence_path, runner,
                             extra_protected_paths=protected_paths,
                             capacity_admission=bound_admission)
    return _launch_antigravity(model, prompt, checkout, attempt_id, read_only, supervised,
                               verification, artifact_path, evidence_dir, instructions_path,
                               pin_evidence_path, runner,
                               extra_protected_paths=protected_paths,
                               capacity_admission=bound_admission)


def _audit_agy_stream(runtime, checkout, expected_pin):
    path = runtime.get("stream_log")
    if not path or not os.path.exists(path):
        return {"method": runtime.get("method"), "status": "pending", "pin": expected_pin,
                "stream_log": path, "reason": "stream-json log is absent or empty"}
    events = []
    malformed = 0
    try:
        with open(path, errors="replace") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError:
                    malformed += 1
    except OSError as exc:
        return {"method": runtime.get("method"), "status": "pending", "pin": expected_pin,
                "stream_log": path, "reason": f"stream-json log is unreadable: {exc}"}
    init_events = [e for e in events if isinstance(e, dict) and e.get("event") == "init"]
    if not init_events:
        terminal = next((e.get("result") for e in events
                         if isinstance(e, dict) and e.get("event") == "result"
                         and isinstance(e.get("result"), dict)), None)
        if terminal is not None:
            detail = terminal.get("error") or terminal.get("status") or "terminal result"
            return {"method": runtime.get("method"), "status": "unsupported", "pin": expected_pin,
                    "stream_log": path,
                    "reason": f"stream ended before init, so the selected model is unprovable: {detail}",
                    "malformed_events": malformed}
        return {"method": runtime.get("method"), "status": "pending", "pin": expected_pin,
                "stream_log": path, "reason": "stream-json init event is not yet present",
                "malformed_events": malformed}
    verified_inits = []
    for init_event in init_events:
        init = init_event.get("init") if isinstance(init_event.get("init"), dict) else {}
        actual = init.get("model")
        if not actual:
            return {"method": runtime.get("method"), "status": "unsupported", "pin": expected_pin,
                    "stream_log": path,
                    "reason": "stream-json init does not report the overridden model"}
        if actual != expected_pin:
            raise PinMismatchError(
                f"Antigravity stream used model {actual!r}, not pinned CLI slug {expected_pin!r}")
        cwd = init.get("cwd")
        if not cwd:
            return {"method": runtime.get("method"), "status": "unsupported", "pin": expected_pin,
                    "stream_log": path,
                    "reason": "stream-json init does not report the working directory"}
        if not _same_path(cwd, checkout):
            raise PinMismatchError(
                f"Antigravity stream ran in {cwd!r}, not the task checkout {checkout!r}")
        verified_inits.append((init_event, init))
    init_event, init = verified_inits[0]
    return {
        "method": runtime.get("method"),
        "status": "verified",
        "pin": expected_pin,
        "observed_model": init.get("model"),
        "stream_log": path,
        "conversation_id": init_event.get("conversation_id"),
        "cwd": init.get("cwd"),
        "permission_mode": init.get("permission_mode"),
        "init_events": len(verified_inits),
        "malformed_events": malformed,
    }


def _verified_runtime_binding_complete(runtime, method, checkout):
    """A persisted verified marker must still identify its independent evidence."""
    if method == "devin-session-db":
        return (isinstance(runtime.get("session_id"), str) and bool(runtime["session_id"]) and
                isinstance(runtime.get("working_directory"), str) and
                _same_path(runtime["working_directory"], checkout))
    if method == "agy-stream-json-init":
        return (isinstance(runtime.get("stream_log"), str) and bool(runtime["stream_log"]) and
                isinstance(runtime.get("cwd"), str) and bool(runtime["cwd"]) and
                _same_path(runtime["cwd"], checkout))
    return False


def audit_runtime_pin(agent, model, prompt, checkout, runtime, expected_pin=None):
    """Verify post-launch model evidence before accepting completion.

    ``verified`` evidence already written into the coordinator's receipt is trusted
    because workers never write orchestrator SQLite state. Anything absent,
    contradictory or version-incompatible is fail-closed.
    """
    if not isinstance(runtime, dict) or not runtime.get("method"):
        return {"status": "unsupported", "reason": "launch receipt has no runtime pin evidence"}
    expected_pin = expected_pin or runtime.get("pin") or model
    if runtime.get("pin") != expected_pin:
        raise PinMismatchError(
            f"runtime pin evidence is for {runtime.get('pin')!r}, not {expected_pin!r}")
    method = runtime["method"]
    expected_method = {"devin": "devin-session-db",
                       "antigravity": "agy-stream-json-init"}.get(agent)
    if method != expected_method:
        return {"status": "unsupported", "method": method,
                "reason": f"runtime evidence method {method!r} does not belong to agent {agent!r}"}
    if runtime.get("status") == "verified":
        observed = runtime.get("observed_model")
        if observed != expected_pin:
            raise PinMismatchError(
                f"recorded runtime model {observed!r}, not pinned model {expected_pin!r}")
        if method == "agy-stream-json-init" and runtime.get("cwd") and not _same_path(runtime["cwd"], checkout):
            raise PinMismatchError(
                f"recorded Antigravity stream ran in {runtime['cwd']!r}, not the task checkout {checkout!r}")
        if (method == "devin-session-db" and runtime.get("working_directory") and
                not _same_path(runtime["working_directory"], checkout)):
            raise PinMismatchError(
                f"recorded Devin session ran in {runtime['working_directory']!r}, not the task checkout {checkout!r}")
        if _verified_runtime_binding_complete(runtime, method, checkout):
            return runtime
    if method == "devin-session-db":
        audit = _devin_session_pin(prompt, checkout, expected_pin, timeout=0)
        return _merge_runtime_audit(
            {"method": method, "status": audit.get("status", "pending"), "pin": expected_pin}, audit)
    if method == "agy-stream-json-init":
        return _audit_agy_stream(runtime, checkout, expected_pin)
    return {"status": "unsupported", "method": method,
            "reason": f"unknown runtime pin evidence method {method!r}"}


def _visual_pane_handles(node):
    """Yield terminal handles from Orca's visual-layout pane tree."""
    if not isinstance(node, dict):
        return
    if node.get("type") in ("split", "pane-split"):
        yield from _visual_pane_handles(node.get("first"))
        yield from _visual_pane_handles(node.get("second"))
        return
    handle = node.get("handle")
    if isinstance(handle, str) and handle:
        yield handle


def _visual_groups(node):
    if not isinstance(node, dict):
        return
    if node.get("type") in ("split", "pane-split"):
        yield from _visual_groups(node.get("first"))
        yield from _visual_groups(node.get("second"))
        return
    if isinstance(node.get("tabs"), list):
        yield node


def _visual_title_handles(layouts, title):
    """Handles under stable visual tab titles (not agent-repaintable pane titles)."""
    handles = set()
    if not isinstance(layouts, list):
        return handles
    for layout in layouts:
        if not isinstance(layout, dict):
            continue
        for group in _visual_groups(layout.get("root")):
            for tab in group["tabs"]:
                if isinstance(tab, dict) and tab.get("title") == title:
                    handles.update(_visual_pane_handles(tab.get("panes")))
    return handles


def _recover_terminal_by_title(recovery, checkout, runner):
    title = recovery.get("title")
    if not title:
        raise AmbiguousLaunch("the terminal recovery record has no unique title", recovery=recovery)
    cmd = [providers.orca(), "terminal", "list", "--include-visual-layouts", "--json"]
    try:
        out = runner(cmd, capture_output=True, timeout=20, cwd=checkout)
    except subprocess.TimeoutExpired as exc:
        raise AmbiguousLaunch("timed out while listing terminals for launch recovery",
                              recovery=recovery) from exc
    except OSError as exc:
        raise LaunchError(f"could not execute Orca CLI: {exc}") from exc
    payload, raw = _parse_payload(out)
    if (payload is None or not isinstance(payload, dict) or
            getattr(out, "returncode", 1) != 0 or payload.get("ok") is not True):
        raise AmbiguousLaunch("could not reconcile the lost terminal-create receipt",
                              recovery=recovery, receipt=payload if payload is not None else raw[:200])
    result = payload.get("result")
    if not isinstance(result, dict):
        raise AmbiguousLaunch("terminal inventory response was malformed",
                              recovery=recovery, receipt=payload)
    terminals = result.get("terminals")
    if not isinstance(terminals, list):
        raise AmbiguousLaunch("terminal inventory response was malformed",
                              recovery=recovery, receipt=payload)
    title_handles = _visual_title_handles(result.get("visualLayouts"), title)
    matches = []
    for terminal in terminals:
        if not isinstance(terminal, dict) or terminal.get("handle") not in title_handles:
            continue
        path = _terminal_worktree_path(terminal)
        if not path or not _same_path(path, checkout):
            continue
        matches.append(terminal)
    if len(matches) == 1:
        terminal = matches[0]
        if not terminal.get("handle"):
            raise AmbiguousLaunch("matching terminal has no usable handle",
                                  recovery=recovery, receipt=payload)
        receipt = {"format": "orca-terminal-create", "terminal": terminal,
                   "handle": terminal["handle"], "title": title, "recovered": True}
        for key in ("model_verification", "runtime_pin", "permission_evidence"):
            if key in recovery:
                receipt[key] = recovery[key]
        receipt["recovery"] = recovery
        return receipt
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
    if kind == "terminal-title":
        return _recover_terminal_by_title(recovery, checkout, runner)
    raise AmbiguousLaunch(
        "no automatic recovery is safe for this launch; inspect worktree/terminal state "
        "without sending input before deciding what happened", recovery=recovery)
