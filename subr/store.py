"""State: burn log (JSONL) + limit overrides + config loading.

Default state dir is <repo>/.state (inside projects/personal). Override with
SUBR_HOME. Never deletes anything outside its own state dir.
"""

import json
import os

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def state_dir():
    d = os.environ.get("SUBR_HOME") or os.path.join(REPO_ROOT, ".state")
    os.makedirs(d, exist_ok=True)
    return d


def burns_path():
    return os.path.join(state_dir(), "burns.jsonl")


def limits_path():
    return os.path.join(state_dir(), "limits.json")


def load_config():
    """Config = repo config/subscriptions.json overlaid by .state/limits.json.

    SUBR_CONFIG_PATH replaces the base config path entirely when set — the
    machine-local answer for operator state that must never be committed, and
    the test suite's hermeticity boundary: tests point it at a fixture so no
    test ever consults the operator's real enablement state. The limits
    overlay applies uniformly either way, since it is machine state too."""
    cfg_path = (os.environ.get("SUBR_CONFIG_PATH")
                or os.path.join(REPO_ROOT, "config", "subscriptions.json"))
    with open(cfg_path) as f:
        cfg = json.load(f)
    overrides = {}
    if os.path.exists(limits_path()):
        with open(limits_path()) as f:
            overrides = json.load(f)
    # overrides: {"claude.h5": 44000, ...}
    for key, val in overrides.items():
        if key == "config_overlay":
            continue
        sub, _, win = key.partition(".")
        if sub in cfg["subscriptions"] and win in cfg["subscriptions"][sub].get("windows", {}):
            cfg["subscriptions"][sub]["windows"][win]["limit"] = int(val)
    overlay = overrides.get("config_overlay")
    if isinstance(overlay, dict):
        _deep_merge(cfg, overlay)
    return cfg


def _deep_merge(base, overlay):
    """Machine-local config overlay: objects merge recursively, leaves replace.

    Lists replace rather than merge — an operator enablement must never
    silently union with committed template entries. Only existing config
    shapes gain values; the overlay cannot invent top-level sections.
    """
    for key, value in overlay.items():
        if key not in base:
            continue
        if isinstance(base[key], dict) and isinstance(value, dict):
            _deep_merge(base[key], value)
        else:
            base[key] = value


def save_limit_override(key, tokens):
    overrides = {}
    if os.path.exists(limits_path()):
        with open(limits_path()) as f:
            overrides = json.load(f)
    overrides[key] = int(tokens)
    tmp = limits_path() + ".tmp"
    with open(tmp, "w") as f:
        json.dump(overrides, f, indent=1)
    os.replace(tmp, limits_path())


def append_burn(record):
    """Append one burn atomically. record must have ts, sub, model, tokens."""
    path = burns_path()
    with open(path, "a") as f:
        f.write(json.dumps(record, sort_keys=True) + "\n")


def load_burns(sub=None):
    path = burns_path()
    burns = []
    if not os.path.exists(path):
        return burns
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                b = json.loads(line)
            except json.JSONDecodeError:
                continue
            if sub is None or b.get("sub") == sub:
                burns.append(b)
    return burns