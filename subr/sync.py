"""Import real token usage from local agent session logs (Claude Code, Codex).

Read-only outside the ledger. Scans:
- Claude Code: ~/.claude/projects/**/*.jsonl (CLAUDE_HOME override)
  assistant lines carry message.usage {input, output, cache_creation, cache_read}
  and message.id, which is the dedupe key (messages are immutable).
- Codex CLI: ~/.codex/sessions/**/rollout-*.jsonl (CODEX_HOME override)
  token_count events are CUMULATIVE per session, so the last one is the session
  total; re-syncs import only the delta since the last import.

Every imported burn gets a "key"; a key already in the ledger is never counted
twice, so `subr sync` is safe to run after every session. Models that do not
map to a configured subscription are skipped and reported.
"""

import glob
import json
import os
import time
from datetime import datetime

from . import store


def _parse_ts(text):
    """ISO-8601 string -> epoch float, or None."""
    if not text:
        return None
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return None


def sub_for_model(model):
    """Map a session-log model id to a ledger subscription name, or None."""
    m = (model or "").lower()
    if m.startswith("claude"):
        return "claude"
    if m.startswith(("gpt", "o1", "o3", "o4", "codex")):
        return "codex"
    return None


def scan_claude(home=None):
    """Yield candidate burns from Claude Code session logs."""
    root = home or os.environ.get("CLAUDE_HOME") or os.path.expanduser("~/.claude")
    pattern = os.path.join(root, "projects", "**", "*.jsonl")
    out = []
    for path in glob.glob(pattern, recursive=True):
        session = os.path.splitext(os.path.basename(path))[0]
        try:
            with open(path) as f:
                lines = f.readlines()
        except OSError:
            continue
        for line in lines:
            line = line.strip()
            if not line or '"assistant"' not in line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("type") != "assistant":
                continue
            msg = rec.get("message") or {}
            usage = msg.get("usage") or {}
            mid = msg.get("id")
            if not mid or not usage:
                continue
            tokens = (int(usage.get("input_tokens") or 0)
                      + int(usage.get("output_tokens") or 0)
                      + int(usage.get("cache_creation_input_tokens") or 0)
                      + int(usage.get("cache_read_input_tokens") or 0))
            if tokens <= 0:
                continue
            out.append({
                "key": "claude:" + mid,
                "ts": _parse_ts(rec.get("timestamp")),
                "model": msg.get("model") or "unknown",
                "tokens": tokens,
                "session": session,
            })
    return out


def scan_codex(home=None):
    """Yield candidate burns from Codex rollout logs (one per session)."""
    root = home or os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")
    pattern = os.path.join(root, "sessions", "**", "rollout-*.jsonl")
    out = []
    for path in glob.glob(pattern, recursive=True):
        try:
            with open(path) as f:
                lines = f.readlines()
        except OSError:
            continue
        if not lines:
            continue
        try:
            head = json.loads(lines[0])
        except json.JSONDecodeError:
            continue
        meta = head.get("payload") or {}
        if head.get("type") != "session_meta" or "codex" not in str(meta.get("originator", "codex")).lower():
            continue
        session_id = meta.get("id") or os.path.splitext(os.path.basename(path))[0]
        total = None
        ts = None
        model = None
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            payload = rec.get("payload") or {}
            if rec.get("type") == "turn_context" and payload.get("model"):
                model = payload["model"]
            if rec.get("type") == "event_msg" and payload.get("type") == "token_count":
                usage = ((payload.get("info") or {}).get("total_token_usage")) or {}
                t = usage.get("total_tokens")
                if t is None:
                    t = int(usage.get("input_tokens") or 0) + int(usage.get("output_tokens") or 0)
                if t:
                    total = int(t)
                    ts = _parse_ts(rec.get("timestamp"))
        if total:
            out.append({
                "key": "codex:" + str(session_id),
                "ts": ts,
                "model": model or "unknown",
                "tokens": total,
                "session": str(session_id),
            })
    return out


def sync(cfg, claude_home=None, codex_home=None, now=None):
    """Import new usage into the ledger. Returns a report dict. Never spends."""
    known = cfg.get("subscriptions", {})
    existing = {}
    for b in store.load_burns():
        key = b.get("key")
        if key:
            existing[key] = existing.get(key, 0) + int(b.get("tokens", 0))

    report = {"imported": 0, "tokens": 0, "skipped_unknown_model": 0,
              "already_counted": 0, "sources": {}}

    for source, candidates in (("claude", scan_claude(claude_home)),
                               ("codex", scan_codex(codex_home))):
        seen_files = len(candidates)
        report["sources"][source] = {"candidate_entries": seen_files}
        for c in candidates:
            sub = sub_for_model(c["model"])
            if sub is None or sub not in known:
                report["skipped_unknown_model"] += 1
                continue
            already = existing.get(c["key"], 0)
            if c["key"] in existing and source == "claude":
                # claude messages are immutable: presence means fully counted
                report["already_counted"] += 1
                continue
            delta = c["tokens"] - already
            if delta <= 0:
                report["already_counted"] += 1
                continue
            rec = {
                "ts": c["ts"] or (now if now is not None else time.time()),
                "sub": sub,
                "model": c["model"],
                "tokens": int(delta),
                "key": c["key"],
                "session": c.get("session"),
                "note": "imported by subr sync",
            }
            store.append_burn(rec)
            existing[c["key"]] = already + int(delta)
            report["imported"] += 1
            report["tokens"] += int(delta)
    return report
