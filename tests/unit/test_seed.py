import json

import pytest
from dotenv import dotenv_values

from itsm.data import load
from itsm.data.generate import plan
from itsm.platform.audit import Audit
from itsm.platform.sn import SNClient
from itsm.probes import APPROVER_GROUPS, ROLES
from tests.unit.fake_instance import FakeInstance
from tests.unit.fakes import FakeResp

PDI = "https://dev000001.service-now.com"
RUN = "20261119-1530"


def larkspur_instance(drop_ci=None):
    p = plan()
    cis = sorted({r["cmdb_ci"] for r in p["incidents"] if r["cmdb_ci"]} - {drop_ci})
    groups = sorted({r["assignment_group"] for r in p["incidents"]} | set(APPROVER_GROUPS) | set(load.LARKSPUR_GROUPS))
    return FakeInstance({
        "cmdb_ci": [{"sys_id": f"ci{i}", "name": n} for i, n in enumerate(cis)],
        "cmdb_ci_service": [{"sys_id": f"svc{i}", "name": n}
                            for i, n in enumerate(sorted({r["service"] for r in p["incidents"] if r["service"]}))],
        "sys_user_group": [{"sys_id": f"g{i}", "name": n} for i, n in enumerate(groups)],
        "sys_user": [{"sys_id": f"u{i}", "user_name": n} for i, n in enumerate(sorted({r["caller"] for r in p["incidents"]}))]
                    + [{"sys_id": "admin", "user_name": "admin"}],
        "sys_user_role": [{"sys_id": f"r-{n}", "name": n} for n in sorted({x for v in ROLES.values() for x in v})],
        "sys_choice": [{"name": "incident", "element": "state", "label": "Resolved", "value": "6", "inactive": "false"},
                       {"name": "incident", "element": "close_code", "label": "Workaround provided", "value": "Workaround provided",
                        "inactive": "false"},
                       {"name": "incident", "element": "close_code", "label": "Solution provided", "value": "Solution provided",
                        "inactive": "false"}],
        # records this project did not create, one of them with a look-alike tag
        "incident": [{"sys_id": "other1", "correlation_id": "SYN-INC-0001"},
                     {"sys_id": "other2", "correlation_id": f"SYN-E2E-{RUN}0"}],
        "kb_knowledge": [{"sys_id": "kb1", "short_description": "Someone else's article"}],
    })


def admin_for(instance, tmp_path):
    return SNClient(PDI, "admin", "pw", identity="admin", audit=Audit(tmp_path / "a.jsonl"), session=instance)


def test_seed_check_and_teardown_leave_nothing_and_touch_nothing_else(tmp_path, capsys):
    inst, env = larkspur_instance(), tmp_path / ".env"
    env.write_text("SN_INSTANCE_URL=https://dev000001.service-now.com\nSN_ADMIN_PASSWORD=pw\n")
    admin = admin_for(inst, tmp_path)
    m = load.seed(admin, RUN, env_path=env, var=tmp_path / "var")

    history = [r for r in plan()["incidents"] if r["phase"] == "history"]
    ours = inst.rows("incident", f"correlation_id=SYN-E2E-{RUN}")
    assert len(ours) == len(history) == len(m["incidents"]) and m["complete"]
    assert all(r["state"] == "6" and r["close_notes"] and r["opened_at"] for r in ours)
    assert all(ok for _, ok, _ in load.check(admin, RUN, var=tmp_path / "var"))

    users = inst.rows("sys_user", "user_nameSTARTSWITHsyn.svc.e2e_")
    duties = ("approver", "change", "incident", "operator", "problem", "service")
    assert sorted(u["user_name"] for u in users) == [f"syn.svc.e2e_{d}" for d in duties]
    assert all(u["web_service_access_only"] == "true" for u in users)
    approver = next(u for u in users if u["user_name"].endswith("approver"))
    assert len(inst.rows("sys_user_grmember", f"user={approver['sys_id']}")) >= len(APPROVER_GROUPS)

    saved = dotenv_values(env)
    assert saved["SN_ADMIN_PASSWORD"] == "pw" and saved["SN_APPROVER_USER"] == "syn.svc.e2e_approver"
    assert saved["SN_USER"] == "syn.svc.e2e_service" and saved["SN_PASSWORD"]          # the runtime service account
    assert saved["SN_APPROVER_PASSWORD"] and saved["SN_APPROVER_PASSWORD"] not in capsys.readouterr().out
    assert saved["SN_APPROVER_PASSWORD"] not in (tmp_path / "a.jsonl").read_text()
    assert saved["SN_APPROVER_PASSWORD"] not in (tmp_path / "var" / f"seed_{RUN}.json").read_text()

    out = load.teardown(admin, RUN, var=tmp_path / "var")
    assert not any(out["left"].values()) and all(out["untagged_unchanged"].values())
    assert out["deleted"]["incident"] == len(history) and out["deleted"]["sys_user"] == 6
    assert [r["sys_id"] for r in inst.tables["incident"]] == ["other1", "other2"]   # look-alike tag untouched
    assert not inst.rows("sys_user_has_role") and not inst.rows("sys_user_grmember")
    assert (tmp_path / "var" / f"seed_{RUN}.torn-down.json").exists()


