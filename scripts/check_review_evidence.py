#!/usr/bin/env python3
"""Pre-push evidence gate: an independent review artifact must cover HEAD.

The review itself is agent work (ocr delegate workflow, see AGENTS.md) and
cannot run inside a hook. This gate enforces the process deterministically:
no artifact, no push. Escape hatch: git push --no-verify.

pre-commit does not forward the stdin ref lines to hooks, so this checks
HEAD rather than the pushed ref. Pushing a non-HEAD ref is rare in the
solo workflow; use --no-verify for that case.
"""
import os
import subprocess
import sys

MIN_ARTIFACT_BYTES = 200


def main():
    root = subprocess.run(["git", "rev-parse", "--show-toplevel"],
                          capture_output=True, text=True).stdout.strip()
    head = subprocess.run(["git", "rev-parse", "HEAD"],
                          capture_output=True, text=True).stdout.strip()
    if not head:
        print("cannot resolve HEAD; refusing to assume review coverage")
        return 1
    artifact = os.path.join(root, ".state", "review", f"{head}.md")
    if not os.path.isfile(artifact):
        print(f"No review artifact for HEAD ({head[:10]}).")
        print()
        print("Run the delegate review first (see AGENTS.md):")
        print("  ocr delegate preview --format json --from origin/main")
        print("  # review the diffs, then write findings to:")
        print(f"  .state/review/{head}.md")
        print()
        print("Emergency escape: git push --no-verify")
        return 1
    size = os.path.getsize(artifact)
    if size < MIN_ARTIFACT_BYTES:
        print(f"Review artifact {artifact} is only {size} bytes —")
        print("a stub does not count as a review. Write real findings.")
        return 1
    verdict = parse_verdict(artifact)
    if verdict is None:
        print(f"Review artifact {artifact} has no '## Verdict' section —")
        print("the documented format (see AGENTS.md) requires one.")
        return 1
    if verdict == "unrecognized":
        print(f"Review artifact {artifact} has a '## Verdict' section, but")
        print("its first line is not one of: approve, approve-with-findings, block")
        print("(plain keyword first, no markdown decoration — see AGENTS.md).")
        return 1
    if verdict == "block":
        print(f"Review artifact {artifact} verdict is BLOCK.")
        print("Resolve the blocking findings or consciously use --no-verify.")
        return 1
    print(f"review evidence present: .state/review/{head[:10]}.md "
          f"({size} bytes, verdict: {verdict})")
    return 0


def parse_verdict(path):
    """Extract the first verdict keyword from the artifact's Verdict section.
    Returns 'approve', 'approve-with-findings', 'block', or None."""
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read().lower()
    except OSError:
        return None
    marker = "## verdict"
    if marker not in text:
        return None
    section = text.split(marker, 1)[1][:500]
    lines = [ln.strip() for ln in section.splitlines() if ln.strip()]
    if not lines:
        return None
    verdict_line = lines[0]
    # anchored to the verdict line: prose in the reasons cannot override it.
    # order matters: check the compound verdict before its prefix
    for keyword in ("approve-with-findings", "approve", "block"):
        if verdict_line.startswith(keyword):
            return keyword
    return "unrecognized"


if __name__ == "__main__":
    sys.exit(main())
