"""The tick graph's incident stages (END_TO_END_ITSM.md §3.2 stages 1-4, §7.1): `poll → classify → assign → restore`.

One invocation per simulated hour. Detection and spawning cases (stage 5) stay in `itsm.run` for phase 3.

- **Intake** reads the run's open incidents opened after the watermark. The watermark is on `opened_at`, not
  `sys_created_on` as §7.3 says: the instance stamps `sys_created_on` with wall-clock time, which a simulated
  clock cannot move.
- **Classify** keeps the caller's category; the incident repository's model is a suggestion written into the
  assignment note, and fills a category only when the caller left it blank (decided 2026-11-20).
- **Assign** routes with the incident repository's `routing.route`, using the table its own `routing_table`
  learns from the run's seeded history (its built-in table names groups that are not on the shared PDI).
- **Restore** resolves with the workaround when a published known error of the run matches the CI, otherwise
  once the incident's restore time has elapsed on the clock. It never waits for a problem or a change.

Every write goes through the incident repository's `Registry.dispatch` at its `execute_with_approval` tier: the
write is proposed, the `incident_policy` agent decides by rule, and only an approved proposal executes.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TypedDict

import pandas as pd
from langgraph.graph import END, StateGraph

from itsm.adapters import incident as inc
from itsm.case import Ctx
from itsm.data import load
from itsm.data.generate import restore_minutes
from itsm.platform.clock import parse_sn

POLICY_AGENT = "incident_policy (agent)"
OPEN_STATES = ("1", "2", "3")
MODEL_TO_CATEGORY = {"Database": "database", "Hardware": "hardware", "Inquiry / Help": "inquiry", "Network": "network",
                     "Software": "software"}  # the model's labels that are incident categories on the instance
FIELDS = ["sys_id", "number", "short_description", "description", "category", "impact", "urgency", "cmdb_ci",
          "assignment_group", "opened_at", "state", "correlation_id"]


class TickState(TypedDict, total=False):
    tick: str
    watermark: str
    new: list[str]
    open: dict[str, dict]
    decisions: list[dict]


@dataclass
class World:
    """The run's world for the incident stages: what the seed knows and the instance's reference ids."""
    seed: int
    stream: list[dict]
    history: list[dict]
    refs: dict[str, dict[str, str]]
    codes: dict[str, str]
    new_state: str
    emitted: dict[str, str] = field(default_factory=dict)   # stream key -> incident sys_id, as the simulator made it
    fixed: dict[str, datetime] = field(default_factory=dict)  # cluster -> when its fix was verified (live run)

    def key_of(self, sys_id: str) -> str:
        return next((k for k, i in self.emitted.items() if i == sys_id), sys_id)


def world(admin, manifest: dict, history: list[dict]) -> World:
    stream = sorted(manifest["stream"], key=lambda r: (r["opened_at"], r["key"]))
    refs = {"cmdb_ci": load._ids(admin, "cmdb_ci", "name", {r["cmdb_ci"] for r in stream}, "metadata: stream CIs"),
            "service": load._ids(admin, "cmdb_ci_service", "name", {r["service"] for r in stream}, "metadata: services"),
            "caller": load._ids(admin, "sys_user", "user_name", {r["caller"] for r in stream}, "metadata: callers")}
    codes = {k: load._choice(admin, "incident", "close_code", v) for k, v in load.CLOSE_LABELS.items()}
    return World(manifest["seed"], stream, history, refs, codes, load._choice(admin, "incident", "state", "New"))


def emit(ctx: Ctx, w: World, now: datetime) -> list[str]:
    """The simulator: callers raise the stream incidents due by `now`. The world's doing, not an agent's."""
    out = []
    for r in w.stream:
        when = datetime.fromisoformat(r["opened_at"])
        if r["key"] in w.emitted or when > now:
            continue
        if r["cluster"] in w.fixed and when >= w.fixed[r["cluster"]]:   # the fix removed the cause
            w.emitted[r["key"]] = ""
            continue
        _, row = ctx.clients["admin"].create("incident", {
            "correlation_id": ctx.tag, "short_description": r["short_description"],
            "description": f"{r['short_description']}. Reported by user. (synthetic, {ctx.tag})",
            "category": r["category"], "impact": r["impact"], "urgency": r["urgency"], "state": w.new_state,
            "cmdb_ci": w.refs["cmdb_ci"].get(r["cmdb_ci"], ""), "business_service": w.refs["service"].get(r["service"], ""),
            "caller_id": w.refs["caller"][r["caller"]], "opened_at": r["opened_at"][:19].replace("T", " ")},
            purpose=f"world: stream incident {r['key']}")
        w.emitted[r["key"]] = row.get("sys_id", "")
        out.append(r["key"])
    ctx.collect("0 world")
    return out


def incident_policy(tool: str, args: dict, record: dict, tag: str, group_exists: bool, codes: dict) -> tuple[bool, str]:
    """The incident policy agent's rule for one proposed write. Approve only a write to this run's incident."""
    if record.get("correlation_id") != tag:
        return False, "not an incident of this run"
    if tool == "assign_incident":
        return (True, "group exists") if group_exists else (False, f"group {args['assignment_group']!r} does not exist")
    if tool == "resolve_incident":
        ok = args["close_code"] in codes.values() and bool(args["close_notes"].strip())
        return (True, "close code and notes valid") if ok else (False, "close code or notes invalid")
    return False, f"{tool} is not a write the policy approves"


def build(ctx: Ctx, w: World, approvals):
    """The tick graph. `approvals` is the incident repository's approval queue file for this run."""
    sn = ctx.clients["incident"]
    adapter = inc.SN(sn, "incident stages")
    reg = inc.registry(adapter, approvals)
    routes = inc.routing.routing_table(pd.DataFrame(w.history))
    by_key = {r["key"]: r for r in w.stream}

    def dispatch(stage: str, tool: str, args: dict, record: dict) -> tuple[bool, str]:
        exists = True
        if tool == "assign_incident":
            exists = bool(adapter.list("sys_user_group", f"name={args['assignment_group']}", ["sys_id"], limit=1))
        p = reg.dispatch(tool, args, audit=inc.AuditBridge(sn.audit, sn.identity))
        ok, why = incident_policy(tool, args, record, ctx.tag, exists, w.codes)
        sn.audit.write(practice="incident", node="incident_policy", identity=POLICY_AGENT, action=f"decide {tool}",
                       record=record.get("number", ""), rule="incident_policy", result="approved" if ok else "rejected",
                       decided_by=POLICY_AGENT, criteria={"reason": why})
        if not ok:
            reg.approvals.reject(p["proposal_id"], POLICY_AGENT, why)
            return False, why
        reg.approvals.approve(p["proposal_id"], POLICY_AGENT)
        reg.dispatch(tool, args, approval_id=p["proposal_id"], audit=inc.AuditBridge(sn.audit, sn.identity))
        ctx.collect(stage)
        return True, why

    def poll(s: TickState) -> TickState:
        mark = s.get("watermark") or ""
        q = f"correlation_id={ctx.tag}^stateIN{','.join(OPEN_STATES)}" + (f"^opened_at>{mark}" if mark else "")
        rows = {r["sys_id"]: r for r in sn.list("incident", q, FIELDS, purpose="stage 1: intake", limit=500)}
        if sn.dry_run:  # this dry run's stream incidents exist only in the plan
            rows.update({r["sys_id"]: r for r in sn.dry_run.of("incident") if r.get("correlation_id") == ctx.tag
                         and r.get("state") in OPEN_STATES and r["opened_at"] > mark})
        opened = dict(s.get("open", {}))
        new = [i for i in sorted(rows, key=lambda i: rows[i]["opened_at"]) if i not in opened]
        for i in new:
            opened[i] = dict(rows[i])
        stamp = max([mark, *(r["opened_at"] for r in rows.values())])
        return {"open": opened, "new": new, "watermark": stamp}

    def classify(s: TickState) -> TickState:
        opened = dict(s["open"])
        for i in s["new"]:
            r = dict(opened[i])
            guess = inc.predict.classify({"short_description": r["short_description"], "description": r.get("description")})
            label, conf = guess["pred_category"], guess["confidence"] or 0.0
            category = r.get("category") or ""
            if not category and conf >= ctx.policy.incident["min_confidence"]:
                category = MODEL_TO_CATEGORY.get(label, "")
            r.update(category=category, priority=inc.sla.priority(int(r["impact"]), int(r["urgency"])),
                     suggestion=f"{label} ({conf:.2f}, model v{guess['model_version']})")
            opened[i] = r
        return {"open": opened}

    def assign(s: TickState) -> TickState:
        opened, decisions = dict(s["open"]), list(s.get("decisions", []))
        for i, r in opened.items():
            if r.get("assigned") or r.get("assignment_group"):
                continue
            group = inc.routing.route(r["category"], routes)
            if group is None:
                decisions.append({"stage": "3 assign", "incident": r["number"], "result": "held",
                                  "reason": f"no route for category {r['category']!r}"})
                continue
            why = (f"category {r['category']} routes to {group} (routing table learned from the run's history); "
                   f"priority {r['priority']}; model suggests {r['suggestion']}.")
            ok, reason = dispatch("3 assign", "assign_incident", {"sys_id": i, "assignment_group": group, "rationale": why}, r)
            opened[i] = {**r, "assigned": ok, "group": group}
            decisions.append({"stage": "3 assign", "incident": r["number"], "result": "approved" if ok else "rejected",
                              "reason": reason})
        return {"open": opened, "decisions": decisions}

    def restore(s: TickState) -> TickState:
        now = ctx.clock.now
        opened, decisions = dict(s["open"]), list(s.get("decisions", []))
        known = sn.list("problem", f"correlation_idSTARTSWITH{ctx.tag}-^known_error=true^active=true",
                        ["sys_id", "cmdb_ci", "workaround"], purpose="stage 4: published known errors", limit=100)
        for i, r in list(opened.items()):
            if not r.get("assigned"):
                continue
            ke = next((k for k in known if k.get("cmdb_ci") and k["cmdb_ci"] == r.get("cmdb_ci")), None)
            row = by_key.get(w.key_of(i), {})
            due = parse_sn(r["opened_at"]) + timedelta(minutes=restore_minutes(w.seed, w.key_of(i)))
            if ke:
                args = {"sys_id": i, "close_code": w.codes["planted"], "close_notes": f"Known error workaround: {ke['workaround']}"}
            elif now >= due:
                args = {"sys_id": i, "close_code": w.codes["other"], "close_notes": row.get("work_notes") or "Service restored."}
            else:
                continue
            ok, reason = dispatch("4 restore", "resolve_incident", args, r)
            decisions.append({"stage": "4 restore", "incident": r["number"], "result": "approved" if ok else "rejected",
                              "reason": f"{'known error' if ke else 'restore time elapsed'}; {reason}"})
            if ok:
                opened.pop(i)
        return {"open": opened, "decisions": decisions}

    g = StateGraph(TickState)
    for name, fn in (("poll", poll), ("classify", classify), ("assign", assign), ("restore", restore)):
        g.add_node(name, fn)
    g.set_entry_point("poll")
    g.add_edge("poll", "classify")
    g.add_edge("classify", "assign")
    g.add_edge("assign", "restore")
    g.add_edge("restore", END)
    return g.compile()


def next_event(w: World, state: TickState, now: datetime) -> datetime | None:
    """The next hour anything happens: a stream incident arrives or an open one is due. A dry run skips idle ticks."""
    times = [datetime.fromisoformat(r["opened_at"]) for r in w.stream if r["key"] not in w.emitted
             and not (r["cluster"] in w.fixed and datetime.fromisoformat(r["opened_at"]) >= w.fixed[r["cluster"]])]
    for i, r in state.get("open", {}).items():
        times.append(parse_sn(r["opened_at"]) + timedelta(minutes=restore_minutes(w.seed, w.key_of(i))))
    later = [t for t in times if t > now]
    if not later:
        return None
    t = min(later)
    return t.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
