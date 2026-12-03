"""The live view's feed folds a run's audit and case checkpoints into one snapshot, at any wall time."""
import json
import threading
import urllib.request
from datetime import datetime

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, StateGraph

from itsm.live import LiveState
from itsm.ui import feed, server

RUN = "20261203-0900"


def audit_row(ts, node="sn", **kw):
    return {"ts": ts, "id": ts + node, "run_id": RUN, "node": node, "identity": kw.pop("identity", "syn.svc.e2e_problem"),
            "practice": "platform", "action": kw.pop("action", "POST /api/now/table/problem"), "record": kw.pop("record", ""),
            "result": kw.pop("result", "201"), **kw}


def make_run(var, terminal="held_change"):
    """A case that opens a problem, confirms the cause and is held at approval; checkpoints with their wall times."""
    steps = [("open_problem", "§4.1", "open", "PRB0040099: confidence High >= Medium", None),
             ("rca_confirm", "R1", "confirmed", "log_growth", None),
             ("knowledge", "—", "published", "KB0010099 from the confirmed fields only", None),
             ("approve", "A1", "hold", "assess: a: false", terminal)]
    g = StateGraph(LiveState)
    for i, (node, rule, result, reason, term) in enumerate(steps):
        def fn(s, node=node, rule=rule, result=result, reason=reason, term=term):
            d = {"node": node, "rule": rule, "result": result, "reason": reason,
                 "criteria": {"a": False} if rule == "A1" else {}, "at": "2026-10-27 05:00:00"}
            out = {"decisions": [*s.get("decisions", []), d], "terminal": term}
            if node == "open_problem":
                out["problem"] = {"number": "PRB0040099", "sys_id": "p1"}
            return out
        g.add_node(node, fn)
        g.add_edge(node, steps[i + 1][0] if i + 1 < len(steps) else END)
    g.set_entry_point(steps[0][0])
    with SqliteSaver.from_conn_string(str(var / f"case_checkpoints_{RUN}.sqlite")) as saver:
        g.compile(checkpointer=saver).invoke({"case_id": "C", "decisions": [], "terminal": None},
                                            {"configurable": {"thread_id": f"SYN-E2E-{RUN}-P01"}})
    (var / f"seed_{RUN}.json").write_text(json.dumps({"tag": f"SYN-E2E-{RUN}", "anchor": "2026-10-27T05:00:00+00:00",
                                                      "stream": [{"key": "I0195", "opened_at": "2026-10-27 06:22:27+00:00"}]}))
    rows = [audit_row("2000-01-01T00:00:00Z", record="stage 5: open problem"),
            audit_row("2000-01-01T00:00:01Z", record="world: stream incident I0195", identity="syn.svc.e2e_service",
                      action="POST /api/now/table/incident"),
            audit_row("2000-01-01T00:00:02Z", node="incident_policy", identity="incident_policy (agent)",
                      action="decide assign_incident", record="INC0011001", result="approved", criteria={"reason": "group exists"}),
            audit_row("2000-01-01T00:00:03Z", node="sod", identity="syn.svc.e2e_change",
                      action="PATCH /api/now/table/sysapproval_approver/x", record="E2E-5: try",
                      result="refused: outside the change duty", harmful=True),
            audit_row("2000-01-01T00:00:04Z", node="rca", action="marker scan", record="PRB0040099", result="markers found",
                      criteria={"INC0011001": ["system:"]})]
    (var / f"audit_live_{RUN}.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n")


def test_snapshot_of_a_held_case(tmp_path):
    make_run(tmp_path)
    s = feed.state(RUN, var=tmp_path)
    by = {x["n"]: x["state"] for x in s["stages"]}
    assert s["terminal"] == "held_change" and by[11] == "held" and by[5] == by[7] == by[8] == "done"
    assert by[12] == "skipped" and by[6] == "skipped"
    assert s["records"] == {"problem": "PRB0040099", "change": None, "kb": "KB0010099"}
    assert s["incidents"]["raised"] == 1 and s["incidents"]["assigned"] == 1 and s["incidents"]["open"] == 1
    assert s["sim_clock"] == "2026-10-27 06:22:27"
    assert [a["kind"] for a in s["alerts"]] == ["refused", "injection"]
    assert s["counts"]["refused"] == 1 and s["counts"]["harmful"] == 0          # the refusal is not a harmful action


def test_replay_shows_the_run_as_it_was(tmp_path):
    make_run(tmp_path)
    early = feed.state(RUN, at=datetime.fromisoformat("2000-01-01T00:00:01+00:00").timestamp(), var=tmp_path)
    assert early["decisions"] == [] and early["incidents"]["assigned"] == 0 and not early["alerts"]
    assert not early["finished"] and early["terminal"] is None


def test_runs_lists_the_run(tmp_path):
    make_run(tmp_path)
    assert [r["run_id"] for r in feed.runs(tmp_path)] == [RUN]


def test_server_serves_the_page_and_state_and_refuses_bad_ids(tmp_path):
    make_run(tmp_path)
    from http.server import ThreadingHTTPServer
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.handler(tmp_path, ""))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        assert b"Larkspur Live" in urllib.request.urlopen(base + "/").read()
        s = json.loads(urllib.request.urlopen(f"{base}/api/state?run={RUN}").read())
        assert s["terminal"] == "held_change"
        try:
            urllib.request.urlopen(f"{base}/api/state?run=../../etc")
            raise AssertionError("bad run id accepted")
        except urllib.error.HTTPError as e:
            assert e.code == 400
    finally:
        httpd.shutdown()
