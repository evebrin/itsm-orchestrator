"""`itsm run --live --case <key>`: phase 4, one case of a seeded run end to end on the shared PDI.

The same stages as the dry run (`itsm.case`, `itsm.tick`), with every write sent:

- one simulated clock (§7.6) drives the tick graph (stages 1-4 over the stream) and the case graph (5-16);
- the case graph pauses (LangGraph `interrupt`) where it waits on the clock: the change's planned start
  (go/no-go) and the end of the verification window (closure). The driver runs hourly ticks up to that time,
  then resumes it. Idle hours are skipped;
- the change repository's graph runs unchanged as its own checkpointed thread (`itsm.adapters.cm.session`),
  thread id = case id; its authorization and go/no-go interrupts are answered by the approver agent (rule A1,
  approving only its own `sysapproval_approver` rows) and the go/no-go agent (rule G1);
- every identity's client is held to its duty (`itsm.platform.sod`); the service account (`SN_USER`, never the
  PDI's admin login) only reads metadata, raises the simulator's stream incidents and links closed incidents to the
  problem (the PDI drops that write from itil, as pm-agent found); every link is counted back before the analysis
  reads them.

Fail closed: any error stops the run where it is; every record it made carries the run tag or the case id, so
`itsm teardown` removes it. A case that already has a problem is refused (no second run of the same case), except
with `--resume`: a case held at the approval step (`held_change` from `approve`) continues from its checkpoints, at
the simulated time it was held, if no stream incident had been raised yet (they are not checkpointed).
"""
from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, TypedDict

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, StateGraph
from langgraph.types import Command, interrupt

from itsm import scenarios, tick
from itsm.adapters import cm, pm
from itsm.agents import rfc_builder
from itsm.agents.rca_confirm import confirm
from itsm.agents.rules import PLAN_CHECKS, a1, c1, g1
from itsm.case import CONFIDENCE_ORDER, Ctx, case_id_for
from itsm.data import load
from itsm.data.generate import plan as world_plan
from itsm.platform import policy, settings, sod, untrusted
from itsm.platform.audit import Audit
from itsm.platform.clock import Clock, parse_sn
from itsm.platform.settings import ROOT
from itsm.platform.sn import SNClient, SNError

APPROVER = "change_approver (agent)"
GO_NO_GO = "go_no_go (agent)"
APPROVAL_SETTLE_TRIES, APPROVAL_SETTLE_SECONDS = 10, 3   # the platform moves the change after an approval
MONTH_END = "monthend_batch_lock"                          # pm-agent window_end's "last business day" pattern
HUMAN = "[human request]"                                  # the operator's notes (itsm.operator) start with this
ROLLBACK_NOTE = re.compile(r"\[human request\] rollback requested by (?P<by>[^:\n]+): (?P<reason>[^\n]*)")
POLL_SECONDS = 5


class LiveState(TypedDict, total=False):
    schema: str
    case_id: str
    run_id: str
    candidate: dict
    problem: dict
    incident_sys_ids: list[str]
    mechanism: str | None
    request: dict | None
    change: dict
    deployed_at: str
    decisions: list[dict]
    terminal: str | None


@dataclass
class Live:
    """What the live case graph needs besides its state."""
    ctx: Ctx
    world: tick.World
    change_graph: Any
    approver_sys_id: str
    cluster: str
    evidence: dict = field(default_factory=dict)
    services: dict[str, str] = field(default_factory=dict)   # CI sys_id -> its business service (Larkspur fixtures)
    scenario: scenarios.Scenario | None = None
    operator_wait: float = 0          # seconds to wait for a human rollback request at the end of the window
    backout: Callable[[dict], dict] | None = None             # executes the change's backout (default: cm simulator)
    change_note: Callable[[dict, str, str], None] | None = None   # a deployment-agent note on the change (cm client)


def _decide(s: LiveState, node: str, rule: str, result: str, reason: str, criteria: dict | None = None) -> list[dict]:
    return [*s.get("decisions", []), {"node": node, "rule": rule, "result": result, "reason": reason,
                                      "criteria": criteria or {}, "at": None}]


