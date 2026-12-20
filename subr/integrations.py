"""Verified per-agent launch integrations and read-only enforcement matrix.

This module is intentionally conservative.  A mode is marked ``enforced`` only
when the current CLI contract can prevent checkout writes while still allowing
the coordinator-chosen result artifact to be written.  Modes that merely make
writes less likely, depend on user-specific settings, or prevent the artifact
write too are not enforcement for this workflow.
"""

ENFORCED = "enforced"
SUPERVISED = "supervised"
UNSUPPORTED = "unsupported"

READ_ONLY_ROLES = {"research", "review"}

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
            "kind": "orca-agent-launch",
            "model_pin": "exact provider model id passed as `orca agent launch --model <id>` "
                         "after validation against the current Orca model catalog",
            "receipt": "`orca agent launch --json` -> result.outcome.handle, result.operationId "
                       "and result.prompt.outcome",
            "recovery": "idempotent Orca replay with `--retry-launch <operationId>`",
        },
        "read_only": {
            "mode": SUPERVISED,
            "enforcement_flags": [],
            "supervised_flags": ["orca agent launch --focus"],
            "fingerprint": "required",
            "evidence": [
                "agy 1.6.1 accepts only --mode accept-edits, auto or plan; it has no "
                "read-only/ask mode.",
                "agy --mode plan is not verified as a path-scoped write sandbox and is not "
                "compatible with a worker writing the coordinator's result artifact.",
                "agy --sandbox is documented as terminal restrictions, not a boundary around "
                "agent file-edit tools.",
                "`orca agent launch` exposes no per-launch permission-mode override, so the "
                "user's agent permission setting cannot be treated as enforcement.",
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
    return integration(agent).get("read_only", {}).get("mode", UNSUPPORTED)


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
    return {
        "agent": agent,
        "mode": ro.get("mode", UNSUPPORTED),
        "enforcement_flags": list(ro.get("enforcement_flags", [])),
        "supervised_flags": list(ro.get("supervised_flags", [])),
        "fingerprint": ro.get("fingerprint", "required"),
        "launch_kind": launch.get("kind", "unsupported"),
        "basis": list(ro.get("evidence", [])),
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
        if ro.get("mode") == ENFORCED:
            enforcement = "enforced: " + ", ".join(ro.get("enforcement_flags", []))
            fallback = "not required"
        elif ro.get("mode") == SUPERVISED:
            enforcement = "none verified; fingerprint mandatory"
            fallback = "explicit per-launch supervision: " + ", ".join(ro.get("supervised_flags", []))
        else:
            enforcement = "unsupported"
            fallback = "blocked"
        lines.append(f"| {agent} | {integration_text} | {pin} | {enforcement} | {fallback} | {recovery} |")
    return "\n".join(lines)
