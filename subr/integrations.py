"""Verified per-agent launch integrations and read-only enforcement matrix.

This module is intentionally conservative.  A mode is marked ``enforced`` only
when the current CLI contract can prevent checkout writes while still allowing
the coordinator-chosen result artifact to be written.  Modes that merely make
writes less likely, depend on user-specific settings, or prevent the artifact
write too are not enforcement for this workflow.
"""

import os
import sys

ENFORCED = "enforced"
SUPERVISED = "supervised"
UNSUPPORTED = "unsupported"

READ_ONLY_ROLES = {"research", "review"}


MACOS_SANDBOX_EXEC = "/usr/bin/sandbox-exec"


def antigravity_write_sandbox_available():
    """Whether this host has the verified checkout-write sandbox primitive."""
    return (sys.platform == "darwin" and os.path.isfile(MACOS_SANDBOX_EXEC)
            and os.access(MACOS_SANDBOX_EXEC, os.X_OK))


# Versions/capabilities verified on 2026-12-19 against the installed CLIs and
# Orca's bundled launch implementation.  Do not upgrade a matrix entry on the
# basis of a flag name alone: the flag must be artifact-compatible and its
# write boundary must be verified.
AGENT_INTEGRATIONS = {
    "devin": {
        "launch": {
            "supported": True,
            "kind": "orca-terminal-command",
            "model_pin": "exact Devin CLI model UID passed as `devin --model <uid>`; "
                         "the uid must be a standalone SWE variant currently marked Free",
            "receipt": "`orca terminal create --json` -> result.terminal.handle",
            "recovery": "unique per-attempt terminal title reconciliation",
        },
        "read_only": {
            "mode": SUPERVISED,
            "enforcement_flags": [],
            "supervised_flags": ["devin --permission-mode normal", "orca terminal create --focus"],
            "fingerprint": "required",
            "evidence": [
                "Devin CLI 3000.17.20 exposes permission modes normal, accept-edits, smart, "
                "dangerous and autonomous; none is a read-only mode.",
                "Devin --sandbox is documented as Research Preview sandboxing for exec-tool "
                "processes, not as a path-scoped write boundary for edit/write tools.",
                "No verified mode can deny checkout writes while permitting only the "
                "coordinator's result artifact.",
            ],
        },
    },
    "antigravity": {
        "launch": {
            "supported": True,
            "kind": "orca-terminal-direct-headless-agy",
            "model_pin": "exact agy CLI slug passed as `agy --model <slug>` after resolving the "
                         "effort-independent Orca catalog id against `agy models`; the "
                         "stream-json init event must echo that slug before completion is accepted",
            "receipt": "`orca terminal create --json` -> result.terminal.handle; runtime pin "
                       "evidence is the shell-captured stream-json init event",
            "recovery": "unique per-attempt terminal title reconciliation",
        },
        "read_only": {
            "mode": ENFORCED,
            "enforcement_flags": [
                "sandbox-exec -f <attempt-profile> with deny file-write*(subpath <checkout>)",
                "agy --settings <attempt-settings.json> (session-scoped)",
                "agentMode=auto and enableTerminalSandbox=true",
                "permissions.deny: write_file(<checkout>), command(*), mcp(*)",
                "permissions.allow: write_file(<result-artifact>)",
                "permissions.deny: write_file(<stream/settings/pin-evidence>)",
            ],
            "supervised_flags": ["orca terminal create --focus"],
            "fingerprint": "required",
            "evidence": [
                "agy 1.6.1 --settings accepts a session-scoped JSON file, validates it "
                "against the settings schema and never saves it back to disk.",
                "Antigravity permission deny rules block actions in every mode; write_file "
                "directory targets apply recursively and command(*) / mcp(*) close the shell "
                "and MCP bypasses.",
                "The macOS sandbox-exec profile wraps the entire agy process, so checkout-write "
                "denial also covers host-process write_file operations, lifecycle hooks, plugins "
                "and child commands rather than relying only on the agent permission engine.",
                "sandbox-exec is a Darwin-only primitive; on hosts without it Antigravity "
                "read-only work is supervised rather than unattended.",
                "The enforcement boundary is checkout integrity: the artifact itself must be "
                "outside the checkout, while writes elsewhere remain outside the fingerprint's scope.",
                "Headless auto mode soft-denies unapproved actions; the exact artifact path is "
                "explicitly allowed so the result channel remains usable.",
            ],
        },
    },
    # These subscriptions remain routable in previews, but there is no verified
    # subr launch integration for them.  Execution inventory excludes them;
    # if no supported substitute exists the phase blocks instead of launching.
    "claude": {
        "launch": {
            "supported": False,
            "kind": "unsupported",
            "reason": "no verified subr launch/receipt/artifact integration",
        },
        "read_only": {
            "mode": UNSUPPORTED,
            "enforcement_flags": [],
            "supervised_flags": [],
            "fingerprint": "required",
            "evidence": ["integration not established"],
        },
    },
    "codex": {
        "launch": {
            "supported": False,
            "kind": "unsupported",
            "reason": "no verified subr launch/receipt/artifact integration",
        },
        "read_only": {
            "mode": UNSUPPORTED,
            "enforcement_flags": [],
            "supervised_flags": [],
            "fingerprint": "required",
            "evidence": ["integration not established"],
        },
    },
    "copilot": {
        "launch": {
            "supported": False,
            "kind": "unsupported",
            "reason": "no verified subr launch/receipt/artifact integration",
        },
        "read_only": {
            "mode": UNSUPPORTED,
            "enforcement_flags": [],
            "supervised_flags": [],
            "fingerprint": "required",
            "evidence": ["integration not established"],
        },
    },
}