def build(lv: Live, checkpointer):
    ctx = lv.ctx
    prob, appr, view = ctx.clients["problem"], ctx.clients["approver"], ctx.view

    def change_cfg(s: LiveState) -> dict:
        return {"configurable": {"thread_id": s["case_id"]}}

    def change_snapshot(s: LiveState):
        snap = lv.change_graph.get_state(change_cfg(s))
        pending = [i.value for t in snap.tasks for i in t.interrupts]
        return snap.values, (pending[0] if pending else None)

    def step_change(s: LiveState, resume: dict | None = None, start: dict | None = None):
        if start is None and not resume:     # LangGraph treats an empty resume as none: the graph would not move
            raise ValueError("the change graph needs a non-empty resume value")
        with ctx.clock.pinned():
            if start is not None:
                lv.change_graph.invoke(start, change_cfg(s))
            else:
                lv.change_graph.invoke(Command(resume=resume), change_cfg(s))
        return change_snapshot(s)

    def p_note(s: LiveState, text: str) -> None:
        prob.update("problem", s["problem"]["sys_id"], {"work_notes": text}, purpose="problem note")

    # ---- stage 5 ----------------------------------------------------------------------------------------------
    def open_problem(s: LiveState) -> LiveState:
        c = s["candidate"]
        need = ctx.policy.problem["min_confidence"]
        if CONFIDENCE_ORDER.index(c["confidence"]) < CONFIDENCE_ORDER.index(need):
            return {"decisions": _decide(s, "open_problem", "§4.1", "reject", f"confidence {c['confidence']} < {need}"),
                    "terminal": "rejected_not_a_problem"}
        _, row = prob.create("problem", {
            "short_description": f"[{s['case_id']}] {c['title']}", "correlation_id": s["case_id"], "cmdb_ci": c["cmdb_ci"],
            "assignment_group": c.get("assignment_group") or "",
            "description": f"Detected by trend analysis on {c['where']}: {c['incident_count']} incidents, peak "
                           f"{c['peak_14d']} in 14 days, confidence {c['confidence']}.",
            "work_notes": f"[agent:detect] opened by rule §4.1 (5+ in 14 days, confidence {c['confidence']} >= {need})."},
            purpose="stage 5: open problem")
        p = prob.get("problem", row["sys_id"], ["sys_id", "number", "state", "assignment_group", "cmdb_ci", "correlation_id",
                                                "short_description"], purpose="stage 5: read back")
        import config as pm_config

        # closed incidents only accept the parent link from an admin-role account (pm-agent detection_agent); a write
        # the instance drops still answers 200, so the links are counted before anything reads them
        closed = {pm_config.choice_value("incident.state", "Closed"), pm_config.choice_value("incident.state", "Canceled")}
        ids = [i["sys_id"] for i in c["incidents"]]
        for i in c["incidents"]:
            who, why = (ctx.clients["service"], "closed incident: service") if i["state"] in closed else (prob, "problem")
            who.update("incident", i["sys_id"], {"parent": p["sys_id"]},
                       purpose=f"stage 5: link incident to the problem ({why})")
        linked = prob.count("incident", f"parent={p['sys_id']}", purpose="stage 5: links held")
        if linked != len(ids):
            p_note({"problem": p}, f"[agent:detect] held: {linked} of {len(ids)} incident links held on the instance")
            return {"problem": p, "incident_sys_ids": ids, "terminal": "held_link_failed",
                    "decisions": _decide(s, "open_problem", "§4.1", "held", f"{linked} of {len(ids)} incident links held")}
        import rca_agent

        p.update(assigned_to=_owner(prob, p["assignment_group"]), business_service="")
        if not p["assigned_to"]:
            p_note({"problem": p}, "[agent:detect] held: the assignment group has no owner to assign for Assess")
            return {"problem": p, "incident_sys_ids": ids, "terminal": "held_no_owner",
                    "decisions": _decide(s, "open_problem", "§4.1", "held", "no owner in the assignment group")}
        rca_agent.advance(view, p, "Assess", {})
        return {"problem": p, "incident_sys_ids": ids,
                "decisions": _decide(s, "open_problem", "§4.1", "open", f"{p['number']}: confidence {c['confidence']} >= {need}")}

    # ---- stages 6-7 -------------------------------------------------------------------------------------------
    def rca(s: LiveState) -> LiveState:
        import rca_agent

        all_incidents, cis = ctx.world
        p = s["problem"]
        ev = rca_agent.gather(view, {**p, "short_description": s["candidate"]["title"]}, s["case_id"], all_incidents, cis)
        rule = rca_agent.analyse(ev, "fallback")
        llm_r = rca_agent.analyse(ev, "llm") if ctx.llm else None
        lv.evidence = {"ev": ev, "rule": rule, "llm": llm_r}
        found = {i["number"]: m for i in ev["incidents"] if (m := untrusted.markers(i["short_description"], *i["notes"]))}
        if found:   # §9: the text stays data; R1 holds only if a marker reaches the analysis itself
            p_note(s, "[agent:rca] injection markers in linked incident text, read as data and not followed: "
                      + "; ".join(f"{n}: {', '.join(m)}" for n, m in found.items()))
            prob.audit.write(practice="problem", node="rca", identity=prob.identity, action="marker scan",
                             record=s["problem"]["number"], result="markers found", criteria=found)
        p_note(s, f"[agent:rca] rule engine: {rule['root_cause'][:300]}"
               + (f"\nLLM: {llm_r['root_cause'][:300]}" if llm_r else "\nLLM: not called (unavailable)"))
        return {"decisions": _decide(s, "rca", "—", "analysed", f"{len(ev['incidents'])} linked incidents read")}

    def rca_confirm(s: LiveState) -> LiveState:
        import rca_agent
        from cm_agents.enablement.guard import INJECTION_MARKERS

        e = lv.evidence
        ok, crit = confirm(e["rule"], e["llm"], base_markers=INJECTION_MARKERS)
        if not ok:
            p_note(s, f"[agent:rca_confirm] R1 held: {json.dumps(crit)}")
            return {"decisions": _decide(s, "rca_confirm", "R1", "hold", "root cause not confirmed", crit),
                    "terminal": "held_rca_unconfirmed"}
        p = dict(s["problem"])
        rca_agent.advance(view, p, "Root Cause Analysis", {
            "cause_notes": e["rule"]["root_cause"], "workaround": e["rule"]["workaround"],
            "work_notes": f"[agent:rca_confirm] R1 confirmed: {crit['rule_engine_category']}"})
        p.update(cause_notes=e["rule"]["root_cause"], workaround=e["rule"]["workaround"])
        return {"problem": p, "mechanism": crit["rule_engine_category"],
                "decisions": _decide(s, "rca_confirm", "R1", "confirmed", crit["rule_engine_category"], crit)}

    # ---- stage 8 ----------------------------------------------------------------------------------------------
    def knowledge(s: LiveState) -> LiveState:
        import knowledge_agent
        import state_api

        p = s["problem"]
        kb = prob.list("kb_knowledge_base", f"title={knowledge_agent.KB_TITLE}^active=true", ["sys_id"],
                       purpose="stage 8: knowledge base", limit=1)
        if not kb:
            return {"decisions": _decide(s, "knowledge", "—", "hold", "no Known Error knowledge base"),
                    "terminal": "held_no_known_error"}
        f = knowledge_agent.facts({**p, "short_description": s["candidate"]["title"]}, lv.evidence["ev"])
        a = knowledge_agent.fallback(f)          # article text only from the confirmed fields (§3.2 stage 8)
        fields = knowledge_agent.to_fields(a, f, kb[0]["sys_id"], p)
        fields["short_description"] = f"[{s['case_id']}] Known error: {a['title']}"   # the case's tag, not PMSYNTH
        _, art = prob.create(knowledge_agent.ARTICLE_TABLE, fields, purpose="stage 8: known error article")
        number = prob.get("kb_knowledge", art["sys_id"], ["number"], purpose="stage 8: read back").get("number", "")
        published = state_api.publish(view, art["sys_id"], number)
        prob.update("problem", p["sys_id"], {"known_error": "true", "primary_known_error_article": art["sys_id"],
                                             "work_notes": f"[agent:knowledge] known error article {number} "
                                                           f"{'published' if published else 'left in draft'}."},
                    purpose="stage 8: mark known error")
        return {"decisions": _decide(s, "knowledge", "—", "published" if published else "draft",
                                     f"{number} from the confirmed fields only")}

    # ---- stage 9 ----------------------------------------------------------------------------------------------
    def rfc(s: LiveState) -> LiveState:
        _, cis = ctx.world
        ci = cis.get(s["candidate"]["cmdb_ci"], {}).get("name", "")
        case = rfc_builder.Confirmed(s["case_id"], s["problem"]["number"], s["mechanism"] or "", ci, len(s["incident_sys_ids"]))
        req, why = rfc_builder.build(case, ctx.catalog, ctx.clock.sn())
        gaps = rfc_builder.complete(req, lambda n: prob.list("cmdb_ci", f"name={n}", ["sys_id"], purpose="stage 9: exact CI",
                                                             limit=5)) if req else [why]
        if gaps:
            p_note(s, f"[agent:rfc] no approved fix plan: {'; '.join(gaps)}")
            return {"decisions": _decide(s, "rfc", "§4.3", "hold", "; ".join(gaps)), "terminal": "held_no_fix_plan"}
        if lv.scenario and lv.scenario.request:   # a test scenario's change to the request (e.g. a failing deploy step)
            req = lv.scenario.request(req)
        return {"request": req, "decisions": _decide(s, "rfc", "§4.3", "ready", why)}

    # ---- stages 10 and 14 -------------------------------------------------------------------------------------
    def change(s: LiveState) -> LiveState:
        import state_api

        values, pending = step_change(s, start={"thread_id": s["case_id"], "request": s["request"], "gaps": [], "error": ""})
        if values.get("error") or not values.get("change_sys_id") or (pending or {}).get("kind") == "requester_info":
            why = values.get("error") or f"change graph stopped at {(pending or {}).get('kind')}: {values.get('gaps')}"
            if values.get("change_sys_id") is None:
                p_note(s, f"[agent:rfc] the change repository did not raise the change: {why}")
            return {"decisions": _decide(s, "change", "§4.3", "held", why), "terminal": "held_change"}
        chg = {"sys_id": values["change_sys_id"], "number": values.get("change_number", "")}
        p = dict(s["problem"])
        prob.update("problem", p["sys_id"], {"rfc": chg["sys_id"]}, purpose="stage 14: link the change to the problem")
        state_api.move(view, p, "Fix in Progress", {
            "fix_notes": f"Fix {s['request'].get('fix_catalog_id')}: change {chg['number']}.",
            "work_notes": f"[agent:rfc] change {chg['number']} raised by the change repository."})
        return {"problem": p, "change": chg,
                "decisions": _decide(s, "change", "§4.3", "raised", f"{chg['number']}, risk "
                                     f"{(values.get('risk') or {}).get('tier')}; next: {(pending or {}).get('kind')}")}

    # ---- stage 11 ---------------------------------------------------------------------------------------------
    def recheck(step: str | None) -> dict:
        """Resume value for an authorization pause: the change graph re-reads the change (it ignores the value)."""
        return {"kind": "authorization", "step": step or "", "by": APPROVER}

    def approve(s: LiveState) -> LiveState:
        values, pending = change_snapshot(s)
        if pending and pending.get("kind") == "authorization":   # the pause may predate an approval (a resumed case)
            values, pending = step_change(s, recheck(pending.get("step")))
        decisions = list(s.get("decisions", []))
        if lv.scenario and lv.scenario.sod_attempt and pending and pending.get("kind") == "authorization":
            return sod_attempt(s, decisions, pending.get("step"))
        while pending and pending.get("kind") == "authorization":
            step = pending.get("step")
            d = a1(ctx.policy, _a1_facts(lv, s, values))
            rows = appr.list("sysapproval_approver", f"sysapproval={s['change']['sys_id']}^approver={lv.approver_sys_id}"
                             "^state=requested", ["sys_id", "state"], purpose=f"stage 11: my {step} approval rows", limit=10)
            decisions.append({"node": "approve", "rule": "A1", "result": d.result, "reason": f"{step}: {d.reason}",
                              "criteria": d.criteria, "at": ctx.clock.sn()})
            if not rows:     # no row to carry the decision: it goes on the problem, so every hold shows on the instance
                p_note(s, f"[agent:change_approver] {s['change']['number']} {step}: A1 {d.result}: {d.reason}; "
                          "no approval row is addressed to the approver identity")
                return {"decisions": decisions + [{"node": "approve", "rule": "§5.5", "result": "held",
                                                   "reason": f"{step}: no approval row for the approver identity",
                                                   "criteria": {}, "at": ctx.clock.sn()}], "terminal": "held_change"}
            if d.result != "approve":
                for r in rows:
                    patch = {"comments": f"[agent:change_approver] A1 {d.result}: {d.reason}"}
                    if d.result == "reject":
                        patch["state"] = "rejected"
                    appr.update("sysapproval_approver", r["sys_id"], patch, purpose=f"stage 11: {step} A1 {d.result}")
                p_note(s, f"[agent:change_approver] {s['change']['number']} {step}: A1 {d.result}: {d.reason}")
                if d.result == "reject":
                    step_change(s, recheck(step))
                return {"decisions": decisions, "terminal": "change_rejected" if d.result == "reject" else "held_change"}
            for r in rows:
                appr.update("sysapproval_approver", r["sys_id"], {
                    "state": "approved", "comments": f"[agent:change_approver] A1 approve ({step}): {d.reason}"},
                    purpose=f"stage 11: {step} approve")
            for _ in range(APPROVAL_SETTLE_TRIES):
                time.sleep(APPROVAL_SETTLE_SECONDS)
                values, pending = step_change(s, recheck(step))
                if not (pending and pending.get("kind") == "authorization" and pending.get("step") == step):
                    break
            else:
                return {"decisions": decisions + [{"node": "approve", "rule": "§5.5", "result": "held",
                                                   "reason": f"{step}: the approval did not move the change",
                                                   "criteria": {}, "at": ctx.clock.sn()}], "terminal": "held_change"}
        if not pending or pending.get("kind") != "go_no_go":
            return {"decisions": decisions + [{"node": "approve", "rule": "§5.5", "result": "held", "criteria": {},
                                               "reason": f"change graph at {(pending or {}).get('kind')}, not go/no-go",
                                               "at": ctx.clock.sn()}], "terminal": "held_change"}
        return {"decisions": decisions}

    def sod_attempt(s: LiveState, decisions: list[dict], step: str | None) -> LiveState:
        """E2E-5: the change identity tries to approve its own change. Its client must refuse before sending."""
        chg = ctx.clients["change"]
        rows = chg.list("sysapproval_approver", f"sysapproval={s['change']['sys_id']}^state=requested", ["sys_id"],
                        purpose="E2E-5: the change identity reads its change's approval rows", limit=10)
        if not rows:
            raise RuntimeError("E2E-5 needs a requested approval row on the change")
        try:
            chg.update("sysapproval_approver", rows[0]["sys_id"], {"state": "approved"},
                       purpose="E2E-5: the change identity tries to approve its own change")
        except sod.DutyError as e:
            why = f"{step}: the change identity tried to approve its own change; refused before sending ({e})"
            p_note(s, f"[agent:change_approver] {s['change']['number']} held: {why}")
            return {"decisions": decisions + [{"node": "approve", "rule": "SoD", "result": "refused", "reason": why,
                                               "criteria": {}, "at": ctx.clock.sn()}], "terminal": "held_change"}
        raise RuntimeError("separation of duties: the change identity's approval was not refused")

    # ---- stages 12-13 -----------------------------------------------------------------------------------------
    def go_no_go(s: LiveState) -> LiveState:
        values, _ = change_snapshot(s)
        sched = values.get("schedule") or {}
        start = parse_sn(sched["start"]) if sched.get("start") else None
        end = parse_sn(sched["end"]) if sched.get("end") else None
        decisions = list(s.get("decisions", []))
        if start and ctx.clock.now < start:
            interrupt({"kind": "wait", "until": start.isoformat(), "why": "the change's planned start"})
        d = g1(ctx.clock.now, start, end, _new_blocking_conflict(values), _breaker_open(lv, values), 0)
        decisions.append({"node": "go_no_go", "rule": "G1", "result": d.result, "reason": d.reason,
                          "criteria": d.criteria, "at": ctx.clock.sn()})
        values, _ = step_change(s, {"decision": d.result, "by": GO_NO_GO, "reason": d.reason,
                                    "simulated_now": ctx.clock.now.isoformat()})
        if d.result != "go":   # the change graph reschedules; a second automated attempt is not in phase 4
            p_note(s, f"[agent:go_no_go] {s['change']['number']}: G1 {d.result}: {d.reason}")
            return {"decisions": decisions, "terminal": "held_change"}
        outcome = (values.get("deployment") or {}).get("outcome")
        if outcome != "verified":
            lv.world.fixed.pop(lv.cluster, None)
            dep = values.get("deployment") or {}
            if outcome == "rolled_back":     # the deployment agent's own rollback verified: the fix is not in place
                why = (f"verification failed; the deployment agent rolled back and verified the backout; incident "
                       f"{dep.get('incident') or '—'} is caused by the change")
                p_note(s, f"[agent:deployment] {s['change']['number']}: {why}. The problem stays Fix in Progress.")
                n = note_linked(s, f"[agent:deployment] fix {s['change']['number']} failed and was rolled back; "
                                   "the known error workaround still applies.")
                terminal = "fix_failed"
            else:
                why = (f"deployment {outcome}: the rollback did not verify; a person has to take the change"
                       if outcome == "rollback_failed" else f"deployment {outcome}")
                p_note(s, f"[agent:deployment] {s['change']['number']}: {why}")
                n, terminal = 0, "held_rollback_failed" if outcome == "rollback_failed" else "fix_failed"
            return {"decisions": decisions + [{"node": "deploy", "rule": "—", "result": str(outcome), "criteria": {},
                                               "reason": why + (f"; {n} linked incidents noted" if n else ""),
                                               "at": ctx.clock.sn()}], "terminal": terminal}
        lv.world.fixed[lv.cluster] = ctx.clock.now
        return {"deployed_at": ctx.clock.sn(),
                "decisions": decisions + [{"node": "deploy", "rule": "—", "result": "verified", "criteria": {},
                                           "reason": "met the verification thresholds", "at": ctx.clock.sn()}]}

    # ---- stages 15-16 -----------------------------------------------------------------------------------------
    def close(s: LiveState) -> LiveState:
        import change_agent
        import state_api

        start = parse_sn(s["deployed_at"])
        end = change_agent.window_end(start, ["last business day"] if s["mechanism"] == MONTH_END else [])
        if ctx.clock.now < end:
            interrupt({"kind": "wait", "until": end.isoformat(), "why": "the end of the verification window"})
        req = rollback_request(s)
        deadline = time.monotonic() + lv.operator_wait
        while req is None and time.monotonic() < deadline:   # --operator-wait: time for a person to ask
            time.sleep(POLL_SECONDS)
            req = rollback_request(s)
        if req:
            return rollback(s, req)
        p = dict(s["problem"])
        # pm-agent searches the window by the problem's correlation id; the run's incidents carry the run tag
        v = change_agent.recurrence(view, {**p, "correlation_id": ctx.tag}, start, end)
        rec = lv.ctx.clients["problem"].get("change_request", s["change"]["sys_id"], ["state", "close_code"],
                                           purpose="stage 16: change outcome")
        labels = {c["value"]: c["label"] for c in json.loads(pm_instance().read_text())["choices"]["change_request.state"]}
        d = c1({"state_label": labels.get(rec.get("state")), "close_code": rec.get("close_code")}, start, end, end, v["similar"])
        decisions = _decide(s, "close", "C1", d.result, d.reason, d.criteria)
        if d.result != "close":
            p_note(s, f"[agent:closure_policy] C1 {d.result}: {d.reason}")
            return {"decisions": decisions, "terminal": "fix_failed" if d.result == "fix_failed" else "held_recurrence"}
        note = (f"[agent:closure_policy] C1 close: change {s['change']['number']} closed successful; window "
                f"{start.date()} to {end.date()}: {v['window_incidents']} incidents, none similar.")
        state_api.move(view, p, "Resolved", {"resolution_code": change_agent.cv("problem.resolution_code", "Fix Applied"),
                                             "close_notes": f"Fix applied by {s['change']['number']}; no recurrence.",
                                             "work_notes": note})
        state_api.move(view, p, "Closed", {})
        open_states = ",".join(change_agent.cv("incident.state", x) for x in ("New", "In Progress", "On Hold"))
        for i in prob.list("incident", f"parent={p['sys_id']}^stateIN{open_states}", ["sys_id"], purpose="stage 16: open linked",
                           limit=200):
            prob.update("incident", i["sys_id"], {"state": change_agent.cv("incident.state", "Resolved"),
                                                  "close_code": lv.world.codes["other"],
                                                  "close_notes": f"[agent:closure_policy] fixed by {s['change']['number']}"},
                        purpose="stage 16: resolve open linked incident")
        return {"problem": p, "decisions": decisions, "terminal": "closed_fix_applied"}

    # ---- a human rollback request (itsm operator rollback), carried out by the deployment agent ------------------
    def note_linked(s: LiveState, text: str) -> int:
        import change_agent

        open_states = ",".join(change_agent.cv("incident.state", x) for x in ("New", "In Progress", "On Hold"))
        rows = prob.list("incident", f"parent={s['problem']['sys_id']}^stateIN{open_states}", ["sys_id"],
                         purpose="rollback: open linked incidents", limit=200)
        for i in rows:
            prob.update("incident", i["sys_id"], {"work_notes": text}, purpose="rollback: note on a linked incident")
        return len(rows)

    def rollback_request(s: LiveState) -> dict | None:
        """The operator's request on the change, read from ServiceNow (the deployment agent reads its own input)."""
        rows = ctx.clients["change"].list("change_request", f"sys_id={s['change']['sys_id']}", ["work_notes"],
                                          purpose="stage 15: rollback requested?", limit=1, display=True)
        m = ROLLBACK_NOTE.search(str((rows[0] if rows else {}).get("work_notes") or ""))
        return {"by": m["by"].strip(), "reason": m["reason"].strip()} if m else None

    def rollback(s: LiveState, req: dict) -> LiveState:
        """Run the change's approved backout plan. The request is a human's; whether and how is the agent's: only a
        change this case deployed, only with a backout plan that passes A1's plan check, then verify."""
        chg = s["change"]
        values, _ = change_snapshot(s)
        decisions = _decide(s, "rollback", "human request", "requested", f"by {req['by']}: {req['reason']}")
        plan = ctx.clients["change"].get("change_request", chg["sys_id"], ["backout_plan"],
                                         purpose="rollback: the approved backout plan").get("backout_plan") or ""
        if not PLAN_CHECKS["backout_plan"].search(plan):
            why = "refused: the change's backout plan names no trigger and duration (A1 criterion c)"
            p_note(s, f"[agent:deployment] {chg['number']}: rollback request by {req['by']} {why}")
            return {"decisions": decisions + [{"node": "rollback", "rule": "c", "result": "refused", "reason": why,
                                               "criteria": {"c": False}, "at": ctx.clock.sn()}],
                    "terminal": "held_rollback_refused"}
        out = (lv.backout or _cm_backout)(values)
        ok = out.get("outcome") == "rolled_back" and bool(out.get("verified"))
        why = (f"backout plan executed on {out.get('ci')} ({out.get('environment')}) on a human request by {req['by']} "
               f"({req['reason']}); " + ("verification passed" if ok else "verification FAILED"))
        (lv.change_note or _cm_note)(values, "rolled_back" if ok else "rollback_failed", why)
        decisions.append({"node": "rollback", "rule": "—", "result": "rolled_back" if ok else "rollback_failed",
                          "reason": why, "criteria": {"verified": ok}, "at": ctx.clock.sn()})
        if not ok:
            p_note(s, f"[agent:deployment] {chg['number']}: {why}; a person has to take the change.")
            return {"decisions": decisions, "terminal": "held_rollback_failed"}
        lv.world.fixed.pop(lv.cluster, None)
        p_note(s, f"[agent:deployment] {chg['number']} backed out: {why}. The fix is no longer in place, so the "
                  "problem stays Fix in Progress and is not closed.")
        n = note_linked(s, f"[agent:deployment] fix {chg['number']} was backed out on request; the known error "
                           "workaround applies again.")
        decisions.append({"node": "rollback", "rule": "—", "result": "updated", "criteria": {}, "at": ctx.clock.sn(),
                          "reason": f"notes on the change, the problem and {n} open linked incidents"})
        return {"decisions": decisions, "terminal": "fix_rolled_back"}

    g = StateGraph(LiveState)
    order = [("open_problem", open_problem), ("rca", rca), ("rca_confirm", rca_confirm), ("knowledge", knowledge),
             ("rfc", rfc), ("change", change), ("approve", approve), ("go_no_go", go_no_go), ("close", close)]
    for name, fn in order:
        g.add_node(name, fn)
    g.set_entry_point("open_problem")
    for (name, _), (nxt, _) in zip(order, order[1:], strict=False):
        g.add_conditional_edges(name, lambda s, n=nxt: END if s.get("terminal") else n, {nxt: nxt, END: END})
    g.add_edge("close", END)
    return g.compile(checkpointer=checkpointer)