def test_add_identity_to_a_run_seeded_without_it(tmp_path):
    inst = larkspur_instance()
    admin = admin_for(inst, tmp_path)
    env, var = tmp_path / ".env", tmp_path / "var"
    env.write_text("SN_ADMIN_PASSWORD=pw\n")
    load.seed(admin, RUN, env_path=env, var=var)
    m = json.loads((var / f"seed_{RUN}.json").read_text())   # as a run seeded before the change identity existed
    change = m["identities"].pop("change")
    (var / f"seed_{RUN}.json").write_text(json.dumps(m))
    for table, ids in (("sys_user_has_role", change["roles"]), ("sys_user", [change["sys_id"]])):
        inst.tables[table] = [r for r in inst.tables[table] if r["sys_id"] not in ids]
    ident = load.add_identity(admin, RUN, "change", env_path=env, var=var)
    assert ident["user"] == "syn.svc.e2e_change" and len(ident["roles"]) == len(ROLES["change"])
    assert dotenv_values(env)["SN_CHANGE_USER"] == "syn.svc.e2e_change" and dotenv_values(env)["SN_CHANGE_PASSWORD"]
    assert json.loads((var / f"seed_{RUN}.json").read_text())["identities"]["change"]["sys_id"] == ident["sys_id"]
    with pytest.raises(load.SeedError, match="already has"):
        load.add_identity(admin, RUN, "change", env_path=env, var=var)
    inst.tables["sys_ws_definition"] = [{"sys_id": "ws1", "name": load.STATE_API}, {"sys_id": "ws2", "name": "Someone's API"}]
    inst.tables["sys_ws_operation"] = [{"sys_id": "op1", "web_service_definition.name": load.STATE_API}]
    out = load.teardown(admin, RUN, var=var, state_api=True)
    assert out["deleted"]["sys_user"] == 6 and out["deleted"]["sys_ws_definition"] == 1 and out["left"]["sys_ws_definition"] == 0
    assert [r["sys_id"] for r in inst.tables["sys_ws_definition"]] == ["ws2"] and not inst.tables["sys_ws_operation"]


def test_a_run_is_seeded_once(tmp_path):
    inst = larkspur_instance()
    admin = admin_for(inst, tmp_path)
    load.seed(admin, RUN, env_path=tmp_path / ".env", var=tmp_path / "var")
    with pytest.raises(load.SeedError, match="seeded before"):
        load.seed(admin, RUN, env_path=tmp_path / ".env", var=tmp_path / "var")


def test_a_missing_larkspur_ci_stops_before_any_write_and_teardown_still_works(tmp_path):
    inst = larkspur_instance(drop_ci="syn-ful-db-prd-01")
    admin = admin_for(inst, tmp_path)
    with pytest.raises(load.SeedError, match="cmdb_ci rows not found"):
        load.seed(admin, RUN, env_path=tmp_path / ".env", var=tmp_path / "var")
    assert not [c for c in inst.calls if c[0] in ("POST", "PATCH", "DELETE")]
    m = json.loads((tmp_path / "var" / f"seed_{RUN}.json").read_text())
    assert not m["complete"] and not m["identities"]
    assert not any(load.teardown(admin, RUN, var=tmp_path / "var")["left"].values())


def test_run_ids_are_checked():
    with pytest.raises(load.SeedError):
        load.tag("../x")
    assert load.tag(RUN) == "SYN-E2E-20261119-1530"


def test_seed_dry_run_sends_no_request(monkeypatch, capsys):
    import requests

    from itsm import __main__ as cli

    def boom(*a, **k):
        raise AssertionError("a request was sent")
    monkeypatch.setattr(requests.Session, "request", boom)
    assert cli.main(["seed", "--run-id", RUN, "--dry-run"]) == 0
    assert "no request was sent" in capsys.readouterr().out


