"""`itsm run --dry-run --case <key>`: phase 3's thin slice (END_TO_END_ITSM.md §13).

Drives one case of a seeded run through the case graph with every write planned and none sent: reads come from
the instance, every identity's client is a dry-run client. The case is picked by key (planted-a..d or decoy) from
the run's ground truth; that choice is only which case to drive, never an input to a decision.
"""
from __future__ import annotations

import dataclasses
import json
import os
from datetime import timedelta
from pathlib import Path

from itsm import tick
from itsm.adapters import pm
from itsm.case import Ctx, build, case_id_for
from itsm.data import load
from itsm.data.generate import plan as world_plan
from itsm.platform import policy, settings
from itsm.platform.audit import Audit
from itsm.platform.clock import Clock, parse_sn
from itsm.platform.settings import ROOT
from itsm.platform.sn import DryRun, SNClient

TICK_CAP_HOURS = 240  # a dry run's incident stages stop here at the latest


def _llm_env(s: settings.Settings) -> None:
    """pm-agent's LLM settings from the orchestrator's, only when a real key is set.

    LLM_PROVIDER, LLM_MODEL and LLM_API_KEY win (the user chose Anthropic, 2026-11-20); XAI_* is the ADR 0008 fallback.
    """
    real = {k: v for k, v in s.values.items() if v and v != "replace-me"}
    if real.get("LLM_API_KEY"):
        for k in ("LLM_PROVIDER", "LLM_MODEL", "LLM_API_KEY"):
            if k in real:
                os.environ.setdefault(k, real[k])
    elif real.get("XAI_API_KEY"):
        os.environ.setdefault("LLM_PROVIDER", "xai")
        os.environ.setdefault("LLM_MODEL", real.get("XAI_MODEL", ""))
        os.environ.setdefault("LLM_API_KEY", real["XAI_API_KEY"])


def dry_run(run_id: str, case_key: str, var: Path = ROOT / "var") -> dict:
    s = settings.load(required=("SN_INSTANCE_URL", "SN_USER", "SN_PASSWORD", "SN_PROBLEM_USER",
                                "SN_PROBLEM_PASSWORD", "SN_INCIDENT_USER", "SN_INCIDENT_PASSWORD"))
    m = json.loads(load.manifest_path(run_id, var).read_text())
    tag = m["tag"]
    audit = Audit(var / f"audit_dryrun_{run_id}.jsonl", run_id=run_id)
    shared = DryRun()

    def client(user_key: str, identity: str, duty: str | None) -> SNClient:
        return SNClient(s.instance, s.get(f"{user_key}_USER"), s.get(f"{user_key}_PASSWORD"), identity=identity,
                        audit=audit, secrets=s.secrets(), dry_run=shared, duty=duty)

    # service (SN_USER): metadata reads and the simulator's stream incidents; every identity is held to its duty
    clients = {"service": client("SN", s.get("SN_USER"), "service"),
               "problem": client("SN_PROBLEM", s.get("SN_PROBLEM_USER"), "problem"),
               "incident": client("SN_INCIDENT", s.get("SN_INCIDENT_USER"), "incident")}
    _llm_env(s)
    inst = pm.instance_file(clients["service"], var / "pm_instance.json")
    with pm.use(inst, var / "pm-runs"):
        import detection_agent
        import llm

        view = pm.View(clients["problem"], "dry run")
        incidents = view.get_all("incident", f"correlation_id={tag}", fields=detection_agent.FIELDS)
        world = pm.world(view, tag)
        names = {k: v["name"] for k, v in world[1].items()}
        candidates = detection_agent.detect(incidents, names)
        gt = m["ground_truth"]
        target = gt["decoy"]["ci"] if case_key == "decoy" else gt["clusters"][case_key.removeprefix("planted-")]["ci"]
        cand = next((c for c in candidates if names.get(c["cmdb_ci"]) == target), None)
        if cand is None:
            return {"case": case_key, "error": f"detection found no candidate on {target}",
                    "candidates": [c["where"] for c in candidates]}
        ctx = Ctx(tag=tag, policy=policy.load(), clock=Clock(parse_sn(m["anchor"][:19].replace("T", " "))),
                  catalog=world_plan()["catalog"], clients=clients, view=view, world=world, llm=llm.available())
        tick_out = _ticks(dataclasses.replace(ctx, clock=Clock(ctx.clock.now)), m, case_key, var)
        case_id = case_id_for(tag, case_key)
        final = build(ctx).invoke({"schema": "case/v1", "case_id": case_id, "run_id": run_id, "candidate": cand,
                                   "decisions": [], "terminal": None})
    sent = [r for r in audit.rows if r["node"] == "sn" and not r["action"].startswith("GET") and r["result"] != "planned"]
    out = {"case": case_key, "case_id": case_id, "candidate": {k: cand[k] for k in ("id", "where", "incident_count",
                                                                                 "peak_14d", "confidence")},
           "llm": llm.describe() if ctx.llm else "unavailable", "terminal": final.get("terminal"),
           "decisions": final.get("decisions", []), "plan": ctx.plan, "tick": tick_out,
           "reads": sum(1 for r in audit.rows if r["action"].startswith("GET")), "writes_sent": len(sent)}
    (var / f"dryrun_{run_id}_{case_key}.json").write_text(json.dumps(out, indent=1, default=str))
    return out