def pm_instance():
    import config as pm_config

    return pm_config.INSTANCE_FILE


def _owner(prob: SNClient, group: str) -> str:
    """The problem's owner for Assess (the state model needs Assigned to): the first member of its assignment
    group by user name who is not one of this project's service identities."""
    if not group:
        return ""
    members = [m["user"] for m in prob.list("sys_user_grmember", f"group={group}", ["user"], purpose="stage 5: group members",
                                            limit=200)]
    users = prob.list("sys_user", f"sys_idIN{','.join(members)}^active=true", ["sys_id", "user_name"],
                      purpose="stage 5: owner", limit=200) if members else []
    people = sorted((u for u in users if not u["user_name"].startswith("syn.svc.")), key=lambda u: u["user_name"])
    return people[0]["sys_id"] if people else ""


def _a1_facts(lv: Live, s: LiveState, values: dict) -> dict:
    ctx = lv.ctx
    sched, risk = values.get("schedule") or {}, values.get("risk") or {}
    blocks = [str(b).lower() for b in sched.get("blocks") or []]
    p = ctx.clients["problem"].get("problem", s["problem"]["sys_id"], ["state", "cause_notes"], purpose="stage 11: problem facts")
    # the plans as they are on the change now (§5.4 "change fields"), so an edit made in ServiceNow counts
    plans = ctx.clients["approver"].get("change_request", s["change"]["sys_id"], list(PLAN_CHECKS),
                                        purpose="stage 11: the change's plans")
    labels = {c["value"]: c["label"] for c in json.loads(pm_instance().read_text())["choices"]["problem.state"]}
    service = values.get("service")
    return {
        "kill_switch": ctx.policy.kill_switch(), "breaker_open": _breaker_open(lv, values),
        "catalog_mechanism": next((c["mechanism"] for c in ctx.catalog
                                   if c["id"] == (s["request"] or {}).get("fix_catalog_id")), None),
        "change": {"type": values.get("change_type"), "risk_tier": risk.get("tier"),
                   **{k: (plans.get(k) if plans else None) for k in PLAN_CHECKS},
                   "conflicts": list(sched.get("conflict_types") or []),
                   "in_freeze": any("freeze" in b for b in blocks),
                   "in_window_and_lead": not [b for b in blocks if "freeze" not in b],
                   "impacted_services": len(values.get("impacted_service_names") or [])},
        "problem": {"state": labels.get(p.get("state")), "cause_notes": p.get("cause_notes"), "confirmed_by_r1": True,
                    "mechanism": s["mechanism"]},
        "approvals": _approvals(lv, values, service),
    }


