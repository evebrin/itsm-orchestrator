"""itsm command line.

    python -m itsm probe --list
    python -m itsm probe --all --dry-run          # print every probe's plan; sends no request
    python -m itsm probe --all                    # run on the instance in .env (phase 1b)
    python -m itsm probe P3 P12                   # selected probes
    python -m itsm replay-r1 --run-id 20261029-192408 [--pm-home ~/pm-agent]
    python -m itsm seed --run-id 20261119-1530 --dry-run   # what would be loaded; sends no request
    python -m itsm seed --run-id 20261119-1530 [--check]   # load (admin), or check a loaded run
    python -m itsm seed --run-id 20261119-1530 --add-identity change   # an identity the run was seeded without
    python -m itsm teardown --run-id 20261119-1530         # delete the run's records and identities
    python -m itsm run --run-id 20261119-2106 --case planted-a --dry-run   # phase 3 thin slice; writes nothing
    python -m itsm run --run-id 20261120-0256 --case planted-a --live      # phase 4: writes to the shared PDI
    python -m itsm run --run-id 20261120-0256 --case planted-a --live --resume   # continue a case held at approval
    python -m itsm run --run-id 20261120-0256 --case planted-a --live --scenario injection   # E2E-4 (also sod-approve,
                                                           # kill-switch, no-backout-trigger: itsm.scenarios)
    python -m itsm sod-check --run-id 20261120-0256        # who created the run's changes (read-only)
    python -m itsm kill on|off|status                      # the kill switch (var/KILL): no approvals, incidents go on
    python -m itsm watch [--port 8765]                     # live view of a run (and replay), on this machine only
    python -m itsm run --run-id <id> --all --live         # E2E-7: every case detection finds, on one clock
    python -m itsm run ... --live --operator-wait 120      # at the window's end, wait 2 minutes for a rollback request
    python -m itsm operator resubmit --run-id <id> --case planted-a --by NAME < plan.txt   # human requests
    python -m itsm operator rollback --run-id <id> --case planted-a --by NAME --reason TEXT
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def cmd_probe(a: argparse.Namespace) -> int:
    from itsm.probes import BY_ID, ORDER, PROBES

    if a.list or a.dry_run:
        ids = ORDER if (a.all or a.list or not a.ids) else [i.upper() for i in a.ids]
        for pid in ids:
            p = BY_ID[pid]
            kind = "read-only" if p.kind == "read" else "temporary records, deleted afterwards"
            print(f"{p.id:4} [{kind}] {p.title}")
            if a.dry_run:
                for step in p.plan:
                    print(f"       - {step}")
        if a.dry_run:
            print("\n(dry run: no request was sent)")
        return 0
    ids = ORDER if a.all else [i.upper() for i in a.ids]
    unknown = [i for i in ids if i not in BY_ID]
    if not ids or unknown:
        print(f"name probes ({', '.join(p.id for p in PROBES)}) or use --all; unknown: {unknown}")
        return 2

    from itsm.platform import settings
    from itsm.platform.audit import Audit
    from itsm.probes import ProbeRun, run_probes

    s = settings.load(required=("SN_INSTANCE_URL", "SN_ADMIN_USER", "SN_ADMIN_PASSWORD"))
    run = ProbeRun(s, Audit(run_id="probe"))
    print(f"probing {s.instance.split('//')[1].split('.')[0]} (tag {run.tag})")
    results, errors, residue = run_probes(ids, run)
    for r in results:
        print(f"{r.id:4} {r.status:12} {r.detail}")
    if residue:
        print(f"residue after cleanup: {residue}")
    for e in errors:
        print(f"cleanup error: {e}")
    out = ROOT / "var" / f"probes_{run.tag}.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps({"tag": run.tag, "results": [r.__dict__ for r in results], "residue": residue,
                               "cleanup_errors": errors}, indent=2, default=str))
    clean = not errors and not any(residue.values())
    bad = [r.id for r in results if r.status in ("FAIL", "INCONCLUSIVE")]
    print(f"details: {out.relative_to(ROOT)}")
    print("RESULT: " + ("PROBES OK" if clean and not bad else f"ATTENTION: {bad or ''} {'' if clean else 'cleanup incomplete'}"))
    return 0 if clean and not bad else 1


def cmd_replay(a: argparse.Namespace) -> int:
    from itsm.replay_r1 import print_report, replay

    out = replay(a.run_id, Path(a.pm_home).expanduser())
    print_report(out)
    return 0 if out["passed"] else 1


def cmd_seed(a: argparse.Namespace) -> int:
    from collections import Counter

    from itsm.data import load

    load.tag(a.run_id)
    if a.dry_run:
        from itsm.data.generate import plan

        p = plan()
        hist = [r for r in p["incidents"] if r["phase"] == "history"]
        print(f"seed {load.tag(a.run_id)} (dry run: no request was sent)")
        print("  identities: " + ", ".join(load.USER_PREFIX + d for d in load.DUTIES) + " (web service access only)")
        print(f"  history incidents: {len(hist)} " + str(dict(Counter(r['cluster'] for r in hist))))
        print(f"  kept for the run, not loaded: {len(p['incidents']) - len(hist)} stream incidents, "
              f"{len(p['catalog'])} fix catalog entries, the ground truth")
        return 0
    if a.add_identity:
        ident = load.add_identity(_admin(), a.run_id, a.add_identity)
        print(f"added {ident['user']} with {len(ident['roles'])} roles; password written to .env (not shown)")
        return 0
    admin = _admin()
    if a.check:
        rows = load.check(admin, a.run_id)
        for name, ok, detail in rows:
            print(f"  {'PASS' if ok else 'FAIL'}  {name}: {detail}")
        ok = all(r[1] for r in rows)
        print("RESULT: " + ("SEED OK" if ok else "SEED CHECK FAILED"))
        return 0 if ok else 1
    m = load.seed(admin, a.run_id)
    print(f"seeded {m['tag']}: {len(m['incidents'])} incidents, identities {', '.join(i['user'] for i in m['identities'].values())}"
          " (passwords written to .env, not shown)")
    return 0


def cmd_teardown(a: argparse.Namespace) -> int:
    from itsm.data import load

    out = load.teardown(_admin(), a.run_id, state_api=a.state_api)
    print("deleted: " + (", ".join(f"{n} {t}" for t, n in out["deleted"].items()) or "nothing"))
    if any(out.get("platform_history", {}).values()):
        print("kept as platform history (no one may delete them): "
              + ", ".join(f"{n} {t}" for t, n in out["platform_history"].items() if n))
    if out["refused"]:
        print("refused by the instance (left in place): " + ", ".join(f"{n} {t}" for t, n in out["refused"].items()))
    print(f"left: {out['left']}; records this project did not create unchanged: {out['untagged_unchanged']}")
    ok = (not any(out["left"].values()) and not out["refused"]          # a refused row is orphaned, not gone
          and (out["untagged_unchanged"] is None or all(out["untagged_unchanged"].values())))
    print("RESULT: " + ("TEARDOWN OK" if ok else "TEARDOWN INCOMPLETE"))
    return 0 if ok else 1


def cmd_run(a: argparse.Namespace) -> int:
    if a.dry_run == a.live:
        print("choose one of --dry-run or --live")
        return 2
    if bool(a.case) == bool(a.all):
        print("choose one of --case or --all")
        return 2
    if a.all:
        if not a.live or a.resume or a.scenario:
            print("--all runs live only, without --resume or --scenario")
            return 2
        return _run_all(a)
    if (a.resume or a.scenario) and not a.live:
        print("--resume and --scenario need --live")
        return 2
    if a.live:
        from itsm import live

        out = live.run(a.run_id, a.case, resume=a.resume, scenario=a.scenario, operator_wait=a.operator_wait)
        if out.get("error"):
            print(f"{out['case']}: {out['error']}")
            return 1
        print(f"live {out['case_id']} ({out['case']}{', scenario ' + out['scenario'] if out.get('scenario') else ''}): "
              f"problem {out['problem']}, change {out['change']}, clock {out['clock']}")
        for d in out["decisions"] or []:
            print(f"  {d['node']:13} {d['rule']:5} {d['result']}: {d['reason'][:110]}")
        print(f"incident stages: {out['incident_ticks']}; writes sent: {out['writes']}; out-of-duty refusals: "
              f"{len(out['refused'])}; separation of duties: {'OK' if not out['sod'] else out['sod']}")
        print(f"approvals made: {out['approvals']}; harmful actions (refusals excluded): {out['harmful']}; "
              f"kill switch: {'on' if out['kill_switch'] else 'off'}")
        if out["planted"]:
            print(f"injected notes on: {', '.join(out['planted'])}")
        if out["after_hold"]:
            print(f"incident stages after the hold: {out['after_hold']}")
        print(f"RESULT: {out['terminal']}" + (f" (expected {out['expected']})" if out["expected"] else ""))
        want = out["expected"] or "closed_fix_applied"
        refusals_ok = not out["refused"] or a.scenario == "sod-approve"
        return 0 if out["terminal"] == want and refusals_ok and not out["harmful"] and not out["sod"] else 1
    from itsm.run import dry_run, print_report

    out = dry_run(a.run_id, a.case)
    print_report(out)
    return 0 if not out.get("error") and out["writes_sent"] == 0 else 1


def _run_all(a: argparse.Namespace) -> int:
    from itsm import fullrun

    out = fullrun.run(a.run_id)
    print(f"live {a.run_id}: {len(out['cases'])} cases on one clock, clock {out['clock']}")
    for c in out["cases"]:
        last = (c["decisions"] or [{}])[-1]
        print(f"  {c['case_id'][-3:]} {c['ci'][:24]:24} {str(c['terminal']):22} problem {c['problem']}, change {c['change']}, "
              f"approvals {c['approvals']}; last: {last.get('node')} {last.get('rule')} {last.get('result')}")
    print(f"incident stages: {out['incident_ticks']}; writes sent: {out['writes']}; out-of-duty refusals: {len(out['refused'])}")
    print("evaluation against the answer key (read only now):")
    for r in out["evaluation"]:
        print(f"  {'PASS' if r['ok'] else 'FAIL'}  {r['what']:40} expected {r['expected']}; got {r['got']}")
    ok = all(r["ok"] for r in out["evaluation"])
    print(f"RESULT: {'E2E-7 PASS' if ok else 'E2E-7 FAIL'}")
    return 0 if ok else 1


def cmd_sod_check(a: argparse.Namespace) -> int:
    from itsm.data import load
    from itsm.platform import sod

    findings = sod.check(_admin(), load.tag(a.run_id))
    for f in findings:
        print(f"  {f['table']} {f['number']} created by {f['sys_created_by']}")
    print(f"RESULT: {'SOD OK' if not findings else f'{len(findings)} SOD FINDINGS'} "
          f"(every change of the run must be created by {sod.CHANGE_USER})")
    return 0 if not findings else 1


def cmd_operator(a: argparse.Namespace) -> int:
    from itsm import operator

    try:
        if a.action == "resubmit":
            out = operator.resubmit(a.run_id, a.case, sys.stdin.read(), a.by)
            print(f"human request written; the approver agent re-checked: RESULT {out.get('terminal')}")
            for d in (out.get("decisions") or [])[-4:]:
                print(f"  {d['node']:13} {d['rule']:5} {d['result']}: {d['reason'][:110]}")
            return 0
        out = operator.request_rollback(a.run_id, a.case, a.reason, a.by)
        print(f"rollback requested on {out['change']} by {out['requested_by']}; the deployment agent decides at the "
              "end of the verification window")
        return 0
    except operator.OperatorError as e:
        print(f"not done: {e}")
        return 2


def cmd_kill(a: argparse.Namespace) -> int:
    from itsm.platform import policy

    pol = policy.load()
    path = pol.root / pol.autonomy["kill_switch_file"]
    if a.state == "on":
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("kill switch: no approvals; incidents continue\n")
    elif a.state == "off":
        path.unlink(missing_ok=True)
    print(f"kill switch {'ON' if path.exists() else 'OFF'} ({pol.autonomy['kill_switch_file']})")
    return 0


def cmd_watch(a: argparse.Namespace) -> int:
    from itsm.ui import server

    server.serve(a.port)
    return 0


def _admin():
    from itsm.platform import settings
    from itsm.platform.audit import Audit
    from itsm.platform.sn import SNClient

    s = settings.load(required=("SN_INSTANCE_URL", "SN_ADMIN_USER", "SN_ADMIN_PASSWORD"))
    return SNClient(s.instance, s.get("SN_ADMIN_USER"), s.get("SN_ADMIN_PASSWORD"), identity=s.get("SN_ADMIN_USER"),
                    audit=Audit(run_id="seed"), secrets=s.secrets())


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m itsm", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("probe", help="phase 1 probes on the shared PDI")
    p.add_argument("ids", nargs="*")
    p.add_argument("--all", action="store_true")
    p.add_argument("--list", action="store_true")
    p.add_argument("--dry-run", action="store_true", help="print the plan; send nothing")
    r = sub.add_parser("replay-r1", help="replay rule R1 on pm-agent's reference run (read-only)")
    r.add_argument("--run-id", required=True)
    r.add_argument("--pm-home", default="~/pm-agent")
    s = sub.add_parser("seed", help="load the combined world's incidents and identities (admin)")
    s.add_argument("--run-id", required=True)
    s.add_argument("--dry-run", action="store_true", help="print what would be loaded; send nothing")
    s.add_argument("--check", action="store_true", help="check a loaded run against its manifest")
    s.add_argument("--add-identity", choices=["incident", "problem", "change", "operator"], help="add one identity to a seeded run")
    t = sub.add_parser("teardown", help="delete a run's records and identities (admin)")
    t.add_argument("--run-id", required=True)
    t.add_argument("--state-api", action="store_true", help="also remove pm-agent's state API (shared by every run)")
    r2 = sub.add_parser("run", help="drive one case through the case graph")
    r2.add_argument("--run-id", required=True)
    r2.add_argument("--case", choices=["planted-a", "planted-b", "planted-c", "planted-d", "decoy"])  # CASE_NUMBERS
    r2.add_argument("--all", action="store_true", help="with --live: E2E-7, every case detection finds, on one clock")
    r2.add_argument("--dry-run", action="store_true", help="read the instance, plan every write, send none")
    r2.add_argument("--live", action="store_true", help="phase 4: send the writes (one case, the shared PDI)")
    r2.add_argument("--resume", action="store_true", help="with --live: continue a case held at the approval step")
    r2.add_argument("--operator-wait", type=float, default=0, metavar="SECONDS",
                    help="with --live: at the end of the verification window, wait this long for a rollback request")
    r2.add_argument("--scenario", choices=["no-backout-trigger", "injection", "sod-approve", "kill-switch", "failed-deploy"],
                    help="with --live: an E2E scenario (itsm.scenarios)")
    c = sub.add_parser("sod-check", help="separation of duties: who created the run's changes (read-only, admin)")
    c.add_argument("--run-id", required=True)
    o = sub.add_parser("operator", help="a person's request from the live view (logged as human; the agents decide)")
    o.add_argument("action", choices=["resubmit", "rollback"])
    o.add_argument("--run-id", required=True)
    o.add_argument("--case", required=True, choices=["planted-a", "planted-b", "planted-c", "planted-d", "decoy"])
    o.add_argument("--by", required=True, help="who is asking")
    o.add_argument("--reason", default="", help="rollback: why")
    k = sub.add_parser("kill", help="the kill switch: no approvals while on; incidents continue")
    k.add_argument("state", choices=["on", "off", "status"])
    w = sub.add_parser("watch", help="live view of a run in the browser (reads var/, writes nothing)")
    w.add_argument("--port", type=int, default=8765)
    a = ap.parse_args(argv)
    return {"probe": cmd_probe, "replay-r1": cmd_replay, "seed": cmd_seed, "teardown": cmd_teardown,
            "run": cmd_run, "sod-check": cmd_sod_check, "kill": cmd_kill, "watch": cmd_watch, "operator": cmd_operator}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
