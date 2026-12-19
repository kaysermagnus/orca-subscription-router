"""subr CLI: status / burn / sync / route / limit / models / doctor.

Examples:
  subr status
  subr burn claude --model claude-opus-4-5 --input 12000 --output 3000
  subr sync
  subr route --task "review this PR for bugs" --json
  subr limit set claude.h5 44000
"""

import argparse
import json
import os
import sys
import time

from . import router, store, sync as syncmod, windows as W


def _fmt_window_line(name, st):
    reset = W.fmt_reset_ts(st["frees_ts"])
    eta = W.fmt_duration(st["reset_in_s"])
    flag = "EXHAUSTED" if st["exhausted"] else ("near" if st["pct"] >= 80 else "ok")
    return (f"    {name:<8} {st['used']:>9,}/{st['limit']:,} ({st['pct']:>5.1f}%)  "
            f"free-in: {eta:<10} reset: {reset}  [{flag}]")


def cmd_status(args):
    cfg = store.load_config()
    now = W.now_ts()
    out = {"now": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "subscriptions": {}, "local": None}

    if not args.json:
        print(f"orca-subscription-router — {time.strftime('%Y-%m-%d %H:%M %Z')}")
        print("windows: h5=rolling 5h, weekly=rolling 7d, monthly=calendar month\n")

    for sub, sub_cfg in cfg.get("subscriptions", {}).items():
        burns = store.load_burns(sub=sub)
        enabled = sub_cfg.get("enabled", True)
        if not args.json:
            print(f"  {sub}{' (disabled)' if not enabled else ''}")
        states = {}
        for wname, wspec in sub_cfg.get("windows", {}).items():
            st = W.window_state(burns, wspec, now=now)
            states[wname] = st
            if not args.json:
                print(_fmt_window_line(wname, st))
        out["subscriptions"][sub] = {
            "enabled": enabled,
            "windows": {k: {kk: vv for kk, vv in v.items() if kk != "count"} for k, v in states.items()},
        }

    local_cfg = cfg.get("local", {})
    local_models = router.list_local_models(local_cfg) if local_cfg.get("enabled") else []
    out["local"] = {"enabled": local_cfg.get("enabled", True),
                    "base_url": local_cfg.get("base_url"),
                    "models_online": local_models}
    if not args.json:
        status = f"online: {len(local_models)} model(s)" if local_models else "OFFLINE/unreachable"
        print(f"\n  local   {local_cfg.get('base_url', '?')}  [{status}]")
        for m in local_models[:5]:
            print(f"    - {m}")
        if not store.load_burns():
            print("\n  note: ledger is empty — usage is self-reported. Run `subr sync` to import"
                  " real usage from Claude/Codex session logs, or `subr burn` after each session.")

    if args.json:
        print(json.dumps(out, indent=1))
    return 0


def cmd_burn(args):
    cfg = store.load_config()
    subs = cfg.get("subscriptions", {})
    if args.sub not in subs:
        print(f"error: unknown subscription '{args.sub}'. Known: {', '.join(sorted(subs))}", file=sys.stderr)
        return 2
    tokens = args.tokens if args.tokens is not None else (args.input or 0) + (args.output or 0)
    if tokens <= 0:
        print("error: provide --tokens or --input/--output", file=sys.stderr)
        return 2
    rec = {
        "ts": W.now_ts(),
        "sub": args.sub,
        "model": args.model or "unknown",
        "tokens": int(tokens),
        "input": int(args.input or 0),
        "output": int(args.output or 0),
        "session": args.session,
        "note": args.note,
    }
    store.append_burn(rec)

    # Requirement: check the 5h spend window when tokens are burnt.
    sub_cfg = subs[args.sub]
    burns = store.load_burns(sub=args.sub)
    now = rec["ts"]
    warnings = []
    states = {}
    for wname, wspec in sub_cfg.get("windows", {}).items():
        st = W.window_state(burns, wspec, now=now)
        states[wname] = st
        if st["exhausted"]:
            warnings.append(f"{wname} window EXHAUSTED — router will skip {args.sub} "
                            f"until it frees (~{W.fmt_duration(st['reset_in_s'])}). No new tokens will be bought.")
        elif st["pct"] >= 80:
            warnings.append(f"{wname} window at {st['pct']}% — consider lighter models or local fallback.")
    if args.json:
        print(json.dumps({"burn": rec, "windows": states, "warnings": warnings}, indent=1))
    else:
        print(f"burnt {tokens:,} tokens on {args.sub}/{rec['model']} (session={args.session or '-'})")
        for wname, st in states.items():
            print(_fmt_window_line(wname, st))
        for w in warnings:
            print(f"    !! {w}")
    return 0


def cmd_route(args):
    cfg = store.load_config()
    result = router.route(cfg, task=args.task, capability=args.capability, smart=args.smart)
    if args.json:
        print(json.dumps(result, indent=1))
        return 0 if result.get("sub") else 2
    if not result.get("sub"):
        print(f"NO BACKEND: {result['reason']}")
        return 2
    print(f"route -> {result['sub']}/{result['model']}  (source={result['source']})")
    print(f"  task caps requested: {', '.join(result['capabilities_requested'])} [{result['classifier']}]")
    print(f"  model caps:          {', '.join(result['capabilities'])}")
    print(f"  reason: {result['reason']}")
    for alt in result.get("alternatives", []):
        print(f"  alt: {alt['sub']}/{alt['model']} (matches={alt['matches']}, headroom={alt['headroom']})")
    return 0


