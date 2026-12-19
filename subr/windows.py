"""Token-window math: rolling (5h / weekly) and calendar-monthly windows.

A "window" consumes burns whose timestamps fall inside it:
- rolling: burns in the last `seconds` (5h block, 7d week). Expiry of the
  window = the moment the OLDEST burn inside it ages out (ts + seconds).
  With no burns the window is fully available.
- monthly: burns in the current calendar month. Reset = first of next month.

All limits/tokens are plain integers; nothing here touches the network.
"""

import time
from datetime import datetime, timedelta, timezone


def now_ts():
    return time.time()


def window_state(burns, spec, now=None):
    """burns: list of dicts with 'ts' (float) and 'tokens' (int).
    spec: {"type": "rolling"|"monthly", "seconds": int (rolling), "limit": int}
    Returns dict: used, limit, remaining, exhausted, reset_ts (None if open-ended),
    reset_in_s, pct."""
    now = now_ts() if now is None else now
    limit = int(spec.get("limit", 0))
    wtype = spec.get("type", "rolling")

    if wtype == "monthly":
        dt = datetime.fromtimestamp(now, tz=timezone.utc)
        start = dt.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()
        nxt = (dt.replace(day=28) + timedelta(days=4)).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        reset_ts = nxt.timestamp()
        window = [b for b in burns if start <= b["ts"] < reset_ts]
    else:
        seconds = float(spec.get("seconds", 18000))  # default 5h
        start = now - seconds
        window = [b for b in burns if start <= b["ts"] <= now]
        reset_ts = None
        if window:
            oldest = min(window, key=lambda b: b["ts"])
            reset_ts = oldest["ts"] + seconds  # when the oldest burn ages out
            # window fully frees when ALL burns age out; that is the newest one
            newest = max(window, key=lambda b: b["ts"])
            reset_ts_full = newest["ts"] + seconds
        else:
            reset_ts_full = None

    # Older Devin entries stored integer ACUs in the tokens field.
    used = round(sum(b.get("acus", b.get("tokens", 0)) for b in window), 12)
    remaining = max(0, limit - used)
    pct = (used / limit * 100.0) if limit else 0.0

    if wtype == "monthly":
        frees_ts = reset_ts  # month boundary frees everything at once
    else:
        frees_ts = reset_ts_full

    return {
        "type": wtype,
        "used": used,
        "limit": limit,
        "remaining": remaining,
        "exhausted": bool(limit) and used >= limit,
        "pct": round(pct, 1),
        "count": len(window),
        "reset_ts": reset_ts,          # when oldest burn ages out (rolling) / month end
        "frees_ts": frees_ts,          # when the window is fully free again
        # "usable again" = the moment the OLDEST burn ages out and headroom reappears
        "reset_in_s": (None if reset_ts is None else max(0, int(reset_ts - now))),
    }


def fmt_duration(secs):
    if secs is None:
        return "—"
    secs = int(secs)
    d, rem = divmod(secs, 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    parts = []
    if d:
        parts.append(f"{d}d")
    if h:
        parts.append(f"{h}h")
    if m and not d:
        parts.append(f"{m}m")
    if not parts:
        parts.append(f"{s}s")
    return " ".join(parts)


def fmt_reset_ts(ts):
    if ts is None:
        return "—"
    return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone().strftime("%a %H:%M")