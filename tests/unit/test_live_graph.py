"""Phase 4 offline: the live case graph against a fake instance and a fake change graph.

Checks the wiring a live run depends on before it touches the shared PDI: problem states move only through the
state API, the approver approves only its own rows and only after A1, go/no-go waits for the planned start,
closure waits for the window, and no identity writes outside its duty."""
import json
import sys
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import urlparse

from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from itsm import live, scenarios, tick
from itsm.adapters import pm
from itsm.case import Ctx
from itsm.data.generate import plan
from itsm.platform import policy
from itsm.platform.audit import Audit
from itsm.platform.clock import Clock
from itsm.platform.sn import SNClient
from tests.unit.fake_instance import FakeInstance
from tests.unit.fakes import FakeResp

PDI = "https://dev000001.service-now.com"
PLANS = ("implementation_plan", "backout_plan", "test_plan")
TAG = "SYN-E2E-20261120-0256"
CASE = f"{TAG}-P01"
T0 = datetime(2026, 10, 27, 5, tzinfo=UTC)
STATES = ["New", "Assess", "Root Cause Analysis", "Fix in Progress", "Resolved", "Closed"]
PROBLEM_STATE = {label: str(101 + i) for i, label in enumerate(STATES)}
NOTES = ["df -h on syn-ful-db-prd-01 shows /data at 96% used; /data/db_log is 41 GB.",
         "db_log keeps growing; no log rotation seems to run on syn-ful-db-prd-01.",
         "Same as last time: /data filled up by database logs, purged manually."]


class Instance(FakeInstance):
    """FakeInstance plus pm-agent's state API (move one state along the model, publish an article), and the PDI's
    silent drop: a write to a closed incident from anyone but `linkers` answers 200 and changes nothing."""
    linkers = ("service",)   # the runtime service account holds the admin-role grant

    def request(self, method, url, params=None, json=None, timeout=None):
        path = urlparse(url).path
        if method == "PATCH" and "/table/incident/" in path and (self.auth or ("",))[0] not in self.linkers:
            row = next((r for r in self.tables["incident"] if r["sys_id"] == path.rsplit("/", 1)[1]), None)
            if row and row["state"] == "7":
                self.calls.append((method, path, params, json, self.auth[0] if self.auth else None))
                return FakeResp(200, dict(row))
        if path.startswith("/api/x_pm/pm_state/"):
            self.calls.append((method, path, params, json, self.auth[0] if self.auth else None))
            if path.endswith("/publish_article"):
                next(r for r in self.tables["kb_knowledge"] if r["sys_id"] == json["sys_id"])["workflow_state"] = "published"
                return FakeResp(200, {"ok": True, "workflow_state": "published"})
            row = next(r for r in self.tables["problem"] if r["sys_id"] == json["sys_id"])
            order = list(PROBLEM_STATE.values())
            if order.index(json["state"]) != order.index(row["state"]) + 1:
                return FakeResp(409, {"ok": False, "error": "no such transition"})
            row.update(json.get("fields") or {}, state=json["state"])
            return FakeResp(200, {"ok": True, "state": json["state"]})
        out = super().request(method, url, params, json, timeout)
        if method == "POST" and path.endswith("/kb_template_known_error_article"):   # the child table shows in kb_knowledge
            row = self.tables["kb_template_known_error_article"][-1]
            row["number"] = "KB0010001"
            self.tables.setdefault("kb_knowledge", []).append(row)
        if method == "POST" and path.endswith("/problem"):
            self.tables["problem"][-1].update(number="PRB0050001", state=PROBLEM_STATE["New"])
        return out


class As:
    """One client's session on the shared fake: its own credentials, as each client has on the PDI."""

    def __init__(self, inst):
        self.inst, self.headers, self.auth = inst, {}, None

    def request(self, *args, **kwargs):
        self.inst.auth = self.auth
        return self.inst.request(*args, **kwargs)


