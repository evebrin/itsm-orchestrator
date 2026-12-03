"""Operator actions: only for a case in the right state, only two fields, and only from the page itself."""
import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from itsm import operator
from itsm.platform import sod
from itsm.platform.audit import Audit
from itsm.platform.sn import SNClient
from itsm.ui import server
from tests.unit.fake_instance import FakeInstance

PDI = "https://dev000001.service-now.com"
HELD = {"terminal": "held_change", "change": {"sys_id": "chg1", "number": "CHG1"},
        "decisions": [{"node": "approve", "rule": "A1", "result": "hold", "reason": "assess: c: false",
                       "criteria": {"a": True, "b": True, "c": False, "h": None}}]}
DEPLOYED = {"terminal": None, "change": {"sys_id": "chg1", "number": "CHG1"},
            "decisions": [{"node": "go_no_go", "rule": "G1", "result": "go"}, {"node": "deploy", "rule": "—", "result": "verified"}]}


def test_resubmit_applies_only_to_a_change_held_by_a1_and_names_what_held_it():
    assert operator.held_by_a1(HELD) == ["c", "h"]
    with pytest.raises(operator.OperatorError, match="not a change held at approval"):
        operator.held_by_a1({**HELD, "decisions": [{"node": "rca_confirm", "rule": "R1", "result": "hold"}],
                             "terminal": "held_rca_unconfirmed"})
    with pytest.raises(operator.OperatorError, match="not held by rule A1"):
        operator.held_by_a1({**HELD, "decisions": [{"node": "approve", "rule": "§5.5", "result": "held", "criteria": {}}]})


def test_rollback_applies_only_to_a_deployed_change_still_in_its_window():
    operator.deployed_in_window(DEPLOYED)
    with pytest.raises(operator.OperatorError, match="nothing is deployed"):
        operator.deployed_in_window(HELD | {"terminal": None})
    with pytest.raises(operator.OperatorError, match="has ended"):
        operator.deployed_in_window({**DEPLOYED, "terminal": "closed_fix_applied"})
    with pytest.raises(operator.OperatorError, match="already requested"):
        operator.deployed_in_window({**DEPLOYED, "decisions": DEPLOYED["decisions"] + [{"node": "rollback", "result": "requested"}]})


def test_the_operator_writes_two_fields_of_a_change_and_nothing_else(tmp_path):
    inst = FakeInstance({"change_request": [{"sys_id": "chg1"}]})
    op = SNClient(PDI, "op", "pw", identity="syn.svc.e2e_operator", audit=Audit(tmp_path / "a.jsonl"), session=inst,
                  duty="operator")
    operator._patch(op, "chg1", {"backout_plan": "x", "work_notes": "y"}, "t")
    assert inst.tables["change_request"][0]["backout_plan"] == "x"
    with pytest.raises(operator.OperatorError, match="may not write"):
        operator._patch(op, "chg1", {"state": "-1"}, "t")
    with pytest.raises(sod.DutyError):
        op.update("sysapproval_approver", "a1", {"state": "approved"}, purpose="t")
    assert inst.tables["change_request"][0].get("state") is None


def test_empty_requests_are_refused_before_anything_is_read():
    with pytest.raises(operator.OperatorError, match="who is asking"):
        operator.resubmit("20261202-2138", "planted-a", "plan", " ")
    with pytest.raises(operator.OperatorError, match="reason is empty"):
        operator.request_rollback("20261202-2138", "planted-a", "", "Ana")


@pytest.fixture
def srv(tmp_path, monkeypatch):
    started = []
    monkeypatch.setattr(server.subprocess, "Popen", lambda cmd, **kw: started.append(cmd) or type(
        "P", (), {"stdin": type("S", (), {"write": lambda self, x: None, "close": lambda self: None})()})())
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.handler(tmp_path, ""))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}", started
    httpd.shutdown()


def post(base, body, origin=None, ctype="application/json"):
    req = urllib.request.Request(base + "/api/action", data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": ctype, "Origin": origin or base})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, None


def test_actions_start_the_operator_command_only_from_the_page(srv):
    base, started = srv
    ok = {"action": "rollback", "run": "20261202-2138", "case": "planted-a", "by": "Ana Ruiz", "reason": "error rate up"}
    assert post(base, ok, origin="http://evil.example")[0] == 403                    # another site cannot ask
    assert post(base, ok, ctype="text/plain")[0] == 403                              # nor a plain form post
    assert post(base, {**ok, "by": ""})[0] == 400 and post(base, {**ok, "action": "approve"})[0] == 400
    assert post(base, {**ok, "run": "../x"})[0] == 400 and not started
    status, out = post(base, ok)
    assert status == 202 and started == [[server.sys.executable, "-m", "itsm", "operator", "rollback", "--run-id",
                                          "20261202-2138", "--case", "planted-a", "--by", "Ana Ruiz", "--reason", "error rate up"]]