def integration(agent):
    """Return the integration entry for an agent, or a closed default."""
    entry = AGENT_INTEGRATIONS.get(agent)
    if entry is not None:
        return entry
    return {
        "launch": {"supported": False, "kind": "unsupported",
                   "reason": f"no verified integration for agent '{agent}'"},
        "read_only": {"mode": UNSUPPORTED, "enforcement_flags": [],
                      "supervised_flags": [], "fingerprint": "required",
                      "evidence": ["integration not established"]},
    }


def launch_supported(agent):
    return integration(agent).get("launch", {}).get("supported") is True


def readonly_mode(agent):
    mode = integration(agent).get("read_only", {}).get("mode", UNSUPPORTED)
    if agent == "antigravity" and mode == ENFORCED and not antigravity_write_sandbox_available():
        return SUPERVISED
    return mode


def execution_inventory(inventory):
    """The subset of inventory entries that can actually be launched by subr."""
    return [m for m in inventory if launch_supported(m.get("sub"))]


def readonly_requires_supervision(agent):
    return readonly_mode(agent) == SUPERVISED


def readonly_enforcement_evidence(agent):
    """Small JSON-safe evidence object recorded on every read-only dispatch."""
    entry = integration(agent)
    ro = entry.get("read_only", {})
    launch = entry.get("launch", {})
    mode = readonly_mode(agent)
    basis = list(ro.get("evidence", []))
    if agent == "antigravity" and ro.get("mode") == ENFORCED and mode != ENFORCED:
        basis.append("host lacks the verified sandbox-exec checkout-write boundary")
    return {
        "agent": agent,
        "mode": mode,
        "enforcement_flags": list(ro.get("enforcement_flags", [])) if mode == ENFORCED else [],
        "supervised_flags": list(ro.get("supervised_flags", [])) if mode == SUPERVISED else [],
        "fingerprint": ro.get("fingerprint", "required"),
        "launch_kind": launch.get("kind", "unsupported"),
        "basis": basis,
    }


def matrix_markdown():
    """Human-readable matrix used by docs and tests as the canonical summary."""
    lines = [
        "| agent | launch integration | pinned model channel | read-only enforcement | supervised fallback | receipt recovery |",
        "|---|---|---|---|---|---|",
    ]
    for agent in sorted(AGENT_INTEGRATIONS):
        entry = AGENT_INTEGRATIONS[agent]
        launch = entry["launch"]
        ro = entry["read_only"]
        if launch.get("supported"):
            integration_text = launch["kind"]
            pin = launch["model_pin"]
            recovery = launch["recovery"]
        else:
            integration_text = "unsupported"
            pin = launch.get("reason", "not established")
            recovery = "none"
        declared_mode = ro.get("mode")
        mode = readonly_mode(agent)
        if mode == ENFORCED:
            enforcement = "enforced: " + ", ".join(ro.get("enforcement_flags", []))
            fallback = "not required"
        elif mode == SUPERVISED:
            if declared_mode == ENFORCED:
                enforcement = "unavailable on this host; fingerprint mandatory"
            else:
                enforcement = "none verified; fingerprint mandatory"
            fallback = "explicit per-launch supervision: " + ", ".join(ro.get("supervised_flags", []))
        else:
            enforcement = "unsupported"
            fallback = "blocked"
        lines.append(f"| {agent} | {integration_text} | {pin} | {enforcement} | {fallback} | {recovery} |")
    return "\n".join(lines)