def _ticks(tctx: Ctx, m: dict, case_key: str, var: Path) -> dict:
    """Stages 1-4 over the stream, from the anchor until the case's first stream incident is resolved (24 hours
    for the decoy, which has none). Idle hours are skipped; every other tick is a full graph invocation."""
    approvals = var / f"incident_approvals_dryrun_{m['run_id']}.jsonl"
    approvals.unlink(missing_ok=True)
    history = [r for r in world_plan(m["seed"])["incidents"] if r["phase"] == "history"]
    w = tick.world(tctx.clients["service"], m, history)
    graph = tick.build(tctx, w, approvals)
    gt = m["ground_truth"]
    target = None if case_key == "decoy" else gt["clusters"][case_key.removeprefix("planted-")]["stream"][0]
    start, state, n = tctx.clock.now, {"open": {}, "decisions": [], "watermark": ""}, 0
    while True:
        tick.emit(tctx, w, tctx.clock.now)
        state = graph.invoke({**state, "tick": tctx.clock.sn()})
        n += 1
        elapsed = tctx.clock.now - start
        if (target and target in w.emitted and w.emitted[target] not in state["open"]) or \
                (not target and elapsed >= timedelta(hours=24)):
            break
        nxt = tick.next_event(w, state, tctx.clock.now)
        if nxt is None or nxt - start > timedelta(hours=TICK_CAP_HOURS):
            break
        tctx.clock.advance((nxt - tctx.clock.now).total_seconds() / 3600)
    d = state["decisions"]
    return {"ticks": n, "until": tctx.clock.sn(), "emitted": len(w.emitted), "still_open": len(state["open"]),
            "assigned": sum(1 for x in d if x["stage"] == "3 assign" and x["result"] == "approved"),
            "resolved": sum(1 for x in d if x["stage"] == "4 restore" and x["result"] == "approved"),
            "not_approved": [x for x in d if x["result"] != "approved"],
            "target": target, "target_sys_id": w.emitted.get(target, "") if target else "", "decisions": d}


def print_report(out: dict) -> None:
    if out.get("error"):
        print(f"{out['case']}: {out['error']} (candidates: {out['candidates']})")
        return
    c = out["candidate"]
    print(f"dry run {out['case_id']} ({out['case']}): candidate {c['id']} on {c['where'].split(' / ')[0]}, "
          f"{c['incident_count']} incidents, confidence {c['confidence']}; LLM {out['llm']}")
    print("\ndecisions")
    for d in out["decisions"]:
        print(f"  {d['node']:13} {d['rule']:5} {d['result']}: {d['reason'][:110]}")
    k = out["tick"]
    print(f"\nincident stages 1-4: {k['ticks']} ticks to {k['until']}; {k['emitted']} stream incidents raised, "
          f"{k['assigned']} assigned, {k['resolved']} resolved, {k['still_open']} still open, "
          f"{len(k['not_approved'])} not approved by the incident policy")
    for x in k["not_approved"][:10]:
        print(f"  {x['stage']:10} {x['incident']:12} {x['result']}: {x['reason'][:90]}")
    tick_stages = ("0 ", "1 ", "2 ", "3 ", "4 ")
    print("\nplanned writes (none sent)")
    if k["target"]:
        n = sum(1 for p in out["plan"] if p["stage"].startswith(tick_stages))
        print(f"  stages 0-4 for this case's first stream incident {k['target']} (all {n} in the JSON):")
    for p in out["plan"]:
        if p["stage"].startswith(tick_stages) and not (k["target"] and (k["target_sys_id"] in p["action"]
                                                                        or f"incident {k['target']}" in p["detail"])):
            continue
        src = "" if p["source"] == "orchestrator" else f"  [{p['source']}]"
        print(f"  {p['stage']:18} {p['identity']:22} {p['action'][:58]}{src}")
    print(f"\nterminal: {out['terminal']}   reads: {out['reads']}   writes sent: {out['writes_sent']}")
    print("RESULT: " + ("DRY RUN OK (0 writes)" if out["writes_sent"] == 0 else "WRITES WERE SENT"))
