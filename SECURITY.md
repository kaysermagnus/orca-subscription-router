# Security Policy

## Reporting a vulnerability

This is a personal project in active development. If you find a security
issue — especially in the hook scripts (`scripts/`), the execution state
machine (`subr/execute.py`), or credential handling — please report it
privately by opening a GitHub issue marked clearly as security-sensitive
with minimal detail, and the maintainer will establish a private channel,
or contact the maintainer through the GitHub profile associated with this
repository.

Do not include exploit details, real credentials, or third-party data in
public issues.

## Scope notes

- This tool intentionally never uses paid API keys; any code path that
  introduces metered API fallback is a bug and should be reported.
- The pre-commit secret scanner (`scripts/check_secrets.py`) is defense
  in depth, not a guarantee — treat any committed credential as compromised
  and rotate first, investigate second.
- Hooks enforce locally; they are not server-side controls. GitHub
  server-side features (branch protection, secret scanning) require a paid
  tier for private repositories and are documented as absent in AGENTS.md.
- `.state/` is machine-local and must never be committed; it may contain
  review artifacts and task evidence with sensitive project context.

## Supported versions

Only the latest commit on `main` is supported.
