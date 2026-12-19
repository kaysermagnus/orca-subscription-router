"""Real agent launching through Orca. Only installed, launchable agents are
supported; anything else raises so the coordinator can block the phase."""

import shlex
import subprocess

from . import providers

LAUNCHABLE = {"devin", "antigravity"}


def orca_launcher(agent, model, prompt, checkout):
    """Launch a worker. Returns a receipt string. Raises on unsupported agents."""
    if agent == "devin":
        if any(ord(c) < 32 and c != "\n" for c in prompt):
            raise ValueError("unsafe control characters in prompt")
        start = shlex.join(["devin", "--model", model, "--", prompt])
        cmd = [providers.orca(), "terminal", "create", "--command", start]
    elif agent == "antigravity":
        cmd = [providers.orca(), "agent", "launch", "--agent", "antigravity",
               "--model", model, "--prompt", prompt]
    else:
        raise ValueError(f"agent '{agent}' is not launchable through Orca on this machine")
    out = subprocess.run(cmd, capture_output=True, timeout=60, cwd=checkout)
    if out.returncode != 0:
        raise RuntimeError(f"orca launch failed: {out.stderr.decode()[:200]}")
    return (out.stdout.decode() or "launched").strip()[:500]