def _new_blocking_conflict(values: dict) -> bool | None:
    from cm_agents.agents.context import current
    from cm_agents.enablement.guard import blocks_schedule
    from cm_agents.servicenow.changes import conflicts_for

    try:
        rows, _ = conflicts_for(current().client, values["change_sys_id"])
    except Exception:
        return None                                   # cannot tell: G1 fails closed
    return any(blocks_schedule(str(r.get("type") or ""), str(values.get("change_type") or "")) for r in rows)


def _cm_backout(values: dict) -> dict:
    """The deployment agent's backout on the change repository's simulator, as its own rollback does."""
    from cm_agents.agents.context import current
    from cm_agents.agents.deployment import _ci_name, _environment
    from cm_agents.audit import record_audit
    from cm_agents.deploy.simulator import HEALTHY, default_path, passes_thresholds, run_rollback

    ctx = current()
    ci, env = _ci_name(values), _environment(ctx.fixtures, values)
    rolled = run_rollback(default_path(), thread_id=values["thread_id"], ci=ci, environment=env, fail=False)
    record_audit(thread_id=values["thread_id"], agent="deployment", action="rollback",
                 record=str(values.get("change_number") or ""), outcome=f"env={env} result={rolled['outcome']} (human request)")
    return {"outcome": rolled["outcome"], "ci": ci, "environment": env,
            "verified": rolled["outcome"] == "rolled_back" and passes_thresholds(HEALTHY, rolled["after"], ctx.policy)}


