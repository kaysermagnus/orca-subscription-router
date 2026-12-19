#!/usr/bin/env python3
"""Secret scanner for staged files. Stdlib-only, no network.

Exits 1 if any file contains a high-confidence credential pattern.
Low-confidence matches (generic 'token'/'key' variable names) are ignored:
this repo legitimately discusses tokens in the quota-tracking sense.
"""
import re
import sys

PATTERNS = [
    (re.compile(r"ghp_[A-Za-z0-9]{20,}"), "GitHub personal access token"),
    (re.compile(r"gho_[A-Za-z0-9]{20,}"), "GitHub OAuth token"),
    (re.compile(r"github_pat_[A-Za-z0-9_]{20,}"), "GitHub fine-grained token"),
    (re.compile(r"sk-[A-Za-z0-9]{20,}"), "OpenAI-style API key"),
    (re.compile(r"sk-ant-[A-Za-z0-9-]{20,}"), "Anthropic API key"),
    (re.compile(r"AIza[0-9A-Za-z_-]{20,}"), "Google API key"),
    (re.compile(r"AKIA[0-9A-Z]{16}"), "AWS access key ID"),
    (re.compile(r"xox[baprs]-[0-9A-Za-z-]{10,}"), "Slack token"),
    (re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----"), "private key block"),
    (re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"), "JWT"),
]

# assignment-shaped secrets: password/secret/token = "value" with a long literal
ASSIGNMENT = re.compile(
    r"""(?:password|passwd|secret|api[_-]?key|access[_-]?token|auth[_-]?token)"""
    r"""\s*[:=]\s*["']([A-Za-z0-9/+_=-]{16,})["']""",
    re.IGNORECASE,
)
# placeholders that are fine in config/docs
ALLOWLIST = re.compile(
    r"^(?:your|example|placeholder|xxx|<|\$\{|chage|change|dummy|test|fake|redacted)",
    re.IGNORECASE,
)


def scan_file(path):
    try:
        with open(path, encoding="utf-8", errors="strict") as f:
            text = f.read()
    except (OSError, UnicodeDecodeError):
        return []  # binary or unreadable: not a source-of-truth secret leak
    hits = []
    for pat, label in PATTERNS:
        for m in pat.finditer(text):
            hits.append((label, m.group(0)[:12] + "..."))
    for m in ASSIGNMENT.finditer(text):
        if not ALLOWLIST.match(m.group(1)):
            hits.append(("hardcoded credential assignment", m.group(1)[:8] + "..."))
    return hits


def main(argv):
    # scanning zero files is a false pass: fail loudly instead
    if len(argv) < 2:
        print('no files to scan — refusing to report a false pass')
        return 1
    bad = False
    for path in argv[1:]:
        for label, snippet in scan_file(path):
            print(f"{path}: {label} found ({snippet})")
            bad = True
    if bad:
        print("\nRefusing: possible credentials in commit. If a false positive,")
        print("reword the value or extend the allowlist in scripts/check_secrets.py.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
