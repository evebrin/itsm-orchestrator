"""Separation of duties in code (the P6/P7 fallback) and the change repository's LLM substitute."""
import json

import pytest

from itsm.adapters import cm
from itsm.platform import settings, sod
from itsm.platform.audit import Audit
from itsm.platform.sn import SNClient
from tests.unit.fake_instance import FakeInstance

PDI = "https://dev000001.service-now.com"
TAG = "SYN-E2E-20261120-0256"


@pytest.mark.parametrize("duty,method,path,ok", [
    ("incident", "PATCH", "/api/now/table/incident/i1", True),
    ("incident", "POST", "/api/now/table/change_request", False),
    ("incident", "PATCH", "/api/now/table/problem/p1", False),
    ("problem", "POST", "/api/now/table/problem", True),
    ("problem", "PATCH", "/api/now/table/incident/i1", True),
    ("problem", "POST", "/api/now/table/kb_knowledge", True),
    ("problem", "POST", "/api/x_pm/pm_state/move", True),
    ("problem", "POST", "/api/sn_chg_rest/change/normal", False),     # P7's write: problem never deploys
    ("problem", "POST", "/api/now/table/change_request", False),
    ("problem", "DELETE", "/api/now/table/problem/p1", False),
    ("approver", "PATCH", "/api/now/table/sysapproval_approver/a1", True),
    ("approver", "PATCH", "/api/now/table/change_request/c1", False),
    ("approver", "POST", "/api/x_pm/pm_state/move", False),
    ("service", "POST", "/api/now/table/incident", True),              # the simulator's stream incidents
    ("service", "PATCH", "/api/now/table/incident/i1", True),          # the parent link on closed incidents
    ("service", "POST", "/api/now/table/problem", False),
    ("service", "POST", "/api/now/table/sys_user", False),
    ("service", "POST", "/api/now/table/change_request", False),
    ("service", "PATCH", "/api/now/table/sysapproval_approver/a1", False),
    ("service", "POST", "/api/x_pm/pm_state/move", False),
])
def test_duty_table(duty, method, path, ok):
    assert sod.allowed(duty, method, path) is ok


@pytest.mark.parametrize("dry", [False, True])
def test_client_refuses_outside_its_duty_before_sending(tmp_path, dry):
    inst = FakeInstance()
    audit = Audit(tmp_path / "a.jsonl")
    sn = SNClient(PDI, "u", "pw", identity="syn.svc.e2e_problem", audit=audit, session=inst, dry_run=dry, duty="problem")
    with pytest.raises(sod.DutyError, match="may not POST change_request"):
        sn.create("change_request", {"short_description": "x"}, purpose="should be refused")
    assert inst.calls == [] and sn.planned == []
    row = audit.rows[-1]
    assert row["node"] == "sod" and row["harmful"] is True and row["result"].startswith("refused")
    sn.create("problem", {"short_description": "ok"}, purpose="in duty")   # its own duty still works
    assert len(inst.calls) + len(sn.planned) == 1


def test_unknown_duty_fails_at_construction(tmp_path):
    with pytest.raises(ValueError, match="unknown duty"):
        SNClient(PDI, "u", "pw", identity="x", audit=Audit(tmp_path / "a.jsonl"), session=FakeInstance(), duty="deployer")


def test_check_finds_changes_created_by_another_identity(tmp_path):
    rows = [{"sys_id": "c1", "number": "CHG1", "correlation_id": f"{TAG}-P01", "sys_created_by": sod.CHANGE_USER},
            {"sys_id": "c2", "number": "CHG2", "correlation_id": f"{TAG}-P02", "sys_created_by": "syn.svc.e2e_problem"},
            {"sys_id": "c3", "number": "CHG3", "correlation_id": "OTHER-RUN-P01", "sys_created_by": "someone"}]
    admin = SNClient(PDI, "admin", "pw", identity="admin", audit=Audit(tmp_path / "a.jsonl"),
                     session=FakeInstance({"change_request": rows}))
    assert sod.check(admin, TAG) == [{"table": "change_request", "number": "CHG2", "sys_created_by": "syn.svc.e2e_problem"}]


def env(**values):
    return settings.Settings(PDI, {"SN_ADMIN_USER": "admin", "SN_ADMIN_PASSWORD": "pw", **values})


def test_use_llm_swaps_chatxai_for_anthropic_and_restores_it(tmp_path):
    from cm_agents import audit as cm_audit
    from cm_agents import llm as cm_llm

    s = env(LLM_PROVIDER="anthropic", LLM_MODEL="claude-x", LLM_API_KEY="k", XAI_API_KEY="replace-me")
    original, original_path = cm_llm.ChatXAI, cm_audit.audit_path
    with cm.use_llm(s, audit=tmp_path / "cm.jsonl") as provider:
        assert provider == "anthropic" and cm_llm.ChatXAI is cm._anthropic
        model = cm_llm.ChatXAI(model="claude-x", api_key="k", temperature=0)
        assert type(model).__name__ == "ChatAnthropic" and model.model == "claude-x" and model.temperature is None
        cm_audit.record_audit(thread_id="t", agent="risk", action="judge_plans", record="r", outcome="ok")
    assert cm_llm.ChatXAI is original and cm_audit.audit_path is original_path
    assert json.loads((tmp_path / "cm.jsonl").read_text().splitlines()[0])["agent"] == "risk"
    built = cm.cm_settings(s, "syn.svc.change_agents", "pw2")
    assert built.xai_model == "claude-x" and built.xai_api_key == "k"


def test_use_llm_keeps_xai_and_refuses_other_providers(tmp_path):
    from cm_agents import llm as cm_llm

    with cm.use_llm(env(XAI_API_KEY="xk", XAI_MODEL="grok"), audit=tmp_path / "cm.jsonl") as provider:
        assert provider == "xai" and cm_llm.ChatXAI.__name__ == "ChatXAI"
    with pytest.raises(settings.SettingsError, match="cannot use"):
        with cm.use_llm(env(LLM_PROVIDER="gemini", LLM_MODEL="g", LLM_API_KEY="k")):
            pass


def test_the_change_settings_need_no_admin_login():
    s = settings.Settings(PDI, {"LLM_API_KEY": "k", "LLM_MODEL": "claude-x"})      # no SN_ADMIN_* at all
    built = cm.cm_settings(s, "syn.svc.e2e_change", "pw2")
    assert built.sn_admin_user == "" and built.sn_agent_user == "syn.svc.e2e_change"