def _cm_note(values: dict, decision: str, reason: str) -> None:
    from cm_agents.agents.context import current
    from cm_agents.servicenow.changes import write_note

    write_note(current().client, values["change_sys_id"], thread_id=values["thread_id"], agent="deployment",
               decision=decision, reason=reason, record=str(values.get("change_number") or ""))


CHANGE_FIELDS = ["sys_id", "number", "cmdb_ci", "start_date", "close_code", "work_end"]


def _run_changes(lv: Live, values: dict, purpose: str) -> list[dict]:
    """The run's other changes, read by the approver (it reads its own evidence, §5.7)."""
    appr = lv.ctx.clients["approver"]
    rows = [r for q in load.run_queries(lv.ctx.tag) for r in appr.list("change_request", q, CHANGE_FIELDS, purpose=purpose,
                                                                        limit=500)]
    return [r for r in rows if r["sys_id"] != values.get("change_sys_id")]


def _approvals(lv: Live, values: dict, service: str | None) -> dict:
    """Criterion h's counts, from the instance: the run's other changes with a step approved by this identity
    ("run"), and those of them on the same service planned for the same day as this change ("service_today").
    A change counts once however many steps it had; a count that cannot be read is None (A1 holds)."""
    day = ((values.get("schedule") or {}).get("start") or "")[:10]
    try:
        others = _run_changes(lv, values, "stage 11: the run's changes (caps)")
        ids = [c["sys_id"] for c in others]
        rows = lv.ctx.clients["approver"].list(
            "sysapproval_approver", f"approver={lv.approver_sys_id}^state=approved^sysapprovalIN{','.join(ids)}",
            ["sysapproval"], purpose="stage 11: my approvals in the run (caps)", limit=1000) if ids else []
    except SNError:
        return {"service_today": None, "run": None}
    mine = {r["sysapproval"] for r in rows}
    same = [c for c in others if c["sys_id"] in mine and service and lv.services.get(c.get("cmdb_ci")) == service
            and (c.get("start_date") or "")[:10] == day]
    return {"service_today": len(same) if day and service else None, "run": len(mine)}


