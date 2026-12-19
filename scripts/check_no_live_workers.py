#!/usr/bin/env python3
"""Verify automated tests can never launch live agent workers.

The spec requires tests use fake launchers. This scans tests/ for direct
invocations of agent CLIs or the real orca launcher import. Git subprocess
for fixtures is allowed and expected.
"""
import re
import sys

AGENT_CLI = re.compile(r"subprocess\.[\w]+\(\s*[\[(]?[\"'](?:orca|codex|claude|antigravity)")
REAL_LAUNCHER = re.compile(r"from\s+subr\.launch\s+import\s+orca_launcher|launch\.orca_launcher")


def main(argv):
    # scanning zero files is a false pass: fail loudly instead
    if len(argv) < 2:
        print('no files to scan — refusing to report a false pass')
        return 1
    bad = False
    for path in argv[1:]:
        if not path.startswith("tests/"):
            continue
        try:
            with open(path, encoding="utf-8") as f:
                text = f.read()
        except OSError:
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            if AGENT_CLI.search(line) or REAL_LAUNCHER.search(line):
                print(f"{path}:{lineno}: test may launch a live worker: {line.strip()}")
                bad = True
    if bad:
        print("\nTests must use fake launchers (spec: task-continuity). Fix or justify.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
