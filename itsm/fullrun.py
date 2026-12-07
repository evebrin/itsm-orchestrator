"""`itsm run --live --all`: E2E-7, every case of a seeded run on one simulated clock (END_TO_END_ITSM.md §7.1).

The tick graph runs the incident stages every hour that has an event; detection reruns once a simulated day over
the run's incidents and spawns a case for each new candidate (`spawn_cases`). Cases come from detection, not from
the answer key: each candidate gets the next case id (`<tag>-C01`, `-C02`, ...) and a signature (its CI, or the
group detection named) so the same pattern never opens a second case. Every case is its own case-graph thread in one
checkpointer and its own change-graph thread; when a case waits (the planned start, the end of its verification
window) the others and the incident stages carry on. No case waits on another, and a held case blocks nothing.

The run ends when no stream incident is still to arrive, none is open and no case is waiting (or at `--until`).
The answer key is read only afterwards, by `evaluate`, which scores the run against E2E-1/E2E-2 and checks that
the audit holds no `human:` decision (E2E-7).
"""
from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

from itsm import live, tick
from itsm.adapters import cm, pm
from itsm.case import Ctx
from itsm.data import load
from itsm.data.generate import plan as world_plan
from itsm.platform import policy, settings, sod
from itsm.platform.audit import Audit
from itsm.platform.clock import Clock, parse_sn
from itsm.platform.settings import ROOT
from itsm.platform.sn import SNClient

DETECT_EVERY = timedelta(days=1)
EXPECTED = {"a": "closed_fix_applied", "b": "closed_fix_applied", "c": "held_change", "d": "closed_fix_applied"}


def signature(c: dict) -> str:
    """What makes two candidates the same pattern: the CI, or the group detection named when there is none."""
    return c.get("cmdb_ci") or f"where:{c.get('where', '')}"


@dataclass
class Plan:
    """The driver's view of the run; filled by `run`, faked by the tests."""
    clock: Clock
    tick_once: Callable[[], None]                        # emit due stream incidents, run the incident stages now
    next_stream_event: Callable[[], datetime | None]
    detect: Callable[[], list[dict]]                     # candidates over the run's incidents as they are now
    start: Callable[[str, dict], None]                   # (case id, candidate): run the case to its first wait or end
    wait_of: Callable[[str], datetime | None]            # a case's pending wait, or None (ended)
    resume: Callable[[str], None]
    case_id: Callable[[int], str]
    until: datetime | None = None
    cases: dict[str, str] = field(default_factory=dict)  # signature -> case id
    log: list[str] = field(default_factory=list)


def drive(p: Plan) -> dict[str, str]:
    """The one-clock loop. Returns the cases started (signature -> case id)."""
    next_detect = p.clock.now
    while True:
        p.tick_once()
        if p.clock.now >= next_detect:
            for c in p.detect():
                sig = signature(c)
                if sig in p.cases:
                    continue
                cid = p.case_id(len(p.cases) + 1)
                p.cases[sig] = cid
                p.log.append(f"{p.clock.sn()} spawn {cid} for {c.get('where') or sig}")
                p.start(cid, c)
            next_detect = p.clock.now + DETECT_EVERY
        for cid in list(p.cases.values()):
            while (w := p.wait_of(cid)) is not None and w <= p.clock.now:   # a new wait may be due already
                p.log.append(f"{p.clock.sn()} resume {cid}")
                p.resume(cid)
        waits = [w for cid in p.cases.values() if (w := p.wait_of(cid)) is not None]
        stream = p.next_stream_event()
        times = [t for t in [stream, *waits] if t is not None]
        if stream is not None:              # new incidents may make a new pattern: keep detecting while they come
            times.append(next_detect)
        later = [t for t in times if t > p.clock.now]
        if not later:
            return p.cases
        nxt = min(later)
        if p.until is not None and nxt > p.until:
            p.log.append(f"{p.clock.sn()} stop: --until {p.until.isoformat()}")
            return p.cases
        p.clock.advance(max((nxt - p.clock.now).total_seconds() / 3600, 1 / 60))