def cmd_limit(args):
    if args.action == "show":
        path = store.limits_path()
        if os.path.exists(path):
            with open(path) as f:
                print(f.read())
        else:
            print("no overrides; using config/subscriptions.json defaults")
        return 0
    if args.action == "set":
        if not args.key or args.tokens is None:
            print("usage: subr limit set <sub>.<window> <tokens>", file=sys.stderr)
            return 2
        if args.tokens < 1:
            print("error: limit must be at least 1 (a limit of 0 would silently disable the window check)",
                  file=sys.stderr)
            return 2
        cfg = store.load_config()
        sub, _, win = args.key.partition(".")
        if sub not in cfg["subscriptions"] or win not in cfg["subscriptions"][sub].get("windows", {}):
            print(f"error: unknown window '{args.key}'", file=sys.stderr)
            return 2
        store.save_limit_override(args.key, args.tokens)
        print(f"ok: {args.key} limit set to {args.tokens:,} tokens")
        return 0
    print("usage: subr limit {show|set <sub>.<window> <tokens>}", file=sys.stderr)
    return 2


def cmd_models(args):
    cfg = store.load_config()
    for sub, sub_cfg in sorted(cfg.get("subscriptions", {}).items()):
        print(f"{sub}:")
        for model, mcfg in sub_cfg.get("models", {}).items():
            print(f"  {model:<28} {', '.join(mcfg.get('capabilities', []))}")
    local_cfg = cfg.get("local", {})
    models = router.list_local_models(local_cfg)
    print(f"local ({local_cfg.get('base_url')}): {', '.join(models) if models else 'OFFLINE'}")
    return 0


def cmd_sync(args):
    """Import real usage from Claude Code / Codex session logs into the ledger."""
    cfg = store.load_config()
    report = syncmod.sync(cfg)
    if args.json:
        print(json.dumps(report, indent=1))
    else:
        if report["imported"]:
            print(f"imported {report['imported']} burn(s), {report['tokens']:,} tokens")
        else:
            print("nothing new to import")
        for source, info in report["sources"].items():
            print(f"  {source}: {info['candidate_entries']} usage entr(ies) found in session logs")
        if report["skipped_unknown_model"]:
            print(f"  skipped {report['skipped_unknown_model']} entr(ies): model maps to no configured subscription")
        if report["already_counted"]:
            print(f"  {report['already_counted']} entr(ies) already in the ledger (not double-counted)")
        if not any(i["candidate_entries"] for i in report["sources"].values()):
            print("  no Claude/Codex session logs found on this machine — keep logging with `subr burn`")
    return 0


def cmd_doctor(args):
    """Read-only environment check. Never spends anything."""
    cfg = store.load_config()
    ok = True
    print("checks:")
    local_models = router.list_local_models(cfg.get("local", {}))
    print(f"  local endpoint {cfg['local'].get('base_url')}: "
          f"{'OK (' + str(len(local_models)) + ' models)' if local_models else 'UNREACHABLE'}")
    if not local_models:
        ok = False
    print(f"  state dir: {store.state_dir()}")
    print(f"  burns logged: {len(store.load_burns())}")
    import shutil
    print("  orca CLI: " + ("present" if shutil.which("orca") else "missing"))
    print("\nno tokens were spent by this check.")
    return 0 if ok else 1


def main(argv=None):
    p = argparse.ArgumentParser(prog="subr", description="Subscription token-window router for Orca")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("status", help="show all subscription windows")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_status)

    sp = sub.add_parser("burn", help="log tokens burnt and re-check windows (5h checked immediately)")
    sp.add_argument("sub")
    sp.add_argument("--model")
    sp.add_argument("--input", type=int)
    sp.add_argument("--output", type=int)
    sp.add_argument("--tokens", type=int)
    sp.add_argument("--session")
    sp.add_argument("--note")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_burn)

    sp = sub.add_parser("sync", help="import real usage from Claude/Codex session logs (deduped)")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_sync)

    sp = sub.add_parser("route", help="pick best available model; local fallback, never paid APIs")
    sp.add_argument("--task")
    sp.add_argument("--capability")
    sp.add_argument("--smart", action="store_true", help="classify task with the local small model")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_route)

    sp = sub.add_parser("limit", help="show/set window limit overrides")
    sp.add_argument("action", nargs="?", default="show")
    sp.add_argument("key", nargs="?")
    sp.add_argument("tokens", nargs="?", type=int)
    sp.set_defaults(fn=cmd_limit)

    sp = sub.add_parser("models", help="list configured subscriptions/models/capabilities")
    sp.set_defaults(fn=cmd_models)

    sp = sub.add_parser("doctor", help="read-only environment check")
    sp.set_defaults(fn=cmd_doctor)

    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())