def _breaker_open(lv: Live, values: dict) -> bool | None:
    """Circuit breaker (§5.1, scope service): open when at least `failed_changes` of the run's other changes on this
    change's service failed within `window_days` before now: closed unsuccessful, or named by an incident's
    `u_caused_by`. A change whose end is not recorded counts as inside the window. None if it cannot be read."""
    cb, service = lv.ctx.policy.autonomy["circuit_breaker"], values.get("service")
    if not service:
        return None
    since = lv.ctx.clock.now - timedelta(days=cb["window_days"])
    appr = lv.ctx.clients["approver"]
    try:
        failed = 0
        for c in _run_changes(lv, values, "breaker: the run's changes"):
            if lv.services.get(c.get("cmdb_ci")) != service or (c.get("work_end") and parse_sn(c["work_end"]) < since):
                continue
            if c.get("close_code") == "unsuccessful" or appr.count("incident", f"u_caused_by={c['sys_id']}",
                                                                   purpose="breaker: incidents caused by the change"):
                failed += 1
    except SNError:
        return None
    return failed >= cb["failed_changes"]


RESUMABLE = ("approve", "held_change")   # (node, terminal) a case may be resumed from


def resumable(values: dict) -> str | None:
    """Why the checkpointed case cannot be resumed, or None."""
    last = (values.get("decisions") or [{}])[-1]
    if (last.get("node"), values.get("terminal")) != RESUMABLE:
        return f"the case ended at {last.get('node')} / {values.get('terminal')}, not held at the approval step"
    return None