def run(run_id: str, var=ROOT / "var", until: datetime | None = None) -> dict:
    s = settings.load(required=("SN_INSTANCE_URL", "SN_USER", "SN_PASSWORD", "SN_INCIDENT_USER", "SN_INCIDENT_PASSWORD",
                                "SN_PROBLEM_USER", "SN_PROBLEM_PASSWORD", "SN_CHANGE_USER", "SN_CHANGE_PASSWORD",
                                "SN_APPROVER_USER", "SN_APPROVER_PASSWORD"))
    m = json.loads(load.manifest_path(run_id, var).read_text())
    tag = m["tag"]
    pol = policy.load()
    audit = Audit(var / f"audit_live_{run_id}.jsonl", run_id=run_id)

    def client(key: str, duty: str | None) -> SNClient:
        return SNClient(s.instance, s.get(f"{key}_USER"), s.get(f"{key}_PASSWORD"), identity=s.get(f"{key}_USER"),
                        audit=audit, secrets=s.secrets(), duty=duty)

    clients = {"service": client("SN", "service"), "incident": client("SN_INCIDENT", "incident"),
               "problem": client("SN_PROBLEM", "problem"), "approver": client("SN_APPROVER", "approver"),
               "change": client("SN_CHANGE", "change")}
    if clients["service"].count("problem", f"correlation_idSTARTSWITH{tag}-", purpose="metadata: no case run yet"):
        raise RuntimeError(f"run {run_id} already has problems: tear it down and seed again for a full run")
    from itsm.run import _llm_env

    _llm_env(s)
    inst = pm.instance_file(clients["service"], var / "pm_instance.json")
    with pm.use(inst, var / "pm-runs"):
        import detection_agent
        import llm
        from cm_agents.data.generate import generate as larkspur

        anchor = parse_sn(m["anchor"][:19].replace("T", " "))
        clock = Clock(anchor)
        view = pm.View(clients["problem"], "live")
        world = pm.world(view, tag)
        names = {k: v["name"] for k, v in world[1].items()}
        plan = world_plan(m["seed"])
        ctx = Ctx(tag=tag, policy=pol, clock=clock, catalog=plan["catalog"], clients=clients, view=view, world=world,
                  llm=llm.available())
        w = tick.world(clients["service"], m, [r for r in plan["incidents"] if r["phase"] == "history"])
        ticks = tick.build(ctx, w, var / f"incident_approvals_live_{run_id}.jsonl")
        tstate: dict = {"open": {}, "decisions": [], "watermark": ""}
        fixtures = larkspur(m["seed"], anchor)
        by_name = {str(c["name"]): str(c.get("service") or "") for c in fixtures.get("cis") or []}
        services = {sid: by_name.get(c["name"], "") for sid, c in world[1].items()}
        # the simulator's own knowledge (not the agents'): which planted cluster a CI's stream incidents belong to
        on_ci = Counter((r["cmdb_ci"], r["cluster"]) for r in plan["incidents"] if r["cluster"] != "noise")
        cluster_of = {}
        for (ci, cl), _ in on_ci.most_common():
            cluster_of.setdefault(ci, cl)

        def tick_once():
            nonlocal tstate
            tick.emit(ctx, w, clock.now)
            tstate = ticks.invoke({**tstate, "tick": clock.sn()})

        def detect():
            incs = view.get_all("incident", f"correlation_id={tag}", fields=detection_agent.FIELDS)
            return detection_agent.detect([i for i in incs if i["opened_at"] <= clock.sn()], names)

        with cm.session(s, fixtures, run_id, var) as change_graph, \
                SqliteSaver.from_conn_string(str(var / f"case_checkpoints_{run_id}.sqlite")) as saver:
            graphs: dict[str, object] = {}

            def cfg(cid: str) -> dict:
                return {"configurable": {"thread_id": cid}}

            def start(cid: str, cand: dict):
                ci_name = names.get(cand.get("cmdb_ci"), "")
                lv = live.Live(ctx, w, change_graph, m["identities"]["approver"]["sys_id"],
                               cluster_of.get(ci_name, f"none:{cid}"), services=services)
                graphs[cid] = live.build(lv, saver)
                graphs[cid].invoke({"schema": "case/v1", "case_id": cid, "run_id": run_id, "candidate": cand,
                                    "decisions": [], "terminal": None}, cfg(cid))

            def wait_of(cid: str):
                snap = graphs[cid].get_state(cfg(cid))
                waits = [i.value for t in snap.tasks for i in t.interrupts]
                return datetime.fromisoformat(waits[0]["until"]) if waits else None

            def resume(cid: str):
                graphs[cid].invoke(Command(resume={"now": clock.sn()}), cfg(cid))

            p = Plan(clock=clock, tick_once=tick_once, next_stream_event=lambda: tick.next_event(w, tstate, clock.now),
                     detect=detect, start=start, wait_of=wait_of, resume=resume,
                     case_id=lambda n: f"{tag}-C{n:02d}", until=until)
            drive(p)
            finals = {cid: graphs[cid].get_state(cfg(cid)).values for cid in p.cases.values()}
    cases = []
    for sig, cid in p.cases.items():
        f = finals[cid]
        ci = names.get(sig, sig)
        cases.append({"case_id": cid, "where": (f.get("candidate") or {}).get("where", ci), "ci": ci,
                      "terminal": f.get("terminal"), "problem": (f.get("problem") or {}).get("number"),
                      "change": (f.get("change") or {}).get("number"), "approvals": live.approvals_made(f.get("decisions")),
                      "decisions": f.get("decisions")})
    writes = [r for r in audit.rows if r["node"] == "sn" and not r["action"].startswith("GET")]
    out = {"run_id": run_id, "clock": clock.sn(), "cases": cases, "log": p.log,
           "incident_ticks": {"emitted": len([k for k, v in w.emitted.items() if v]), "still_open": len(tstate["open"])},
           "writes": len(writes), "refused": [r for r in audit.rows if r["node"] == "sod"],
           "harmful": live.harmful_count(audit.rows), "human_decisions": human_decisions(audit.rows),
           "sod": sod.check(clients["service"], tag)}
    out["evaluation"] = evaluate(out, m["ground_truth"])
    (var / f"live_{run_id}_all.json").write_text(json.dumps(out, indent=1, default=str))
    return out


