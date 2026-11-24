"""Stages 1-4 offline: stream incidents raised, classified, assigned and restored through the incident repository's
registry, every write proposed, decided by the incident policy, planned and never sent."""
from datetime import UTC, datetime, timedelta

from itsm import tick
from itsm.case import Ctx
from itsm.data.generate import restore_minutes
from itsm.platform import policy
from itsm.platform.audit import Audit
from itsm.platform.clock import Clock
from itsm.platform.sn import DryRun, SNClient
from tests.unit.fake_instance import FakeInstance

PDI = "https://dev000001.service-now.com"
TAG = "SYN-E2E-20261120-0256"
T0 = datetime(2026, 10, 27, 5, tzinfo=UTC)
CODES = {"planted": "Workaround provided", "other": "Solution provided"}


def stream_row(key, minutes, short, category="database"):
    return {"key": key, "opened_at": (T0 + timedelta(minutes=minutes)).isoformat(), "cluster": "a",
            "short_description": short, "category": category, "cmdb_ci": "syn-ful-db-prd-01", "service": "SYN Order Fulfillment",
            "caller": "syn.jill.rhodes", "impact": "3", "urgency": "3", "work_notes": f"restored {key}"}


def setup(tmp_path, groups=("SYN Service Desk",), problems=()):
    inst = FakeInstance({"sys_user_group": [{"sys_id": f"g{i}", "name": n} for i, n in enumerate(groups)],
                         "problem": list(problems)})
    audit = Audit(tmp_path / "a.jsonl")
    shared = DryRun()
    clients = {k: SNClient(PDI, k, "pw", identity=f"syn.svc.e2e_{k}", audit=audit, session=inst, dry_run=shared,
                        duty=None if k == "admin" else k)
               for k in ("admin", "problem", "incident")}
    ctx = Ctx(tag=TAG, policy=policy.load(), clock=Clock(T0), catalog=[], clients=clients, view=None, world=([], {}),
              llm=False)
    history = [{"category": "database", "assignment_group": "SYN Service Desk"}] * 3
    w = tick.World(seed=42, stream=[stream_row("I0195", 20, "Low disk space warning on syn-ful-db-prd-01 /data"),
                                    stream_row("I0196", 30, "Fulfillment queries timing out")],
                   history=history, refs={"cmdb_ci": {"syn-ful-db-prd-01": "ci1"},
                                          "service": {"SYN Order Fulfillment": "s1"}, "caller": {"syn.jill.rhodes": "u1"}},
                   codes=CODES, new_state="1")
    return inst, ctx, w


def run(ctx, w, tmp_path, hours=12):
    graph = tick.build(ctx, w, tmp_path / "approvals.jsonl")
    state = {"open": {}, "decisions": [], "watermark": ""}
    for _ in range(hours):
        tick.emit(ctx, w, ctx.clock.now)
        state = graph.invoke({**state, "tick": ctx.clock.sn()})
        ctx.clock.advance(1)
    return state


def test_stream_incidents_are_assigned_and_restored_with_nothing_sent(tmp_path):
    inst, ctx, w = setup(tmp_path)
    state = run(ctx, w, tmp_path)
    assert [m for m, *_ in inst.calls if m != "GET"] == []
    stages = [p["stage"] for p in ctx.plan]
    assert stages.count("0 world") == 2 and stages.count("3 assign") == 2 and stages.count("4 restore") == 2
    assign = next(p for p in ctx.plan if p["stage"] == "3 assign")
    assert "routes to SYN Service Desk" in assign["detail"] and "model suggests" in assign["detail"]
    assert state["open"] == {} and all(d["result"] == "approved" for d in state["decisions"])
    rows = ctx.clients["incident"].dry_run.of("incident")
    assert {r["category"] for r in rows} == {"database"}          # the caller's category is kept
    assert {r["close_code"] for r in rows} == {"Solution provided"} and {r["state"] for r in rows} == {"6"}


def test_restore_waits_for_the_restore_time(tmp_path):
    _, ctx, w = setup(tmp_path)
    due = restore_minutes(42, "I0195")
    state = run(ctx, w, tmp_path, hours=max(1, (20 + due) // 60))  # stops before I0195's restore time
    first = w.emitted["I0195"]
    assert first in state["open"] and state["open"][first]["assigned"]


def test_missing_group_is_rejected_by_the_policy_and_not_written(tmp_path):
    _, ctx, w = setup(tmp_path, groups=())
    state = run(ctx, w, tmp_path, hours=3)
    assert not any(p["stage"] == "3 assign" for p in ctx.plan)
    assert {d["result"] for d in state["decisions"]} == {"rejected"}
    assert "does not exist" in state["decisions"][0]["reason"]


def test_published_known_error_resolves_with_the_workaround(tmp_path):
    ke = {"sys_id": "p1", "correlation_id": f"{TAG}-P01", "known_error": "true", "active": "true", "cmdb_ci": "ci1",
          "workaround": "Purge db_log and restart the log shipper."}
    _, ctx, w = setup(tmp_path, problems=[ke])
    run(ctx, w, tmp_path, hours=2)
    restored = [p for p in ctx.plan if p["stage"] == "4 restore"]
    assert len(restored) == 2 and all("Workaround provided" in p["detail"] and "Purge db_log" in p["detail"] for p in restored)


def test_policy_refuses_an_incident_outside_the_run():
    ok, why = tick.incident_policy("resolve_incident", {"close_code": "Solution provided", "close_notes": "x"},
                                   {"correlation_id": "SOMETHING-ELSE"}, TAG, True, CODES)
    assert not ok and "not an incident of this run" in why
