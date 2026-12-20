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


def write_sandbox_available():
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
            "mode": ENFORCED,
            "enforcement_flags": [
                "sandbox-exec -f <attempt-profile> with deny file-write*(subpath <checkout>) "
                "plus external git metadata subpaths",
                "devin --process-model in-process --permission-mode dangerous "
                "--respect-workspace-trust false -p",
            ],
            "supervised_flags": ["devin --permission-mode normal", "orca terminal create --focus"],
            "fingerprint": "required",
            "evidence": [
                "Devin CLI 3000.17.20 documents --process-model in-process as the alternative "
                "to the shared background daemon, so the whole worker process tree can inherit "
                "the macOS checkout-write denial.",
                "dangerous/bypass mode is used only inside that OS-enforced boundary so direct "
                "edit/write tools can write the coordinator artifact without interactive approval; "
                "it is not itself the enforcement mechanism.",
                "The macOS sandbox-exec profile wraps the entire CLI process, covering direct "
                "edit/write tools, hooks, plugins, MCP/server children and shell commands rather "
                "than relying only on the agent permission engine.",
                "sandbox-exec is a Darwin-only primitive; on hosts without it Devin read-only "
                "work is supervised rather than unattended.",
                "The enforcement boundary is local checkout integrity: the artifact itself must "
                "be outside the checkout, while writes elsewhere remain outside the fingerprint's scope.",
                "Repository metadata is part of checkout integrity: gitdir and git-common-dir are "
                "resolved with git rev-parse and explicitly denied when linked worktrees place them "
                "outside the visible checkout.",
                "Orca terminal-create transport probes on 2026-12-20 preserved a 117000-byte "
                "multiline shell-quoted prompt byte-for-byte in the worker argv.",
                "Launches pass --worktree path:<checkout>; Orca probes showed unregistered paths "
                "fail as selector_not_found before a terminal exists instead of falling back to "
                "the active workspace, and managed checkouts bind the receipt to the exact path.",
                "macOS probes on 2026-12-20 verified that file-write* literal denials block append, "
                "create, unlink and rename of coordinator evidence files through both /var and "
                "/private/var symlink aliases; inherited stdout/stderr streams are diagnostic "
                "evidence, not tamper-proof audit channels.",
                "A live supervised review on 2026-12-20 ran devin/swe-2-1-max inside this boundary, "
                "verified the exact runtime model in the private session journal, accepted a valid "
                "result artifact and matched the dispatch checkout fingerprint.",
                "The boundary is practical checkout-write enforcement for agent tools and child "
                "processes, not a hardened adversarial confinement or network boundary.",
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
                "sandbox-exec -f <attempt-profile> with deny file-write*(subpath <checkout>) "
                "plus external git metadata subpaths",
                "agy --no-server --settings <attempt-settings.json> (session-scoped)",
                "agentMode default ('') and toolPermission=request-review; enableTerminalSandbox=true",
                "permissions.deny: write_file(<checkout>), write_file(<git-metadata>), command(*), mcp(*)",
                "permissions.allow: write_file/read_file(<result-artifact>) plus "
                "read_file(<coordinator-input-references>)",
                "permissions.deny: write_file(<stream/settings/pin-evidence>)",
            ],
            "supervised_flags": ["orca terminal create --focus",
                                 "visible stream-json piped through tee into protected evidence"],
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
                "Repository metadata is part of checkout integrity: gitdir and git-common-dir are "
                "resolved with git rev-parse and explicitly denied when linked worktrees place them "
                "outside the visible checkout.",
                "Orca terminal-create transport probes on 2026-12-20 preserved a 117000-byte "
                "multiline shell-quoted prompt byte-for-byte in the worker argv.",
                "Launches pass --worktree path:<checkout>; Orca probes showed unregistered paths "
                "fail as selector_not_found before a terminal exists instead of falling back to "
                "the active workspace, and managed checkouts bind the receipt to the exact path.",
                "macOS probes on 2026-12-20 verified that file-write* literal denials block append, "
                "create, unlink and rename of coordinator evidence files through both /var and "
                "/private/var symlink aliases; inherited stdout/stderr streams are diagnostic "
                "evidence, not tamper-proof audit channels.",
                "Official headless documentation says a valid --model override is reported as the "
                "model in use and an unknown override exits instead of silently falling back. This "
                "verifies CLI model selection; it is not a cryptographic attestation of the provider's "
                "internal serving deployment.",
                "agy --help documents --no-server as using an embedded language server rather "
                "than attaching to or starting a shared server, keeping tool/hook/plugin children "
                "inside the sandboxed process tree.",
                "Because current agy versions may otherwise start in broad auto mode when a "
                "terminal sandbox is available, session settings explicitly pin default agentMode "
                "and request-review. Deny rules still take precedence and the exact artifact allow "
                "keeps the result channel usable in headless mode.",
                "Official scheduling documentation scopes schedules to an open chat and headless "
                "documentation says agy -p runs once and exits, so a scheduled wake cannot outlive "
                "the sandboxed one-shot worker.",
                "A live review on 2026-12-20 verified exact stream-json model/cwd evidence; its "
                "command(*) deny blocked git status with a user-configured deny error, the explicit "
                "artifact allow remained writable, and the dispatch checkout fingerprint matched.",
                "A controlled default-mode write guard probe on 2026-12-20 showed write_file to "
                "the checkout denied by the user-configured recursive write_file rule while the "
                "exact result artifact remained writable and no probe file was created.",
                "A hidden-home evidence probe on 2026-12-20 showed explicit read_file allow rules "
                "are required for coordinator input references outside the checkout; with those "
                "rules the worker read the protected input and wrote only the result artifact.",
                "The boundary is practical checkout-write enforcement for agent tools and child "
                "processes, not a hardened adversarial confinement or network boundary.",
            ],
        },
    },
    # These subscriptions may remain visible to advisory single-route capacity,
    # but there is no verified subr launch integration for them. Execution
    # inventory excludes them; if no supported substitute exists the phase
    # blocks instead of launching.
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
    if agent in ("antigravity", "devin") and mode == ENFORCED and not write_sandbox_available():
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
    if agent in ("antigravity", "devin") and ro.get("mode") == ENFORCED and mode != ENFORCED:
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