class Platform(FakeInstance):
    """As the shared PDI: a task's affected-CI rows go with the task and refuse a direct delete; an article's assist
    scan rows only lose their reference when it goes, and `refuse_scan` makes deleting them refused too."""
    refuse_scan = False

    def request(self, method, url, params=None, json=None, timeout=None):
        parts = url.split("/api/now/table/")[-1].split("?")[0].split("/")
        if method == "DELETE" and (parts[0] in ("task_ci", "chg_policy_applied")
                                   or (parts[0] == "kb_assist_scan_result" and self.refuse_scan)):
            self.calls.append((method, url, params, json, None))
            return FakeResp(403, {"error": "ACL"})
        out = super().request(method, url, params, json, timeout)
        if method == "DELETE" and parts[0] in ("change_request", "problem"):
            self.tables["task_ci"] = [r for r in self.tables.get("task_ci", []) if r["task"] != parts[1]]
            for r in self.tables.get("chg_policy_applied", []):     # platform history: the reference is cleared
                if r["change_request"] == parts[1]:
                    r["change_request"] = ""
        if method == "DELETE" and parts[0] == "kb_knowledge":
            for r in self.tables.get("kb_assist_scan_result", []):
                if r["knowledge_article"] == parts[1]:
                    r["knowledge_article"] = ""
        return out


def live_case_records(inst, tag):
    """What a live case leaves: a change with approvals and an affected CI, a problem with one, an article with scans."""
    case = f"{tag}-P01"
    inst.tables.update({
        "change_request": [{"sys_id": "chg1", "correlation_id": case}],
        "sysapproval_approver": [{"sys_id": f"ap{i}", "sysapproval": "chg1"} for i in range(3)],
        "chg_policy_applied": [{"sys_id": "pa1", "change_request": "chg1"}, {"sys_id": "pa2", "change_request": "chg1"}],
        "problem": [{"sys_id": "prb1", "correlation_id": case}],
        "task_ci": [{"sys_id": "tc1", "task": "chg1"}, {"sys_id": "tc2", "task": "prb1"}, {"sys_id": "tc3", "task": "other"}],
        "kb_knowledge": inst.tables["kb_knowledge"] + [{"sys_id": "kb9", "short_description": f"[{case}] Known error: x"}],
        "kb_assist_scan_result": [{"sys_id": "s1", "knowledge_article": "kb9"}, {"sys_id": "s2", "knowledge_article": "kb9"},
                                  {"sys_id": "s3", "knowledge_article": "kb1"}]})


@pytest.mark.parametrize("refuse_scan", [False, True])
def test_teardown_of_a_live_case_leaves_no_residue(tmp_path, refuse_scan):
    inst = Platform(larkspur_instance().tables)
    inst.refuse_scan = refuse_scan
    admin = admin_for(inst, tmp_path)
    load.seed(admin, RUN, env_path=tmp_path / ".env", var=tmp_path / "var")
    live_case_records(inst, f"SYN-E2E-{RUN}")
    out = load.teardown(admin, RUN, var=tmp_path / "var")
    assert not [c for c in inst.calls if c[0] == "DELETE" and ("/task_ci/" in c[1] or "/chg_policy_applied/" in c[1])]
    assert out["platform_history"] == {"chg_policy_applied": 2}                        # reported, kept, not residue
    assert [r["change_request"] for r in inst.tables["chg_policy_applied"]] == ["", ""]
    assert [r["sys_id"] for r in inst.tables["task_ci"]] == ["tc3"] and out["left"]["task_ci"] == 0
    assert out["left"]["sysapproval_approver"] == 0 and out["left"]["kb_knowledge"] == 0
    assert [r["sys_id"] for r in inst.tables["kb_knowledge"]] == ["kb1"]               # someone else's article stays
    if refuse_scan:     # reported, not fatal: the rest is still removed
        assert out["refused"] == {"kb_assist_scan_result": 2} and out["left"]["kb_assist_scan_result"] == 0
        assert [r["knowledge_article"] for r in inst.tables["kb_assist_scan_result"]] == ["", "", "kb1"]
        assert out["left"]["sys_user"] == 0 and out["left"]["incident"] == 0
    else:
        assert out["refused"] == {} and out["deleted"]["kb_assist_scan_result"] == 2
        assert [r["sys_id"] for r in inst.tables["kb_assist_scan_result"]] == ["s3"]
        assert not any(out["left"].values())


@pytest.mark.parametrize("refused,code", [({}, 0), ({"kb_assist_scan_result": 2}, 1)])
def test_a_refused_delete_makes_the_teardown_incomplete(monkeypatch, capsys, refused, code):
    import argparse

    from itsm import __main__ as cli

    monkeypatch.setattr(cli, "_admin", lambda: None)
    monkeypatch.setattr(load, "teardown", lambda admin, run_id, state_api=False: {
        "deleted": {}, "refused": refused, "left": {"incident": 0}, "untagged_unchanged": None})
    assert cli.cmd_teardown(argparse.Namespace(run_id=RUN, state_api=False)) == code
    assert ("TEARDOWN OK" if code == 0 else "TEARDOWN INCOMPLETE") in capsys.readouterr().out