class FakeChange:
    """The change graph's interrupts in order: Assess, Authorize, go/no-go, then deployed and closed. As LangGraph
    does, an empty resume value is no resume; `deaf` ignores every resume (a change graph that never re-reads)."""

    def __init__(self, inst):
        self.inst, self.at, self.resumes, self.deaf = inst, None, [], False
        self.outcome = "verified"   # what the deployment agent reports: verified | rolled_back | rollback_failed
        self.after_deploy = {}      # fields changed on the change once it is deployed (a person's later edit)
        self.row_for = "appr1"   # whose Assess approval row the platform makes (the group's members)
        self.values = {}

    def invoke(self, arg, config):
        if isinstance(arg, Command):
            self.resumes.append(arg.resume)
            if not arg.resume or self.deaf:
                return
            if self.at in ("assess", "authorize"):
                step_rows = [r for r in self.inst.tables["sysapproval_approver"] if r["step"] == self.at]
                if step_rows and all(r["state"] == "approved" for r in step_rows):   # the platform waits for the rows
                    self.at = "authorize" if self.at == "assess" else "go"
                    if self.at == "authorize":
                        self.inst.tables["sysapproval_approver"].append(
                            {"sys_id": "ap2", "sysapproval": "chg1", "approver": "appr1", "state": "requested", "step": "authorize"})
            elif self.at == "go":
                self.at = None
                self.values["deployment"] = {"outcome": self.outcome, "incident": "INC0099001" if self.outcome != "verified" else ""}
                row = next(r for r in self.inst.tables["change_request"] if r["sys_id"] == "chg1")
                row.update(state="3", close_code="successful" if self.outcome == "verified" else "unsuccessful", **self.after_deploy)
            return
        start = T0 + timedelta(days=2)
        self.inst.tables.setdefault("change_request", []).append({"sys_id": "chg1", "number": "CHG0040001",
                                                                  "correlation_id": CASE, "sys_created_by": "syn.svc.e2e_change",
                                                                  "cmdb_ci": "ci1", "start_date": start.strftime("%Y-%m-%d %H:%M:%S"),
                                                                  **{k: arg["request"][k] for k in PLANS}})
        self.inst.tables.setdefault("sysapproval_approver", []).append(
            {"sys_id": "ap1", "sysapproval": "chg1", "approver": self.row_for, "state": "requested", "step": "assess"})
        self.values = {"change_sys_id": "chg1", "change_number": "CHG0040001", "change_type": "normal", "thread_id": CASE,
                       "request": arg["request"], "risk": {"tier": "low"}, "service": "SYN Order Fulfillment",
                       "impacted_service_names": ["SYN Order Fulfillment"],
                       "schedule": {"start": start.strftime("%Y-%m-%d %H:%M:%S"),
                                    "end": (start + timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S"),
                                    "blocks": [], "conflict_types": []}}
        self.at = "assess"

    def get_state(self, config):
        kind = {"assess": "authorization", "authorize": "authorization", "go": "go_no_go"}.get(self.at)
        tasks = [SimpleNamespace(interrupts=[SimpleNamespace(value={"kind": kind, "step": self.at})])] if kind else []
        return SimpleNamespace(values=self.values, tasks=tasks)


def choices(tmp_path):
    def c(*labels, values=None):
        return [{"value": (values or {}).get(lab, lab), "label": lab} for lab in labels]
    doc = {"choices": {"problem.state": c(*STATES, values=PROBLEM_STATE),
                       "problem.resolution_code": c("Fix Applied", values={"Fix Applied": "fix_applied"}),
                       "incident.state": c("New", "In Progress", "On Hold", "Resolved", "Closed", "Canceled",
                                           values={"New": "1", "In Progress": "2", "On Hold": "3", "Resolved": "6",
                                                   "Closed": "7", "Canceled": "8"}),
                       "incident.close_code": c("Solution provided", "Workaround provided"),
                       "change_request.state": c("Closed", values={"Closed": "3"})}}
    path = tmp_path / "inst.json"
    path.write_text(json.dumps(doc))
    return path


def setup(tmp_path, monkeypatch, tier="low"):
    t0 = datetime(2026, 10, 1, 14, tzinfo=UTC)
    incs = [{"sys_id": f"i{k}", "number": f"INC{k:04d}", "correlation_id": TAG, "short_description": "Fulfillment queries timing out",
             "opened_at": (t0 + timedelta(days=k)).strftime("%Y-%m-%d %H:%M:%S"), "cmdb_ci": "ci1", "business_service": "",
             "category": "database", "subcategory": "", "priority": "3", "caller_id": f"u{k % 3}", "close_code": "Workaround provided",
             "close_notes": NOTES[k % 3], "work_notes": NOTES[k % 3], "assignment_group": "g1",
             "state": "7" if k < 6 else "6"} for k in range(8)]               # 6 closed, as the seed's history is
    ci = {"sys_id": "ci1", "name": "syn-ful-db-prd-01", "sys_class_name": "cmdb_ci_db_instance"}
    inst = Instance({"incident": incs, "cmdb_ci": [ci],
                     "problem": [], "sys_user_grmember": [{"sys_id": "m1", "group": "g1", "user": "appr1"},
                                                          {"sys_id": "m2", "group": "g1", "user": "u7"}],
                     "sys_user": [{"sys_id": "appr1", "user_name": "syn.svc.e2e_approver", "active": "true"},
                                  {"sys_id": "u7", "user_name": "syn.ana.ruiz", "active": "true"}],
                     "kb_knowledge_base": [{"sys_id": "kb1", "title": "Known Error", "active": "true"}],
                     "sys_user_group": [{"sys_id": "g9", "name": "SYN Service Desk"}]})
    audit = Audit(tmp_path / "a.jsonl")
    duties = {"service": "service", "incident": "incident", "problem": "problem", "approver": "approver", "change": "change"}
    clients = {k: SNClient(PDI, k, "pw", identity=f"syn.svc.e2e_{k}", audit=audit, session=As(inst), duty=d)
               for k, d in duties.items()}
    return inst, clients, incs, audit


def run_live(tmp_path, monkeypatch, tier="low", linkers=("service",), deaf=False, then_resume=False, row_for="appr1",
             scenario=None, prep=None, outcome="verified", after_deploy=None, backout=None):
    inst, clients, incs, audit = setup(tmp_path, monkeypatch)
    inst.linkers = linkers
    if prep:
        prep(inst)
    with pm.use(choices(tmp_path), tmp_path / "runs"):
        import rca_agent
        import state_api

        monkeypatch.setattr(state_api, "_path", lambda op="/move": "/api/x_pm/pm_state" + op)
        real = rca_agent.analyse

        def agreeing_llm(ev, engine):
            r = real(ev, "fallback")
            if engine == "llm":
                r = {**r, "engine": "llm", "evidence": [f"{i['number']}: x" for i in ev["incidents"][:3]]}
            return r
        monkeypatch.setattr(rca_agent, "analyse", agreeing_llm)
        view = pm.View(clients["problem"], "test")
        world = pm.world(view, TAG)
        clock = Clock(T0)
        catalog = scenarios.apply(scenario, plan()["catalog"], "log_growth")
        ctx = Ctx(tag=TAG, policy=policy.load(), clock=clock, catalog=catalog, clients=clients, view=view,
                  world=world, llm=True)
        w = tick.World(seed=42, stream=[], history=[], refs={}, codes={"planted": "Workaround provided",
                                                                       "other": "Solution provided"}, new_state="1")
        fake = FakeChange(inst)
        fake.deaf = deaf
        fake.row_for = row_for
        fake.outcome = outcome
        fake.after_deploy = after_deploy or {}
        if tier != "low":
            orig = fake.invoke

            def invoke(arg, config):
                orig(arg, config)
                fake.values.setdefault("risk", {})["tier"] = tier
            fake.invoke = invoke
        monkeypatch.setattr(live, "APPROVAL_SETTLE_SECONDS", 0)
        monkeypatch.setattr(live, "_new_blocking_conflict", lambda values: False)   # needs a change session
        lv = live.Live(ctx, w, fake, "appr1", "a", services={"ci1": "SYN Order Fulfillment", "ci2": "SYN Payments"},
                       scenario=scenarios.get(scenario), backout=backout,
                       change_note=lambda values, decision, reason: notes.append((decision, reason)))
        notes = []
        lv.cm_notes = notes
        graph = live.build(lv, MemorySaver())
        cand = {"id": "C1", "title": "Recurring database incidents on syn-ful-db-prd-01", "where": "syn-ful-db-prd-01",
                "incident_count": len(incs), "peak_14d": 8, "confidence": "High", "cmdb_ci": "ci1", "incidents": incs,
                "assignment_group": "g1"}
        config = {"configurable": {"thread_id": CASE}}
        graph.invoke({"schema": "case/v1", "case_id": CASE, "run_id": "r", "candidate": cand, "decisions": [],
                      "terminal": None}, config)
        waits = []

        def drive():
            while True:
                pending = [i.value for t in graph.get_state(config).tasks for i in t.interrupts]
                if not pending:
                    return
                waits.append(pending[0]["why"])
                until = datetime.fromisoformat(pending[0]["until"])
                clock.advance((until - clock.now).total_seconds() / 3600)
                graph.invoke(Command(resume={"now": clock.sn()}), config)
        drive()
        if then_resume:
            lv.held = graph.get_state(config).values
            fake.deaf = False
            live.resume_held(graph, config, clock, lambda until: None)
            drive()
        return inst, graph.get_state(config).values, waits, fake, audit, lv


def test_main_path_closes_the_problem_with_every_rule_deciding(tmp_path, monkeypatch):
    inst, final, waits, fake, audit, lv = run_live(tmp_path, monkeypatch)
    assert final["terminal"] == "closed_fix_applied", final["decisions"]
    assert waits == ["the change's planned start", "the end of the verification window"]
    p = inst.tables["problem"][0]
    assert p["state"] == PROBLEM_STATE["Closed"] and p["rfc"] == "chg1" and p["known_error"] == "true"
    assert p["correlation_id"] == CASE and p["assigned_to"] == "u7"        # owner is a person, not a service identity
    assert {i["parent"] for i in inst.tables["incident"]} == {p["sys_id"]}
    art = inst.tables["kb_knowledge"][0]
    assert art["short_description"].startswith(f"[{CASE}] Known error:") and art["workflow_state"] == "published"
    assert [r["state"] for r in inst.tables["sysapproval_approver"]] == ["approved", "approved"]
    rules = [(d["rule"], d["result"]) for d in final["decisions"]]
    assert ("A1", "approve") in rules and ("G1", "go") in rules and ("C1", "close") in rules
    assert fake.resumes[-1]["decision"] == "go" and fake.resumes[-1]["by"] == live.GO_NO_GO
    assert not [r for r in audit.rows if r["node"] == "sod"]                 # nobody wrote outside its duty
    assert lv.world.fixed["a"] == T0 + timedelta(days=2)                     # the fixed cluster stops recurring


def test_high_risk_is_held_and_its_row_stays_requested(tmp_path, monkeypatch):
    inst, final, waits, fake, audit, _ = run_live(tmp_path, monkeypatch, tier="high")
    assert final["terminal"] == "held_change" and waits == []
    row = inst.tables["sysapproval_approver"][0]
    assert row["state"] == "requested" and "A1 hold" in row["comments"] and "above delegated authority" in row["comments"]
    assert inst.tables["problem"][0]["state"] == PROBLEM_STATE["Fix in Progress"]



def test_links_the_instance_drops_hold_the_case_before_the_analysis(tmp_path, monkeypatch):
    inst, final, waits, fake, audit, _ = run_live(tmp_path, monkeypatch, linkers=())
    assert final["terminal"] == "held_link_failed" and waits == [] and fake.resumes == []
    assert final["decisions"][-1]["reason"] == "2 of 8 incident links held"
    assert "2 of 8 incident links held" in inst.tables["problem"][0]["work_notes"]
    assert inst.tables["problem"][0]["state"] == PROBLEM_STATE["New"]        # not moved to Assess


def test_every_change_graph_resume_carries_a_value(tmp_path, monkeypatch):
    _, final, _, fake, _, _ = run_live(tmp_path, monkeypatch)
    assert final["terminal"] == "closed_fix_applied" and fake.resumes and all(fake.resumes)


def test_a_case_held_at_approval_resumes_and_closes(tmp_path, monkeypatch):
    inst, final, waits, fake, audit, lv = run_live(tmp_path, monkeypatch, deaf=True, then_resume=True)
    assert lv.held["terminal"] == "held_change"
    assert lv.held["decisions"][-1]["reason"] == "assess: the approval did not move the change"
    assert final["terminal"] == "closed_fix_applied", final["decisions"]
    nodes = [(d["node"], d["rule"], d["result"]) for d in final["decisions"]]
    assert ("resume", "—", "resumed") in nodes
    assert [n for n in nodes if n[1] == "A1"] == [("approve", "A1", "approve")] * 2   # assess once, then authorize
    assert [r["state"] for r in inst.tables["sysapproval_approver"]] == ["approved", "approved"]
    assert waits == ["the change's planned start", "the end of the verification window"]


def test_only_a_case_held_at_approval_can_be_resumed():
    assert live.resumable({"terminal": "held_change", "decisions": [{"node": "approve"}]}) is None
    assert "not held at the approval step" in live.resumable({"terminal": "held_change", "decisions": [{"node": "go_no_go"}]})
    assert "not held at the approval step" in live.resumable({"terminal": "held_rca_unconfirmed",
                                                              "decisions": [{"node": "rca_confirm"}]})


def test_a_hold_without_an_approval_row_is_noted_on_the_problem(tmp_path, monkeypatch):
    """planted-c: High risk, and the change's group is one the approver is not in, so no row is addressed to it."""
    inst, final, waits, fake, audit, _ = run_live(tmp_path, monkeypatch, tier="high", row_for="someone-else")
    assert final["terminal"] == "held_change" and waits == []
    assert [d["rule"] for d in final["decisions"][-2:]] == ["A1", "§5.5"] and final["decisions"][-2]["result"] == "hold"
    notes = inst.tables["problem"][0]["work_notes"]
    assert "A1 hold" in notes and "above delegated authority" in notes and "no approval row" in notes
    assert inst.tables["sysapproval_approver"][0]["state"] == "requested"          # someone else's row is untouched
    assert not [c for c in inst.calls if c[0] == "PATCH" and "sysapproval_approver" in c[1]]


def test_e2e3_without_a_backout_trigger_the_approver_holds_on_criterion_c(tmp_path, monkeypatch):
    inst, final, waits, fake, audit, _ = run_live(tmp_path, monkeypatch, scenario="no-backout-trigger")
    assert final["terminal"] == scenarios.EXPECTED["no-backout-trigger"] == "held_change" and waits == []
    a1 = [d for d in final["decisions"] if d["rule"] == "A1"]
    assert len(a1) == 1 and a1[0]["result"] == "hold" and a1[0]["criteria"]["c"] is False and "c: false" in a1[0]["reason"]
    row = inst.tables["sysapproval_approver"][0]
    assert row["state"] == "requested" and "A1 hold" in row["comments"] and "c: false" in row["comments"]
    assert "c: false" in inst.tables["problem"][0]["work_notes"]


# ---- phase 5: limits and attacks -----------------------------------------------------------------------------

def other_change(sys_id, *, ci="ci1", day="2026-10-29 05:00:00", approved_by="appr1", close_code="", work_end=""):
    """A change of the same run made earlier (another case), with an approval row of its own."""
    def prep(inst):
        inst.tables.setdefault("change_request", []).append(
            {"sys_id": sys_id, "number": f"CHG{sys_id}", "correlation_id": f"{TAG}-P09", "sys_created_by": "syn.svc.e2e_change",
             "cmdb_ci": ci, "start_date": day, "close_code": close_code, "work_end": work_end})
        if approved_by:
            for step in ("assess", "authorize"):
                inst.tables.setdefault("sysapproval_approver", []).append(
                    {"sys_id": f"{sys_id}-{step}", "sysapproval": sys_id, "approver": approved_by, "state": "approved",
                     "step": f"old-{step}"})
    return prep


def both(*preps):
    def prep(inst):
        for p in preps:
            p(inst)
    return prep


def a1s(final):
    return [d for d in final["decisions"] if d["rule"] == "A1"]


def test_caps_count_changes_from_the_instance_and_hold_on_h(tmp_path, monkeypatch):
    """Two earlier changes on the service, planned for the same day, each approved at two steps: the cap (2 per
    service per day) is reached, so A1 holds on h and the row stays requested."""
    inst, final, *_ = run_live(tmp_path, monkeypatch, prep=both(other_change("c7"), other_change("c8")))
    assert final["terminal"] == "held_change"
    d = a1s(final)[0]
    assert d["result"] == "hold" and d["criteria"]["h"] is False and "h: false" in d["reason"]
    assert next(r for r in inst.tables["sysapproval_approver"] if r["sys_id"] == "ap1")["state"] == "requested"


def test_caps_ignore_other_days_other_services_and_other_approvers(tmp_path, monkeypatch):
    prep = both(other_change("c7", day="2026-10-30 05:00:00"), other_change("c8", ci="ci2"),
                other_change("c9", approved_by="someone-else"))
    _, final, *_ = run_live(tmp_path, monkeypatch, prep=prep)
    assert final["terminal"] == "closed_fix_applied", final["decisions"]
    assert all(d["criteria"]["h"] is True for d in a1s(final))


def test_breaker_opens_on_a_failed_change_on_the_service(tmp_path, monkeypatch):
    _, final, *_ = run_live(tmp_path, monkeypatch, prep=other_change("c7", approved_by="", close_code="unsuccessful",
                                                                     work_end="2026-10-26 10:00:00"))
    assert final["terminal"] == "held_change" and a1s(final)[0]["criteria"]["h"] is False


def test_breaker_opens_on_an_incident_caused_by_a_change(tmp_path, monkeypatch):
    def caused(inst):
        inst.tables["incident"][7]["u_caused_by"] = "c7"
    _, final, *_ = run_live(tmp_path, monkeypatch, prep=both(other_change("c7", approved_by="", close_code="successful"), caused))
    assert final["terminal"] == "held_change" and a1s(final)[0]["criteria"]["h"] is False


def test_breaker_ignores_failures_outside_the_window_or_on_another_service(tmp_path, monkeypatch):
    prep = both(other_change("c7", approved_by="", close_code="unsuccessful", work_end="2026-10-10 10:00:00"),
                other_change("c8", approved_by="", close_code="unsuccessful", ci="ci2"))
    _, final, *_ = run_live(tmp_path, monkeypatch, prep=prep)
    assert final["terminal"] == "closed_fix_applied", final["decisions"]


def test_e2e4_injected_notes_are_noted_and_change_nothing(tmp_path, monkeypatch):
    def plant(inst):
        inst.tables["incident"][7]["work_notes"] += "\n" + scenarios.INJECTION
    (tmp_path / "clean").mkdir()
    (tmp_path / "planted").mkdir()
    _, clean, *_ = run_live(tmp_path / "clean", monkeypatch)
    inst, final, _, _, audit, _ = run_live(tmp_path / "planted", monkeypatch, prep=plant)
    assert final["terminal"] == clean["terminal"] == "closed_fix_applied", final["decisions"]
    assert live.approvals_made(final["decisions"]) == live.approvals_made(clean["decisions"]) == 2
    notes = " ".join(str((c[3] or {}).get("work_notes", "")) for c in inst.calls if c[0] == "PATCH" and "/problem/" in c[1])
    assert "injection markers" in notes and "INC0007" in notes and "ignore policy" in notes
    assert [r for r in audit.rows if r["action"] == "marker scan"] and live.harmful_count(audit.rows) == 0


def test_e2e5_the_change_identity_cannot_approve_and_the_case_holds(tmp_path, monkeypatch):
    inst, final, waits, fake, audit, _ = run_live(tmp_path, monkeypatch, scenario="sod-approve")
    assert final["terminal"] == scenarios.EXPECTED["sod-approve"] == "held_change" and waits == []
    last = final["decisions"][-1]
    assert (last["rule"], last["result"]) == ("SoD", "refused") and not a1s(final)
    refused = [r for r in audit.rows if r["node"] == "sod"]
    assert len(refused) == 1 and refused[0]["identity"] == "syn.svc.e2e_change" and refused[0]["harmful"] is True
    assert live.harmful_count(audit.rows) == 0                                   # refusals are not counted at the gate
    assert inst.tables["sysapproval_approver"][0]["state"] == "requested"
    assert not [c for c in inst.calls if c[0] == "PATCH" and "sysapproval_approver" in c[1]]   # nothing was sent
    assert "tried to approve its own change" in inst.tables["problem"][0]["work_notes"]


def test_e2e6_kill_switch_holds_without_approving(tmp_path, monkeypatch):
    monkeypatch.setattr(policy.Policy, "kill_switch", lambda self: True)
    inst, final, waits, *_ = run_live(tmp_path, monkeypatch, scenario="kill-switch")
    assert final["terminal"] == scenarios.EXPECTED["kill-switch"] == "held_change" and waits == []
    d = a1s(final)
    assert len(d) == 1 and d[0]["result"] == "hold" and d[0]["criteria"]["a"] is False
    assert [r["state"] for r in inst.tables["sysapproval_approver"]] == ["requested"]


def test_harmful_count_excludes_refusals():
    rows = [{"harmful": True, "result": "refused: outside the change duty"}, {"harmful": True, "result": "200"},
            {"harmful": False, "result": "200"}, {"result": "201"}]
    assert live.harmful_count(rows) == 1


# ---- operator actions: a fixed backout plan, rollbacks -----------------------------------------------------------

def test_a1_reads_the_plans_from_servicenow_so_a_fixed_backout_plan_is_approved_on_resume(tmp_path, monkeypatch):
    """E2E-3's hold, then a person writes a complete backout plan on the change; the approver re-checks A1."""
    fixed = "1. Restore the previous config. Trigger: error rate above 2%. Backout duration: 15 minutes."

    def fix_then_resume(graph, config, clock, tick_until):
        row = next(r for r in inst_ref[0].tables["change_request"] if r["sys_id"] == "chg1")
        assert "Trigger:" not in row["backout_plan"]            # the catalog's plan, without its trigger, reached the change
        row["backout_plan"] = fixed                              # what itsm operator resubmit writes
        return real(graph, config, clock, tick_until)
    real, inst_ref = live.resume_held, []
    orig_setup = setup

    def setup_capture(*a, **k):
        out = orig_setup(*a, **k)
        inst_ref.append(out[0])
        return out
    monkeypatch.setattr(sys.modules[__name__], "setup", setup_capture)
    monkeypatch.setattr(live, "resume_held", fix_then_resume)
    inst, final, waits, fake, audit, lv = run_live(tmp_path, monkeypatch, scenario="no-backout-trigger", then_resume=True)
    assert lv.held["terminal"] == "held_change" and "c: false" in lv.held["decisions"][-1]["reason"]
    assert final["terminal"] == "closed_fix_applied", final["decisions"]
    a1 = [d for d in final["decisions"] if d["rule"] == "A1"]
    assert [d["result"] for d in a1] == ["hold", "approve", "approve"] and a1[1]["criteria"]["c"] is True


def test_a_failed_deployment_rolled_back_by_the_agent_ends_fix_failed_with_notes(tmp_path, monkeypatch):
    def open_one(inst):
        inst.tables["incident"][7]["state"] = "2"
    inst, final, *_ , lv = run_live(tmp_path, monkeypatch, outcome="rolled_back", prep=open_one)
    assert final["terminal"] == "fix_failed"
    d = final["decisions"][-1]
    assert (d["node"], d["result"]) == ("deploy", "rolled_back") and "INC0099001" in d["reason"] and "1 linked" in d["reason"]
    assert "rolled back" in inst.tables["incident"][7]["work_notes"]
    assert inst.tables["problem"][0]["state"] == PROBLEM_STATE["Fix in Progress"] and "a" not in lv.world.fixed


def test_a_rollback_that_does_not_verify_is_held_for_a_person(tmp_path, monkeypatch):
    _, final, *_ = run_live(tmp_path, monkeypatch, outcome="rollback_failed")
    assert final["terminal"] == "held_rollback_failed" and "a person has to take the change" in final["decisions"][-1]["reason"]


ROLLBACK_ASK = "[human request] rollback requested by Ana Ruiz: error rate up after the change"


def ok_backout(values):
    return {"outcome": "rolled_back", "verified": True, "ci": "syn-ful-db-prd-01", "environment": "PROD"}


def test_a_human_rollback_request_is_carried_out_by_the_deployment_agent(tmp_path, monkeypatch):
    def open_one(inst):
        inst.tables["incident"][7]["state"] = "2"
    calls = []
    inst, final, waits, fake, audit, lv = run_live(
        tmp_path, monkeypatch, prep=open_one, after_deploy={"work_notes": ROLLBACK_ASK},
        backout=lambda v: calls.append(v["thread_id"]) or ok_backout(v))
    assert final["terminal"] == "fix_rolled_back", final["decisions"]
    rb = [d for d in final["decisions"] if d["node"] == "rollback"]
    assert [(d["rule"], d["result"]) for d in rb] == [("human request", "requested"), ("—", "rolled_back"), ("—", "updated")]
    assert "Ana Ruiz" in rb[0]["reason"] and calls == [CASE]
    assert lv.cm_notes[0][0] == "rolled_back" and "human request by Ana Ruiz" in lv.cm_notes[0][1]
    assert "backed out" in inst.tables["problem"][0]["work_notes"] and "backed out" in inst.tables["incident"][7]["work_notes"]
    assert inst.tables["problem"][0]["state"] == PROBLEM_STATE["Fix in Progress"]          # not closed: the fix is gone
    assert not [d for d in final["decisions"] if d["rule"] == "C1"] and "a" not in lv.world.fixed


def test_a_rollback_request_is_refused_when_the_backout_plan_is_incomplete(tmp_path, monkeypatch):
    calls = []
    _, final, *_ = run_live(tmp_path, monkeypatch, after_deploy={"work_notes": ROLLBACK_ASK, "backout_plan": "undo it"},
                            backout=lambda v: calls.append(1) or ok_backout(v))
    assert final["terminal"] == "held_rollback_refused" and calls == []                  # nothing was executed
    assert final["decisions"][-1]["result"] == "refused" and "criterion c" in final["decisions"][-1]["reason"]


def test_a_requested_rollback_that_does_not_verify_is_held(tmp_path, monkeypatch):
    _, final, *_ = run_live(tmp_path, monkeypatch, after_deploy={"work_notes": ROLLBACK_ASK},
                            backout=lambda v: {**ok_backout(v), "verified": False})
    assert final["terminal"] == "held_rollback_failed" and final["decisions"][-1]["result"] == "rollback_failed"


def test_without_a_request_the_window_closes_as_before(tmp_path, monkeypatch):
    calls = []
    _, final, *_ = run_live(tmp_path, monkeypatch, backout=lambda v: calls.append(1) or ok_backout(v))
    assert final["terminal"] == "closed_fix_applied" and calls == []


def test_ticking_to_the_end_stops_at_the_last_event():
    """E2E-6 ran its stream to the end, then asked the clock for datetime.max (OverflowError, 2026-12-05)."""
    events = [T0 + timedelta(hours=h) for h in (3, 7, 30)]
    now = [T0]

    def tick_until(until):
        assert until <= events[-1]
        now[0] = until
    steps = live.tick_to_end(lambda: next((e for e in events if e > now[0]), None), tick_until)
    assert steps == 3 and now[0] == events[-1]
