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
import math
import os
import shlex
import subprocess
import sys
import time

from . import capacity as capmod
from . import hindsight as hsmod
from . import memory as memmod
from . import execute as execmod
from . import integrations
from . import inventory as invmod
from . import launch as launchmod
from . import taskstore
from . import plan as planmod
from . import providers, router, store, sync as syncmod, windows as W


def _fmt_window_line(name, st):
    reset = W.fmt_reset_ts(st["frees_ts"])
    eta = W.fmt_duration(st["reset_in_s"])
    flag = "EXHAUSTED" if st["exhausted"] else ("near" if st["pct"] >= 80 else "ok")
    return (f"    {name:<8} {st['used']:>9,}/{st['limit']:,} ({st['pct']:>5.1f}%)  "
            f"free-in: {eta:<10} reset: {reset}  [{flag}]")


def cmd_status(args):
    cfg = store.load_config()
    live = providers.refresh(cfg)
    providers.preview_devin(cfg)
    providers.discover_devin(cfg)
    now = W.now_ts()
    out = {"now": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "subscriptions": {}, "local": None}

    if not args.json:
        print(f"orca-subscription-router — {time.strftime('%Y-%m-%d %H:%M %Z')}")
        print("windows: h5=rolling 5h, weekly=rolling 7d, monthly=calendar month\n")

    for sub, sub_cfg in cfg.get("subscriptions", {}).items():
        burns = sub_cfg["snapshot"] if "snapshot" in sub_cfg else store.load_burns(sub=sub)
        enabled = sub_cfg.get("enabled", True)
        if not args.json:
            print(f"  {sub} ({sub_cfg.get('unit', 'tokens')}){' (disabled)' if not enabled else ''}")
            if "warning" in sub_cfg:
                print(f"    {sub_cfg['warning']}")
        states = {}
        for wname, wspec in sub_cfg.get("windows", {}).items():
            st = W.window_state(burns, wspec, now=now)
            states[wname] = st
            if not args.json:
                print(_fmt_window_line(wname, st))
        out["subscriptions"][sub] = {
            "enabled": enabled,
            "unit": sub_cfg.get("unit", "tokens"),
            "warning": sub_cfg.get("warning"),
            "windows": {k: {kk: vv for kk, vv in v.items() if kk != "count"} for k, v in states.items()},
        }
        if sub == "devin":
            out["subscriptions"][sub]["free_models"] = sub_cfg["models"]
            out["subscriptions"][sub]["catalog_error"] = sub_cfg.get("catalog_error")
            if not args.json:
                print(f"    {len(sub_cfg['models'])} free SWE variants outside the ACU budget")

    out["antigravity"] = live
    if not args.json:
        if "error" in live:
            print(live["error"])
        for group, buckets in live.get("groups", {}).items():
            for window, b in buckets.items():
                print(f"  {group} {window}: {b['remaining_fraction']:.1%} left, reset {b['reset_time'] or 'unknown'}")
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
    acu = subs[args.sub].get("unit") == "ACU"
    if acu and (args.acus is None or not math.isfinite(args.acus) or args.acus <= 0
                or any(x is not None for x in (args.tokens, args.input, args.output))):
        print("error: use --acus <positive amount> for Devin, not tokens", file=sys.stderr)
        return 2
    if not acu and (tokens <= 0 or args.acus is not None):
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
    if acu:
        rec = {k: v for k, v in rec.items() if k not in ("tokens", "input", "output")}
        rec.update(acus=args.acus, unit="ACU")
    store.append_burn(rec)

    # Requirement: check the 5h spend window when tokens are burnt.
    sub_cfg = subs[args.sub]
    if acu:
        providers.preview_devin(cfg)
    burns = sub_cfg["snapshot"] if "snapshot" in sub_cfg else store.load_burns(sub=args.sub)
    now = rec["ts"]
    warnings = [sub_cfg["warning"]] if "warning" in sub_cfg else []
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
        amount = f"{args.acus:,} ACU" if acu else f"{tokens:,} tokens"
        print(f"burnt {amount} on {args.sub}/{rec['model']} (session={args.session or '-'})")
        for wname, st in states.items():
            print(_fmt_window_line(wname, st))
        for w in warnings:
            print(f"    !! {w}")
    return 0


def cmd_route(args):
    cfg = store.load_config()
    if args.launch and (not args.task or not args.task.strip()):
        print("error: --launch requires --task", file=sys.stderr)
        return 2
    if args.agent:
        for name, sub in cfg["subscriptions"].items():
            if name != args.agent:
                sub["enabled"] = False
    try:
        live = providers.refresh(cfg, installed_only=args.orca or args.launch)
    except (OSError, subprocess.SubprocessError, KeyError, ValueError, TypeError) as exc:
        print(f"Orca discovery failed: {exc}", file=sys.stderr)
        return 2
    if "error" in live:
        print(live["error"], file=sys.stderr)
    providers.discover_devin(cfg)
    result = router.route(cfg, task=args.task, capability=args.capability, smart=args.smart)
    if "warning" in result:
        print(result["warning"], file=sys.stderr)
    if args.launch:
        if result["source"] != "subscription":
            print("No matching Orca agent; nothing launched.", file=sys.stderr)
            return 2
        command = [providers.orca(), "agent", "launch", "--agent", result["sub"]]
        if result["sub"] == "devin":
            # Orca's Devin agent launcher cannot pin a model. Use the CLI in a new tab.
            if result.get("cost_tier") != "Free" or any(ord(c) < 32 and c != "\n" for c in args.task):
                print("Cannot launch this Devin task safely.", file=sys.stderr)
                return 2
            start = shlex.join(["devin", "--model", result["model"], "--", args.task])
            command = [providers.orca(), "terminal", "create", "--command", start]
        else:
            command.extend(["--model", result["model"], "--prompt", args.task])
        if args.json:
            command.append("--json")
        try:
            return subprocess.run(command).returncode
        except OSError as exc:
            print(f"Orca launch failed: {exc}", file=sys.stderr)
            return 2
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