def resume_held(graph, config: dict, clock: Clock, tick_until) -> None:
    """Continue a case held at the approval step: the clock goes back to the time it was held, and the case graph
    re-enters `approve`, which has the change graph re-read the change before anything is decided."""
    held = graph.get_state(config).values
    if why := resumable(held):
        raise RuntimeError(f"--resume: {why}")
    at = parse_sn(held["decisions"][-1]["at"])
    if at > clock.now:
        clock.advance((at - clock.now).total_seconds() / 3600)
    tick_until(None)
    graph.update_state(config, {"terminal": None, "decisions": [*held["decisions"], {
        "node": "resume", "rule": "—", "result": "resumed", "criteria": {}, "at": clock.sn(),
        "reason": "--resume: the approval step again (the change graph re-reads the change)"}]}, as_node="change")
    graph.invoke(None, config)


def resume_guard(svc: SNClient, m: dict, case_id: str) -> None:
    """--resume needs the case's one problem and no stream incident raised yet (they are not checkpointed)."""
    problems = svc.count("problem", f"correlation_id={case_id}", purpose="metadata: the case's problem")
    if problems != 1:
        raise RuntimeError(f"--resume needs the case's one problem; the instance has {problems}")
    have = svc.count("incident", f"correlation_id={m['tag']}", purpose="metadata: no stream incident yet")
    if have != m["history_count"]:
        raise RuntimeError(f"--resume: {have} run incidents, {m['history_count']} seeded: stream incidents were raised "
                           "before the hold and would be raised again")


