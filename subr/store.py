"""State: burn log (JSONL) + limit overrides + config loading.

Default state dir is <repo>/.state (inside projects/personal). Override with
SUBR_HOME. Never deletes anything outside its own state dir.
"""

import json
import os
import sys
import tempfile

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
    """Config = repo config/subscriptions.json overlaid by .state/limits.json."""
    cfg_path = os.path.join(REPO_ROOT, "config", "subscriptions.json")
    with open(cfg_path) as f:
        cfg = json.load(f)
    overrides = {}
    if os.path.exists(limits_path()):
        with open(limits_path()) as f:
            overrides = json.load(f)
    # overrides: {"claude.h5": 44000, ...}
    for key, val in overrides.items():
        sub, _, win = key.partition(".")
        if sub in cfg["subscriptions"] and win in cfg["subscriptions"][sub].get("windows", {}):
            cfg["subscriptions"][sub]["windows"][win]["limit"] = int(val)
    return cfg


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


def burns_for(sub):
    return load_burns(sub=sub)