def cmd_plan(args):
    """Read-only phase preview. Never launches, mutates or registers anything."""
    if not args.task or not args.task.strip():
        print("error: --task is required", file=sys.stderr)
        return 2
    cfg = store.load_config()
    try:
        inventory, pol, problems, meta = invmod.assemble(cfg, installed_only=args.orca)
    except (OSError, subprocess.SubprocessError, KeyError, ValueError, TypeError) as exc:
        print(f"inventory assembly failed: {exc}", file=sys.stderr)
        return 1
    if problems:
        for prob in problems:
            print(f"policy error: {prob}", file=sys.stderr)
        return 2
    advice = None
    if args.smart:
        advice = router.local_level_advice(args.task, cfg.get("local", {}))
    try:
        preview = planmod.build_preview(args.task, integrations.execution_inventory(inventory), pol,
                                        local_advice=advice, opt_in=args.opt_in)
    except (KeyError, ValueError, TypeError) as exc:
        print(f"planning failed: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(preview, indent=1))
    else:
        print(f"plan: {preview['task'][:80]}")
        print(f"  complexity={preview['complexity']}  impact={preview['impact']}  level={preview['level']}")
        for r in preview["reasons"]:
            print(f"  assumption: {r}")
        print(f"  {'purpose':<15} {'role':<10} {'assignment':<38} notes")
        for ph in preview["phases"]:
            assign = (f"{ph['agent']}/{ph['model']}" if ph["model"] else "—")
            if ph["blocker"]:
                assign = f"BLOCKED: {ph['blocker'][:50]}"
            print(f"  {ph['purpose']:<15} {ph['role']:<10} {assign:<38} {'; '.join(ph['notes'])}")
        if preview["blocked"]:
            print("  status: BLOCKED — at least one required phase has no eligible worker")
        else:
            print("  status: assignable — nothing was launched or spent")
    return 2 if preview["blocked"] else 0


def _open_store():
    try:
        return taskstore.connect()
    except (taskstore.sqlite3.Error, RuntimeError) as exc:
        print(f"orchestrator state unavailable: {exc}", file=sys.stderr)
        return None


def cmd_tasks(args):
    db = _open_store()
    if db is None:
        return 1
    try:
        rows = taskstore.list_tasks(db, include_terminal=args.all)
        capacity_rows = {}
        for t in rows:
            evidence = execmod.capacity_deferral_evidence(db, t["id"])
            if evidence is not None:
                capacity_rows[t["id"]] = evidence
        summary = execmod.capacity_operator_summary(db)
        if args.json:
            for t in rows:
                if t["id"] in capacity_rows:
                    t["capacity"] = capacity_rows[t["id"]]
            out = {"tasks": rows}
            if summary["counted_reservations"] or summary["quarantined_groups"]:
                out["capacity"] = summary
            print(json.dumps(out, indent=1, default=str))
            return 0
        if rows:
            print(f"{'id':<14} {'state':<13} {'phase':<13} {'owner':<12} request")
        else:
            print("no active tasks")
        for t in rows:
            print(f"{t['id']:<14} {t['state']:<13} {(t['phase'] or '-'):<13} "
                  f"{(t['owner'] or '-'):<12} {t['request'][:60]}")
            cap = capacity_rows.get(t["id"])
            if cap is not None and t["state"] in ("deferred", "waiting_user", "blocked"):
                parts = []
                if cap.get("quota_group"):
                    parts.append(f"group={cap['quota_group']}")
                if cap.get("failover_closures_used") is not None:
                    if cap.get("failover_count_bound") is not None:
                        parts.append(f"failover-closures={cap['failover_closures_used']}"
                                     f"/{cap['failover_count_bound']}")
                    else:
                        parts.append(f"failover-closures={cap['failover_closures_used']}")
                if cap.get("reset_evidence"):
                    parts.append(f"reset={cap['reset_evidence'][:60]}")
                elif cap.get("exhaustion_observations"):
                    resets = [o.get("reset_ts") for o in cap["exhaustion_observations"]]
                    if any(r for r in resets):
                        parts.append("reset-ts-recorded")
                    else:
                        parts.append("no reset evidence (recovery transition or human resolution required)")
                if cap.get("human_resolutions"):
                    latest = cap["human_resolutions"][-1]
                    parts.append(f"human-resolution by {latest.get('actor')}")
                if parts:
                    print(f"{'':<14} └ capacity: {'; '.join(parts)}")
        if summary["quarantined_groups"]:
            print("\ncapacity quarantine:")
            for group, detail in sorted(summary["quarantined_groups"].items()):
                print(f"  {group}: {detail[:110]}")
        if summary["counted_reservations"]:
            print("\nactive/ambiguous shared-quota reservations blocking admission:")
            for r in summary["reservations"][:10]:
                print(f"  {r['id'][:20]:<21} attempt={r['attempt_id'][:20]:<21} "
                      f"{r['integration']}/{r['quota_group']} {r['window']} "
                      f"status={r['status']} age={int(r.get('age_seconds') or 0)}s")
            if len(summary["reservations"]) > 10:
                print(f"  ... and {len(summary['reservations']) - 10} more "
                      f"({len(summary['reservations'])} total blocking)")
            print("  resolution: time alone never frees these; use a recorded human resolution "
                  "(release-zero-usage / supersede-consumption / dismiss-inconsistent)")
        return 0
    finally:
        db.close()


def _task_action(args, verb):
    db = _open_store()
    if db is None:
        return 1
    try:
        if verb == "approve":
            task = taskstore.get_task(db, args.id)
            capacity = taskstore.capacity_approval_state(db, args.id)
            capacity_pending = (task is not None and task["state"] == "waiting_user"
                                and "capacity" in (task.get("next_action") or "")
                                and capacity is not None and capacity["approved"] is None)
            if capacity_pending:
                taskstore.approve_capacity(db, args.id)
                required = capacity["required"]["data"]
                print(f"{args.id}: exact capacity cost approved "
                      f"({required.get('role')}, {required.get('cost_class')}, "
                      f"{required.get('agent')}/{required.get('model')})")
            else:
                taskstore.approve_plan(db, args.id)
                print(f"{args.id}: plan revision approved")
        elif verb == "abandon":
            # failover chain links are ended inside taskstore.abandon itself;
            # abandonment never releases active or ambiguous reservations and
            # never refunds the bounded failover count
            taskstore.abandon(db, args.id, reason=args.reason)
            print(f"{args.id}: abandoned; ownership released")
            # abandoned tasks consolidate too — partial history is still
            # knowledge, and transient artifacts deserve expiry just the same
            cons = memmod.consolidate_best_effort(db, args.id, actor="coordinator")
            if cons.get("error"):
                print(f"memory consolidation: {cons['detail']}", file=sys.stderr)
            # consolidation can promote verified task lessons to repository
            # scope — the mirror follows the local commit here exactly as at
            # completion, best-effort and never blocking the abandon
            try:
                ab_cfg = store.load_config()
            except (OSError, ValueError, KeyError):
                ab_cfg = None
            if ab_cfg is not None:
                try:
                    ab_adapter = hsmod.HindsightAdapter.from_config(ab_cfg)
                except (OSError, ValueError, KeyError):
                    ab_adapter = None
                if ab_adapter is not None:
                    rep = hsmod.reconcile_best_effort(db, ab_adapter)
                    if rep.get("failed") or rep.get("skipped"):
                        detail = rep.get("detail") or (f"{len(rep['failed'])} publication(s) failed — "
                                                       "retry with 'subr memory hindsight publish'")
                        print(f"hindsight mirror: {detail}", file=sys.stderr)
        elif verb == "answer":
            taskstore.answer(db, args.id, args.text)
            print(f"{args.id}: answer recorded; resume to continue")
    except taskstore.TransitionError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    finally:
        db.close()
    return 0


def _execution_context(args):
    """Shared setup for execution commands. Returns (db, cfg, inventory, pol) or None."""
    db = _open_store()
    if db is None:
        return None
    cfg = store.load_config()
    try:
        inventory, pol, problems, meta = invmod.assemble(cfg, installed_only=True)
    except (OSError, subprocess.SubprocessError, KeyError, ValueError, TypeError) as exc:
        print(f"inventory assembly failed: {exc}", file=sys.stderr)
        db.close()
        return None
    if problems:
        for prob in problems:
            print(f"policy error: {prob}", file=sys.stderr)
        db.close()
        return None
    return db, cfg, inventory, pol


def cmd_run(args):
    """Opt-in supervised execution. Dispatches asynchronously and returns."""
    if not args.task or not args.task.strip():
        print("error: --task is required", file=sys.stderr)
        return 2
    ctx = _execution_context(args)
    if ctx is None:
        return 1
    db, cfg, inventory, pol = ctx
    try:
        checkout = os.getcwd()
        try:
            tid, action, detail = execmod.run_task(
                db, args.task, checkout, inventory, pol, launchmod.orca_launcher,
                allow_supervised_read_only=args.supervised_read_only)
        except RuntimeError as exc:
            print(f"cannot start: {exc}", file=sys.stderr)
            return 1
        if tid is None:
            print(f"not started: {detail}", file=sys.stderr)
            return 2
        print(f"{tid}: {action} — {detail}")
        print("track with `subr tasks status`; reconcile with `subr resume " + tid + "`")
        return 0 if action == "dispatched" else 2
    finally:
        db.close()


def cmd_resume(args):
    ctx = _execution_context(args)
    if ctx is None:
        return 1
    db, cfg, inventory, pol = ctx
    try:
        task = taskstore.get_task(db, args.id)
        if task is None:
            print(f"error: unknown task {args.id}", file=sys.stderr)
            return 2
        action, detail = execmod.resume(
            db, task, os.getcwd(), inventory, pol, launchmod.orca_launcher,
            allow_supervised_read_only=args.supervised_read_only,
            recovery_launcher=launchmod.orca_recovery,
            reconcile_only=args.reconcile_only)
        print(f"{args.id}: {action} — {detail}")
        return 0
    finally:
        db.close()


ACTIVE_DISPATCH_STATES = {
    "researching", "planning", "implementing", "validating", "reviewing",
    "correcting", "diagnosing",
}


def _dispatch_operator_recovery(args, task, db, inventory, pol):
    """Continue an operator-recovered active phase immediately when possible.

    Recovery reconciliation can re-enter pre-implementation research/planning as
    well as correction/diagnosis. Returning success without dispatching those
    active states would silently leave the task idle until the operator happened
    to run a separate resume.
    """
    if task["state"] not in ACTIVE_DISPATCH_STATES:
        return 0
    ok, ddetail = execmod.dispatch(
        db, task, os.getcwd(), inventory, pol, launchmod.orca_launcher,
        allow_supervised_read_only=args.supervised_read_only)
    print(f"{args.id}: {ddetail}")
    return 0 if ok else 2


def cmd_reactivate(args):
    ctx = _execution_context(args)
    if ctx is None:
        return 1
    db, cfg, inventory, pol = ctx
    try:
        task = taskstore.get_task(db, args.id)
        if task is None:
            print(f"error: unknown task {args.id}", file=sys.stderr)
            return 2
        try:
            task = execmod.reactivate_terminal_failure(
                db, task, os.getcwd(), attempt_id=args.attempt, note=args.note,
                confirm_zero_effect=args.confirm_zero_effect,
                actor=args.actor or "user")
        except (execmod.OperatorReactivationError, taskstore.TransitionError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        ok, detail = execmod.dispatch(
            db, task, os.getcwd(), inventory, pol, launchmod.orca_launcher,
            allow_supervised_read_only=args.supervised_read_only)
        print(f"{args.id}: operator-reactivation — {detail}")
        return 0 if ok else 2
    finally:
        db.close()


def cmd_accept_artifact(args):
    ctx = _execution_context(args)
    if ctx is None:
        return 1
    db, cfg, inventory, pol = ctx
    try:
        task = taskstore.get_task(db, args.id)
        if task is None:
            print(f"error: unknown task {args.id}", file=sys.stderr)
            return 2
        try:
            task, action, detail = execmod.accept_invalid_artifact(
                db, task, attempt_id=args.attempt, note=args.note,
                actor=args.actor or "user", pol=pol)
        except (execmod.OperatorAcceptanceError, taskstore.TransitionError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        print(f"{args.id}: operator-artifact-acceptance — {action}: {detail}")
        return _dispatch_operator_recovery(args, task, db, inventory, pol)
    finally:
        db.close()


def cmd_continue_correction(args):
    ctx = _execution_context(args)
    if ctx is None:
        return 1
    db, cfg, inventory, pol = ctx
    try:
        task = taskstore.get_task(db, args.id)
        if task is None:
            print(f"error: unknown task {args.id}", file=sys.stderr)
            return 2
        try:
            task, action, detail = execmod.continue_correction_cap(
                db, task, pol, note=args.note, actor=args.actor or "user")
        except (execmod.OperatorContinuationError, taskstore.TransitionError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        print(f"{args.id}: operator-correction-continuation — {action}: {detail}")
        return _dispatch_operator_recovery(args, task, db, inventory, pol)
    finally:
        db.close()


def cmd_review(args):
    ctx = _execution_context(args)
    if ctx is None:
        return 1
    db, cfg, inventory, pol = ctx
    try:
        task = taskstore.get_task(db, args.id)
        if task is None:
            print(f"error: unknown task {args.id}", file=sys.stderr)
            return 2
        if task["state"] in taskstore.TERMINAL_STATES:
            print(f"error: task already {task['state']}", file=sys.stderr)
            return 2
        pending = execmod.pending_attempt(db, args.id)
        if pending is not None:
            print(f"error: attempt {pending['id']} is still pending or launch-ambiguous; "
                  "reconcile it with `subr resume` before requesting another worker", file=sys.stderr)
            return 2
        taskstore.transition(db, args.id, task["version"], "user", "review-requested",
                             {"frontier": args.frontier}, state="reviewing", phase="review",
                             owner=None, next_action="dispatch review")
        task = taskstore.get_task(db, args.id)
        ok, detail = execmod.dispatch(
            db, task, os.getcwd(), inventory, pol, launchmod.orca_launcher,
            allow_supervised_read_only=args.supervised_read_only)
        print(f"{args.id}: {'dispatched' if ok else 'deferred'} — {detail}")
        return 0 if ok else 2
    finally:
        db.close()


def cmd_escalate(args):
    ctx = _execution_context(args)
    if ctx is None:
        return 1
    db, cfg, inventory, pol = ctx
    try:
        task = taskstore.get_task(db, args.id)
        if task is None:
            print(f"error: unknown task {args.id}", file=sys.stderr)
            return 2
        if task["state"] in taskstore.TERMINAL_STATES:
            print(f"error: task already {task['state']}", file=sys.stderr)
            return 2
        pending = execmod.pending_attempt(db, args.id)
        if pending is not None:
            print(f"error: attempt {pending['id']} is still pending or launch-ambiguous; "
                  "reconcile it with `subr resume` before requesting another worker", file=sys.stderr)
            return 2
        taskstore.transition(db, args.id, task["version"], "user", "escalation-requested",
                             {}, state="diagnosing", phase="diagnose",
                             owner=None, next_action="dispatch diagnosis")
        task = taskstore.get_task(db, args.id)
        ok, detail = execmod.dispatch(db, task, os.getcwd(), inventory, pol,
                                      launchmod.orca_launcher)
        print(f"{args.id}: {'dispatched' if ok else 'deferred'} — {detail}")
        return 0 if ok else 2
    finally:
        db.close()


def cmd_approve(args):
    return _task_action(args, "approve")


def cmd_abandon(args):
    return _task_action(args, "abandon")


def cmd_answer(args):
    if not args.text or not args.text.strip():
        print("error: --text is required", file=sys.stderr)
        return 2
    return _task_action(args, "answer")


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
        unit = cfg["subscriptions"][sub].get("unit", "tokens")
        print(f"ok: {args.key} limit set to {args.tokens:,} {unit}")
        return 0
    print("usage: subr limit {show|set <sub>.<window> <tokens>}", file=sys.stderr)
    return 2


def _memory_reconcile_line(report):
    # one honest line about a reconciliation pass, or None when nothing
    # happened — publication is a mirror, so its outcomes are reported as
    # mirror outcomes, never dressed up as memory work
    if report is None:
        return None
    parts = []
    n_pub = len(report["published"]) + len(report["republished"])
    if n_pub:
        parts.append(f"{n_pub} lesson(s) mirrored")
    if report["cleaned"]:
        parts.append(f"{len(report['cleaned'])} withdrawn lesson(s) cleaned remotely")
    if report["failed"]:
        parts.append(f"{len(report['failed'])} publication(s) failed — retry with "
                     "'subr memory hindsight publish'")
    if report.get("skipped") and report.get("detail"):
        parts.append(report["detail"])
    return ("hindsight: " + "; ".join(parts)) if parts else None


def cmd_memory(args):
    db = _open_store()
    if db is None:
        return 1
    actor = getattr(args, "actor", None) or os.environ.get("USER") or "operator"
    rationale = getattr(args, "note", None)
    try:
        adapter = hsmod.HindsightAdapter.from_config(store.load_config())
    except (OSError, ValueError, KeyError):
        adapter = None  # unreadable config never blocks local memory work
    try:
        if args.memory_cmd == "identity":
            path = args.path or os.getcwd()
            report = memmod.identity_report(db, path)
            if args.json:
                print(json.dumps(report, indent=1, sort_keys=True))
            else:
                print(f"path: {report['path']}")
                print(f"git common dir: {report['common_dir']}")
                print(f"repository identity: {report['repo_id']} ({report['resolution']})")
                ws = report["workspace"]
                if ws:
                    print(f"workspace: {ws['name']} ({ws['member_count']} member(s))")
                else:
                    print("workspace: none — repository-scoped memory only")
                for key, count in sorted(report["lessons"].items()):
                    print(f"lessons {key}: {count}")
            return 0
        if args.memory_cmd == "associate-workspace":
            # one transaction: validation failure rolls the registration back
            # with it — a failed command leaves zero permanent trace
            with taskstore.write_transaction(db):
                repo_id = taskstore.resolve_repo(db, os.getcwd(), register=True)
                outcome = memmod.associate_workspace(
                    db, repo_id, args.name, actor=actor, rationale=rationale)
            print(outcome["detail"])
            return 0
        if args.memory_cmd == "associate-clone":
            if not taskstore.git_common_dir(os.getcwd()):
                print("error: associate-clone must run inside the canonical git checkout; "
                      "from a non-git directory there is no git-backed target identity "
                      "to bind the clone to", file=sys.stderr)
                return 2
            # one transaction: if the association refuses (non-git clone
            # path, already-registered conflict, ...), the registration rolls
            # back with it. insert-only state offers no recovery from the
            # poison a half-committed command would leave behind
            with taskstore.write_transaction(db):
                repo_id = taskstore.resolve_repo(db, os.getcwd(), register=True)
                outcome = memmod.associate_clone(
                    db, args.path, repo_id, actor=actor, rationale=rationale)
            print(outcome["detail"])
            return 0
        if args.memory_cmd == "record":
            lid = memmod.record_lesson(
                db, args.scope, args.scope_key, args.kind, args.content,
                evidence_ref=args.evidence_ref, actor=actor, rationale=rationale,
                claim_key=args.claim_key, claim_value=args.claim_value)
            row = db.execute("SELECT status FROM lessons WHERE id=?", (lid,)).fetchone()
            print(f"lesson {lid} recorded as {row['status']} in {args.scope} scope")
            if adapter is not None:
                # the mirror follows the local commit — never inside it, never
                # blocking it; failures reconcile later with the same lesson id
                line = _memory_reconcile_line(hsmod.reconcile_best_effort(db, adapter))
                if line:
                    print(line)
            return 0
        if args.memory_cmd == "consolidate":
            outcome = memmod.consolidate_task(db, args.task_id, actor=actor)
            print(f"{outcome['detail']} — {outcome['archived']} transient artifact(s) archived, "
                  f"{len(outcome['promoted'])} lesson(s) promoted, {len(outcome['skipped'])} skipped")
            if adapter is not None:
                line = _memory_reconcile_line(hsmod.reconcile_best_effort(db, adapter))
                if line:
                    print(line)
            return 0
        if args.memory_cmd == "propose":
            outcome = memmod.propose_promotion(db, args.lesson_id, args.to_scope,
                                               actor=actor, rationale=rationale)
            print(outcome["detail"])
            return 0
        if args.memory_cmd == "decide":
            outcome = memmod.decide_promotion(db, args.promotion_id, args.approve,
                                              actor=actor, rationale=rationale)
            print(outcome["detail"])
            if adapter is not None:
                # the mirror follows the local commit — never inside it, never
                # blocking it; failures reconcile later with the same lesson id
                line = _memory_reconcile_line(hsmod.reconcile_best_effort(db, adapter))
                if line:
                    print(line)
            return 0
        if args.memory_cmd == "withdraw":
            outcome = memmod.withdraw_lesson(db, args.lesson_id, actor=actor, rationale=rationale)
            print(outcome["detail"])
            if adapter is not None:
                # the mirror follows the local commit — never inside it, never
                # blocking it; failures reconcile later with the same lesson id
                line = _memory_reconcile_line(hsmod.reconcile_best_effort(db, adapter))
                if line:
                    print(line)
            return 0
        if args.memory_cmd == "sweep":
            outcome = memmod.sweep_expired(db, actor=actor, dry_run=args.dry_run)
            if args.dry_run:
                print(f"dry run: {outcome['expired']} expired transient artifact(s) eligible")
                for ref in outcome["refs"]:
                    print(f"  {ref}")
            else:
                print(outcome["detail"])
            return 0
        if args.memory_cmd == "retention":
            try:
                days = None if args.days.lower() in ("null", "never", "none") else float(args.days)
            except ValueError:
                print(f"error: days must be numeric or 'never', got {args.days!r}", file=sys.stderr)
                return 2
            outcome = memmod.retention_for(db, args.scope, args.artifact_type, days, actor=actor)
            print(f"retention for {outcome['scope']}/{outcome['artifact_type']}: "
                  f"{outcome['retention_days']} — {outcome['detail']}")
            return 0
        if args.memory_cmd == "exclude-secret":
            try:
                with open(args.content_file) as f:
                    content = f.read()
            except (OSError, UnicodeDecodeError) as exc:
                print(f"error: cannot read content file: {exc}", file=sys.stderr)
                return 2
            outcome = memmod.record_secret_exclusion(
                db, content, args.pattern_class, actor=actor, rationale=rationale)
            print(f"exclusion recorded for content {outcome['content_hash'][:12]}… "
                  f"class {outcome['pattern_class']}")
            return 0
        if args.memory_cmd == "recall":
            # register=False: a read-only probe never writes identity rows —
            # an unregistered checkout simply recalls global scope only
            repo_id = taskstore.resolve_repo(db, os.getcwd(), register=False)
            # the probe answers 'what would dispatch recall' — so it verifies
            # against the same live catalog dispatch uses, derived from a real
            # inventory assembly rather than the static file. a probe failure
            # degrades to no-exclusion diagnostics, never blocks the read
            try:
                probe_inv, _probe_pol, _probe_problems, _probe_meta = invmod.assemble(
                    store.load_config(), installed_only=True)
                probe_catalog = memmod.catalog_from_inventory(probe_inv)
            except Exception as exc:
                # loud degradation: the probe is diagnostics — a silent skip
                # would let the operator believe lessons were verified against
                # the live catalog when nothing was verified at all
                probe_catalog = None
                print(f"warning: live catalog assembly failed ({exc}) — recall "
                      "verification skipped; no stale-provider exclusions apply",
                      file=sys.stderr)
            recall = memmod.recall_lessons(
                db, repo_id, args.query, phase=args.phase, budget_tokens=args.budget,
                hindsight=adapter, catalog=probe_catalog)
            if args.json:
                print(json.dumps({k: v for k, v in recall.items() if k != "selected"}
                                 | {"selected": [{kk: vv for kk, vv in s.items() if kk != "text"}
                                                 for s in recall["selected"]]},
                                indent=1, sort_keys=True))
                return 0
            print(f"source: {recall['source']} — {recall['token_estimate']} token(s) "
                  f"of {recall['budget']} budget, terms: {', '.join(recall['terms']) or '(none)'}")
            if recall.get("degraded"):
                print(f"degraded: {recall['degraded']['detail']} ({recall['degraded']['error']})")
            if not recall["selected"]:
                print(recall.get("detail", "no verified applicable lesson matched"))
            for entry in recall["selected"]:
                print(f"\n{entry['text']}")
            if recall["omitted"]:
                print(f"\nomitted (budget): {', '.join(o['id'] for o in recall['omitted'])}")
            return 0
        if args.memory_cmd == "hindsight":
            if args.hindsight_cmd == "status":
                try:
                    status_cfg = store.load_config()
                except (OSError, ValueError, KeyError) as exc:
                    # unreadable config must never traceback a memory command —
                    # the report shape handles a failed declaration honestly
                    report = {"ok": False, "checks": [{"name": "configured", "ok": False,
                                                       "detail": f"config unreadable: {exc}"}]}
                else:
                    report = hsmod.verification_report(status_cfg)
                if args.json:
                    print(json.dumps(report, indent=1, sort_keys=True))
                    return 0 if report["ok"] else 1
                print(f"hindsight integration: {'verified' if report['ok'] else 'NOT verified'}")
                for chk in report["checks"]:
                    print(f"  [{'ok' if chk['ok'] else 'FAIL'}] {chk['name']}: {chk['detail']}")
                return 0 if report["ok"] else 1
            if args.hindsight_cmd == "publish":
                if adapter is None:
                    print("hindsight is not enabled or its declaration is invalid — "
                          "nothing to publish; 'subr memory hindsight status' reports why",
                          file=sys.stderr)
                    return 2
                report = hsmod.reconcile_publications(db, adapter)
                if args.json:
                    print(json.dumps(report, indent=1, sort_keys=True))
                else:
                    line = _memory_reconcile_line(report)
                    print(line or "hindsight: mirror already in sync — nothing owed")
                return 1 if (report["failed"] or report.get("skipped")) else 0
        if args.memory_cmd == "rebuild-index":
            outcome = memmod.rebuild_recall_index(db)
            print(outcome["detail"])
            return 0
        print(f"error: unknown memory command {args.memory_cmd!r}", file=sys.stderr)
        return 2
    except memmod.MemoryError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    finally:
        db.close()


def cmd_resolve_exhaustion(args):
    db = _open_store()
    if db is None:
        return 1
    try:
        if not args.note or not args.note.strip():
            print("error: --note carrying the resolution evidence is required; a recorded "
                  "human resolution without evidence is not a lifting path", file=sys.stderr)
            return 2
        windows = [w.strip() for w in (args.windows or "").split(",") if w.strip()]
        if not windows:
            print("error: at least one --windows entry is required (comma-separated)",
                  file=sys.stderr)
            return 2
        try:
            written = capmod.record_exhaustion_human_resolution(
                db, args.integration, args.group, windows,
                actor=args.actor or "operator", note=args.note)
        except capmod.CapacityValidationError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        print(f"recorded human exhaustion resolution for {args.integration}/{args.group} "
              f"windows {','.join(windows)} ({len(written)} observations); "
              "windows without reset evidence lift on the next admission evaluation")
        return 0
    finally:
        db.close()


def cmd_resolve_reservation(args):
    db = _open_store()
    if db is None:
        return 1
    try:
        if not args.note or not args.note.strip():
            print("error: --note carrying the resolution evidence is required", file=sys.stderr)
            return 2
        try:
            resolved = capmod.human_resolve_attempt_reservations(
                db, args.attempt, actor=args.actor or "operator",
                resolution=args.resolution, note=args.note)
        except capmod.CapacityReservationError as exc:
            problems = exc.args[0] if exc.args and isinstance(exc.args[0], list) else [str(exc)]
            print("error: " + "; ".join(str(p) for p in problems), file=sys.stderr)
            return 2
        if not resolved:
            print(f"{args.attempt}: no unresolved reservations")
            return 0
        print(f"{args.attempt}: {resolved} reservation(s) recorded as human-resolved "
              f"({args.resolution}); the resolution never releases consumption evidence — "
              "the rows remain visible as resolved")
        return 0
    finally:
        db.close()


def cmd_models(args):
    cfg = store.load_config()
    providers.discover_devin(cfg)
    live = providers.refresh(cfg)
    if "error" in live:
        print(live["error"], file=sys.stderr)
    for sub, sub_cfg in sorted(cfg.get("subscriptions", {}).items()):
        if not sub_cfg.get("enabled", True):
            continue
        print(f"{sub}:")
        for model, mcfg in sub_cfg.get("models", {}).items():
            detail = f" [Free, {mcfg['max_context_tokens']} context]" if mcfg.get("cost_tier") == "Free" else ""
            print(f"  {model:<28} {', '.join(mcfg.get('capabilities', []))}{detail}")
    local_cfg = cfg.get("local", {})
    models = router.list_local_models(local_cfg)
    print(f"local ({local_cfg.get('base_url')}): {', '.join(models) if models else 'OFFLINE'}")
    return 0


def cmd_sync(args):
    """Import real usage from Claude Code / Codex session logs into the ledger."""
    cfg = store.load_config()
    report = syncmod.sync(cfg)
    report["antigravity"] = providers.refresh(cfg)
    if cfg["subscriptions"].get("devin", {}).get("enabled"):
        report["devin"] = providers.sync_devin()
    if args.json:
        print(json.dumps(report, indent=1))
    else:
        for name in ("antigravity", "devin"):
            if name in report:
                print(f"{name}: {json.dumps(report[name])}")
        if report["imported"]:
            print(f"imported {report['imported']} burn(s), {report['tokens']:,} tokens")
        else:
            print("no new Claude/Codex tokens")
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
    sp.add_argument("--acus", type=float, help="Devin ACUs (fractional amounts allowed)")
    sp.add_argument("--session")
    sp.add_argument("--note")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_burn)

    sp = sub.add_parser("sync", help="import Claude/Codex tokens and Devin ACUs; check live Antigravity quotas")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_sync)

    sp = sub.add_parser("route", help="pick best available model; local fallback, never paid APIs")
    sp.add_argument("--task")
    sp.add_argument("--capability")
    sp.add_argument("--orca", action="store_true", help="only consider installed Orca agents for subscriptions")
    sp.add_argument("--agent", choices=["antigravity", "devin", "claude", "codex"])
    sp.add_argument("--launch", action="store_true", help="start the selected installed agent in this worktree with --task")
    sp.add_argument("--smart", action="store_true", help="classify task with the local small model")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_route)

    sp = sub.add_parser("plan", help="read-only phase preview for a task; never launches or mutates")
    sp.add_argument("--task", required=True)
    sp.add_argument("--json", action="store_true")
    sp.add_argument("--smart", action="store_true", help="ask the local model for a complexity opinion")
    sp.add_argument("--orca", action="store_true", help="only consider installed Orca agents")
    sp.add_argument("--opt-in", action="store_true", help="confirm use of nearly-exhausted frontier bands for this preview")
    sp.set_defaults(fn=cmd_plan)

    sp = sub.add_parser("tasks", help="orchestrated task status (never launches work)")
    sp.add_argument("action", nargs="?", default="status", choices=["status"])
    sp.add_argument("--all", action="store_true", help="include completed and abandoned")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_tasks)

    sp = sub.add_parser("run", help="create a task and start supervised multi-phase execution")
    sp.add_argument("--task", required=True)
    sp.add_argument("--supervised-read-only", action="store_true",
                    help="confirm you will watch an unsandboxed research/review worker")
    sp.set_defaults(fn=cmd_run)

    sp = sub.add_parser("resume", help="reconcile finished phases and continue a task")
    sp.add_argument("id")
    sp.add_argument("--supervised-read-only", action="store_true",
                    help="confirm you will watch an unsandboxed research/review worker")
    sp.add_argument("--reconcile-only", action="store_true",
                    help="validate/reconcile a pending artifact here, but do not run validation or dispatch the next phase")
    sp.set_defaults(fn=cmd_resume)

    sp = sub.add_parser("reactivate",
                        help="re-enter a phase blocked by verified zero-effect terminal evidence")
    sp.add_argument("id")
    sp.add_argument("--attempt", help="terminal-failure attempt id; defaults to the latest for the task")
    sp.add_argument("--note", required=True,
                    help="zero-effect evidence the operator inspected (required and recorded)")
    sp.add_argument("--confirm-zero-effect", action="store_true",
                    help="explicitly confirm there was no artifact, checkout mutation or externally visible effect")
    sp.add_argument("--actor", default=None)
    sp.add_argument("--supervised-read-only", action="store_true",
                    help="confirm you will watch an unsandboxed research/review worker")
    sp.set_defaults(fn=cmd_reactivate)

    sp = sub.add_parser("accept-artifact",
                        help="reinterpret a contradictory invalid artifact as a failure outcome, feeding its content downstream")
    sp.add_argument("id")
    sp.add_argument("--attempt", help="invalid-artifact attempt id; defaults to the latest for the task")
    sp.add_argument("--note", required=True,
                    help="operator rationale for the reinterpretation (required and recorded)")
    sp.add_argument("--actor", default=None)
    sp.add_argument("--supervised-read-only", action="store_true",
                    help="confirm you will watch an unsandboxed research/review worker")
    sp.set_defaults(fn=cmd_accept_artifact)

    sp = sub.add_parser("continue-correction",
                        help="reconcile the capped failure artifact after the operator raises the correction cap")
    sp.add_argument("id")
    sp.add_argument("--note", required=True,
                    help="operator rationale for exceeding the correction cap (required and recorded)")
    sp.add_argument("--actor", default=None)
    sp.add_argument("--supervised-read-only", action="store_true",
                    help="confirm you will watch an unsandboxed research/review worker")
    sp.set_defaults(fn=cmd_continue_correction)

    sp = sub.add_parser("review", help="request independent review of the current diff")
    sp.add_argument("id")
    sp.add_argument("--frontier", action="store_true", help="require a frontier reviewer")
    sp.add_argument("--supervised-read-only", action="store_true",
                    help="confirm you will watch an unsandboxed review worker")
    sp.set_defaults(fn=cmd_review)

    sp = sub.add_parser("escalate", help="request frontier diagnosis for a stuck task")
    sp.add_argument("id")
    sp.set_defaults(fn=cmd_escalate)

    sp = sub.add_parser("approve", help="approve the current plan revision of a task")
    sp.add_argument("id")
    sp.set_defaults(fn=cmd_approve)

    sp = sub.add_parser("abandon", help="end a task and release ownership")
    sp.add_argument("id")
    sp.add_argument("--reason")
    sp.set_defaults(fn=cmd_abandon)

    sp = sub.add_parser("answer", help="record an answer to a waiting task prompt")
    sp.add_argument("id")
    sp.add_argument("--text", required=True)
    sp.set_defaults(fn=cmd_answer)

    sp = sub.add_parser("limit", help="show/set window limit overrides")
    sp.add_argument("action", nargs="?", default="show")
    sp.add_argument("key", nargs="?")
    sp.add_argument("tokens", nargs="?", type=int)
    sp.set_defaults(fn=cmd_limit)

    sp = sub.add_parser("memory", help="orchestrator memory: identity resolution and scope associations")
    memsub = sp.add_subparsers(dest="memory_cmd", required=True)
    mp = memsub.add_parser("identity", help="show how a checkout resolves through the memory identity chain")
    mp.add_argument("path", nargs="?")
    mp.add_argument("--json", action="store_true")
    mp = memsub.add_parser("associate-workspace",
                           help="bind this checkout's repository to a workspace (recorded, insert-only)")
    mp.add_argument("name")
    mp.add_argument("--note", required=True,
                    help="rationale recorded with the association (required — the "
                         "isolation-boundary decision is the audit trail)")
    mp.add_argument("--actor")
    mp = memsub.add_parser("associate-clone",
                           help="bind a separate clone checkout to this repository's identity")
    mp.add_argument("path", help="path to the other clone's checkout")
    mp.add_argument("--note", required=True,
                    help="rationale recorded with the association (required — binding "
                         "durable identity is an audit-trailed decision)")
    mp.add_argument("--actor")
    mp = memsub.add_parser("record", help="record a lesson (secret-scanned; evidence-backed lessons are verified at recording)")
    mp.add_argument("scope", choices=["task", "repository", "workspace", "global"])
    mp.add_argument("scope_key")
    mp.add_argument("kind")
    mp.add_argument("content")
    mp.add_argument("--evidence", dest="evidence_ref",
                    help="evidence reference backing the lesson — evidence-backed "
                         "lessons are verified (active) at recording; without it "
                         "the lesson stays a candidate")
    mp.add_argument("--note", help="rationale recorded with the action")
    mp.add_argument("--claim-key",
                    help="machine-checkable claim subject (normalized); with --claim-value "
                         "enables cross-scope conflict detection and catalog verification")
    mp.add_argument("--claim-value",
                    help="the asserted fact for the claim subject (normalized, compared "
                         "case-insensitively); both-or-neither with --claim-key")
    mp.add_argument("--actor")
    mp = memsub.add_parser("consolidate", help="consolidate a terminal task (idempotent)")
    mp.add_argument("task_id")
    mp.add_argument("--actor")
    mp = memsub.add_parser("propose", help="propose a lesson for workspace/global promotion")
    mp.add_argument("lesson_id")
    mp.add_argument("to_scope", choices=["workspace", "global"])
    mp.add_argument("--note")
    mp.add_argument("--actor")
    mp = memsub.add_parser("decide", help="approve or reject a proposed promotion")
    mp.add_argument("promotion_id")
    grp = mp.add_mutually_exclusive_group(required=True)
    grp.add_argument("--approve", action="store_true", default=None)
    grp.add_argument("--reject", dest="approve", action="store_false", default=None)
    mp.add_argument("--note")
    mp.add_argument("--actor")
    mp = memsub.add_parser("withdraw", help="withdraw a lesson in every scope it reached")
    mp.add_argument("lesson_id")
    mp.add_argument("--note")
    mp.add_argument("--actor")
    mp = memsub.add_parser("sweep", help="clean up expired transient artifacts")
    mp.add_argument("--dry-run", action="store_true")
    mp = memsub.add_parser("retention", help="set retention policy for a scope/type pair")
    mp.add_argument("scope")
    mp.add_argument("artifact_type")
    mp.add_argument("days", help="days, or 'never'")
    mp = memsub.add_parser("recall", help="probe bounded recall for a query (read-only, advisory)")
    mp.add_argument("query")
    mp.add_argument("--phase", help="phase context for relevance ranking")
    mp.add_argument("--budget", type=int, default=memmod.RECALL_BUDGET_TOKENS)
    mp.add_argument("--json", action="store_true")
    mp = memsub.add_parser("hindsight",
                           help="optional Hindsight integration: verification status and publication")
    hssub = mp.add_subparsers(dest="hindsight_cmd", required=True)
    hs = hssub.add_parser("status", help="verify the data boundary, local-inference attestation and service reachability")
    hs.add_argument("--json", action="store_true")
    hs = hssub.add_parser("publish", help="reconcile the remote mirror — publish owed lessons, clean withdrawn ones")
    hs.add_argument("--json", action="store_true")
    mp = memsub.add_parser("rebuild-index",
                           help="rebuild the derived FTS5 recall index from canonical rows")
    mp = memsub.add_parser("exclude-secret",
                           help="record a per-case false-positive secret-scan exclusion")
    mp.add_argument("pattern_class")
    mp.add_argument("content_file", help="file carrying the exact reviewed content")
    mp.add_argument("--note")
    mp.add_argument("--actor")
    sp.set_defaults(fn=cmd_memory)

    sp = sub.add_parser("resolve-exhaustion",
                        help="record a human resolution of an exhaustion quarantine (evidence required)")
    sp.add_argument("group", help="shared quota group, e.g. 'Claude and GPT models'")
    sp.add_argument("--integration", default="antigravity")
    sp.add_argument("--windows", required=True,
                    help="comma-separated window names the resolution covers (e.g. 5h,weekly)")
    sp.add_argument("--note", required=True,
                    help="the resolution evidence: what the operator verified and how")
    sp.add_argument("--actor", default=None)
    sp.set_defaults(fn=cmd_resolve_exhaustion)

    sp = sub.add_parser("resolve-reservation",
                        help="record a human resolution of an attempt's counted reservations")
    sp.add_argument("attempt", help="attempt id whose reservations are resolved")
    sp.add_argument("--resolution", required=True,
                    choices=["release-zero-usage", "supersede-consumption", "dismiss-inconsistent"],
                    help="the resolution kind being attested; the note carries the evidence")
    sp.add_argument("--note", required=True, help="the resolution evidence")
    sp.add_argument("--actor", default=None)
    sp.set_defaults(fn=cmd_resolve_reservation)

    sp = sub.add_parser("models", help="list configured subscriptions/models/capabilities")
    sp.set_defaults(fn=cmd_models)

    sp = sub.add_parser("doctor", help="read-only environment check")
    sp.set_defaults(fn=cmd_doctor)

    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())