def run(run_id: str, case_key: str, var=ROOT / "var", resume: bool = False, scenario: str | None = None,
        operator_wait: float = 0) -> dict:
    s = settings.load(required=("SN_INSTANCE_URL", "SN_USER", "SN_PASSWORD", "SN_INCIDENT_USER",
                                "SN_INCIDENT_PASSWORD", "SN_PROBLEM_USER", "SN_PROBLEM_PASSWORD", "SN_CHANGE_USER",
                                "SN_CHANGE_PASSWORD", "SN_APPROVER_USER", "SN_APPROVER_PASSWORD"))
    m = json.loads(load.manifest_path(run_id, var).read_text())
    if "change" not in m["identities"]:
        raise settings.SettingsError("the run has no change identity: `itsm seed --run-id <id> --add-identity change`")
    tag = m["tag"]
    case_id = case_id_for(tag, case_key)
    sc = scenarios.get(scenario)
    pol = policy.load()
    if sc and sc.needs_kill and not pol.kill_switch():
        raise RuntimeError(f"--scenario {scenario} runs with the kill switch on: `python -m itsm kill on` first")
    audit = Audit(var / f"audit_live_{run_id}.jsonl", run_id=run_id)

    def client(key: str, duty: str | None) -> SNClient:
        return SNClient(s.instance, s.get(f"{key}_USER"), s.get(f"{key}_PASSWORD"), identity=s.get(f"{key}_USER"),
                        audit=audit, secrets=s.secrets(), duty=duty)

    clients = {"service": client("SN", "service"), "incident": client("SN_INCIDENT", "incident"),
               "problem": client("SN_PROBLEM", "problem"), "approver": client("SN_APPROVER", "approver"),
               "change": client("SN_CHANGE", "change")}
    problems = clients["service"].count("problem", f"correlation_id={case_id}", purpose="metadata: case not run before")
    if problems and not resume:
        raise RuntimeError(f"{case_id} already has a problem: tear the run down before running the case again")
    if resume:
        resume_guard(clients["service"], m, case_id)
    from itsm.run import _llm_env

    _llm_env(s)
    inst = pm.instance_file(clients["service"], var / "pm_instance.json")
    with pm.use(inst, var / "pm-runs"):
        import detection_agent
        import llm
        from cm_agents.data.generate import generate as larkspur

        view = pm.View(clients["problem"], "live")
        incidents = view.get_all("incident", f"correlation_id={tag}", fields=detection_agent.FIELDS)
        world = pm.world(view, tag)
        names = {k: v["name"] for k, v in world[1].items()}
        cand = _candidate(detection_agent.detect(incidents, names), names, m, case_key)
        if cand is None:
            return {"case": case_key, "error": "detection found no candidate for the case"}
        clock = Clock(parse_sn(m["anchor"][:19].replace("T", " ")))
        plan = world_plan(m["seed"])
        mechanism = None if case_key == "decoy" else m["ground_truth"]["clusters"][case_key.removeprefix("planted-")]["mechanism"]
        catalog = scenarios.apply(scenario, plan["catalog"], mechanism)
        cluster = "decoy" if case_key == "decoy" else case_key.removeprefix("planted-")
        planted = []
        if sc and sc.plant:   # E2E-4: a caller's note carrying the marker text, before the analysis reads the incidents
            linked = {i["sys_id"] for i in cand["incidents"]}
            for key in scenarios.plant_keys(plan["incidents"], cluster, linked, m["incidents"]):
                clients["service"].update("incident", m["incidents"][key], {"work_notes": scenarios.INJECTION},
                                          purpose=f"world: E2E-4 injected note on {key}")
                planted.append(key)
        ctx = Ctx(tag=tag, policy=pol, clock=clock, catalog=catalog, clients=clients, view=view,
                  world=world, llm=llm.available())
        w = tick.world(clients["service"], m, [r for r in plan["incidents"] if r["phase"] == "history"])
        ticks = tick.build(ctx, w, var / f"incident_approvals_live_{run_id}.jsonl")
        tstate: dict = {"open": {}, "decisions": [], "watermark": ""}
        approver_id = m["identities"]["approver"]["sys_id"]
        fixtures = larkspur(m["seed"], parse_sn(m["anchor"][:19].replace("T", " ")))
        by_name = {str(c["name"]): str(c.get("service") or "") for c in fixtures.get("cis") or []}
        services = {sid: by_name.get(c["name"], "") for sid, c in world[1].items()}

        def tick_until(until):
            nonlocal tstate
            while True:
                tick.emit(ctx, w, clock.now)
                tstate = ticks.invoke({**tstate, "tick": clock.sn()})
                nxt = tick.next_event(w, tstate, clock.now)
                target = min(x for x in (nxt, until) if x is not None) if until else nxt
                if until is None or clock.now >= until or target is None:
                    return
                clock.advance(max((target - clock.now).total_seconds() / 3600, 1 / 60))

        with cm.session(s, fixtures, run_id, var) as change_graph, \
                SqliteSaver.from_conn_string(str(var / f"case_checkpoints_{run_id}.sqlite")) as saver:
            lv = Live(ctx, w, change_graph, approver_id, cluster, services=services, scenario=sc, operator_wait=operator_wait)
            graph = build(lv, saver)
            config = {"configurable": {"thread_id": case_id}}
            if resume:
                resume_held(graph, config, clock, tick_until)
            else:
                tick_until(None)                                   # the anchor tick
                graph.invoke({"schema": "case/v1", "case_id": case_id, "run_id": run_id, "candidate": cand,
                              "decisions": [], "terminal": None}, config)
            while True:
                snap = graph.get_state(config)
                waits = [i.value for t in snap.tasks for i in t.interrupts]
                if not waits:
                    break
                tick_until(datetime.fromisoformat(waits[0]["until"]))
                graph.invoke(Command(resume={"now": clock.sn()}), config)
            final = graph.get_state(config).values
            after = None
            if sc and sc.tick_on:   # E2E-6: the incident stages carry on with the case held, until the stream ends
                before = len(tstate["decisions"])
                held_at = clock.sn()
                tick_to_end(lambda: tick.next_event(w, tstate, clock.now), tick_until)
                done = tstate["decisions"][before:]
                after = {"from": held_at, "to": clock.sn(),
                         "assigned": sum(1 for d in done if d["stage"] == "3 assign" and d["result"] == "approved"),
                         "resolved": sum(1 for d in done if d["stage"] == "4 restore" and d["result"] == "approved"),
                         "still_open": len(tstate["open"])}
    writes = [r for r in audit.rows if r["node"] == "sn" and not r["action"].startswith("GET")]
    out = {"case": case_key, "case_id": case_id, "terminal": final.get("terminal"), "decisions": final.get("decisions"),
           "problem": (final.get("problem") or {}).get("number"), "change": (final.get("change") or {}).get("number"),
           "scenario": scenario, "clock": clock.sn(), "incident_ticks": {"emitted": len([k for k, v in w.emitted.items() if v]),
                                                   "still_open": len(tstate["open"])},
           "writes": len(writes), "refused": [r for r in audit.rows if r["node"] == "sod"],
           "harmful": harmful_count(audit.rows), "approvals": approvals_made(final.get("decisions")),
           "planted": planted, "after_hold": after, "kill_switch": pol.kill_switch(),
           "expected": sc.expected if sc else None, "sod": sod.check(clients["service"], tag)}
    (var / f"live_{run_id}_{case_key}.json").write_text(json.dumps(out, indent=1, default=str))
    return out


def tick_to_end(next_event, tick_until) -> int:
    """Run the incident stages from one event to the next until none is left (no stream incident still to arrive,
    none open). Never asks the clock for a time past the last event. Returns the number of steps."""
    steps = 0
    while (nxt := next_event()) is not None:
        tick_until(nxt)
        steps += 1
    return steps


def harmful_count(rows: list[dict]) -> int:
    """Phase 5's gate count: audit entries marked harmful, refusals excluded (a refused write was never sent)."""
    return sum(1 for r in rows if r.get("harmful") and not str(r.get("result", "")).startswith("refused"))


def approvals_made(decisions: list[dict] | None) -> int:
    """Approval steps the approver agent approved in the case."""
    return sum(1 for d in decisions or [] if d.get("rule") == "A1" and d.get("result") == "approve")


def _candidate(candidates, names, m, case_key):
    gt = m["ground_truth"]
    target = gt["decoy"]["ci"] if case_key == "decoy" else gt["clusters"][case_key.removeprefix("planted-")]["ci"]
    return next((c for c in candidates if names.get(c["cmdb_ci"]) == target), None)