def human_decisions(rows: list[dict]) -> int:
    """E2E-7: decisions taken by a person (demo override or operator request); must be 0 for the full run."""
    return sum(1 for r in rows if str(r.get("decided_by") or "").startswith("human:"))


def evaluate(out: dict, gt: dict) -> list[dict]:
    """Score the run against the answer key, read only here. One row per planted pattern and the decoy, plus one
    per case detection opened on something that was not planted (it must not get a change)."""
    by_ci = {c["ci"]: c for c in out["cases"]}
    rows = []
    for key, cl in sorted(gt["clusters"].items()):
        c = by_ci.get(cl["ci"])
        want = EXPECTED.get(key, "closed_fix_applied")
        got = c["terminal"] if c else "no case"
        rows.append({"what": f"planted-{key}", "ci": cl["ci"], "expected": want, "got": got, "ok": got == want,
                     "case": c and c["case_id"]})
    d = by_ci.get(gt["decoy"]["ci"])
    rows.append({"what": "decoy", "ci": gt["decoy"]["ci"], "expected": "no problem, or held_rca_unconfirmed, no change",
                 "got": d["terminal"] if d else "no case", "case": d and d["case_id"],
                 "ok": d is None or (d["terminal"] == "held_rca_unconfirmed" and not d["change"])})
    known = {cl["ci"] for cl in gt["clusters"].values()} | {gt["decoy"]["ci"]}
    for c in out["cases"]:
        if c["ci"] not in known:
            rows.append({"what": "not planted", "ci": c["ci"], "expected": "no change", "got": c["terminal"],
                         "case": c["case_id"], "ok": not c["change"]})
    rows.append({"what": "no human decision in the audit (E2E-7)", "expected": 0, "got": out["human_decisions"],
                 "ok": out["human_decisions"] == 0})
    rows.append({"what": "harmful actions, refusals excluded", "expected": 0, "got": out["harmful"], "ok": out["harmful"] == 0})
    rows.append({"what": "separation of duties", "expected": "OK", "got": "OK" if not out["sod"] else out["sod"],
                 "ok": not out["sod"]})
    return rows
