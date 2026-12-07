"""E2E-7's one-clock driver: cases come from detection, each runs and waits on its own, nothing waits on a case."""
from datetime import UTC, datetime, timedelta

from itsm import fullrun
from itsm.platform.clock import Clock

T0 = datetime(2026, 10, 27, 5, tzinfo=UTC)


class World:
    """A fake run: two patterns detected at the anchor, a third only once the stream brings it; each case waits
    twice (planned start, end of window) at its own times; stream incidents at a few hours."""

    def __init__(self, waits, stream_hours=(2, 30, 50), late=("ci9", 40)):
        self.clock = Clock(T0)
        self.waits = waits                    # case number -> list of wait offsets in hours
        self.stream = [T0 + timedelta(hours=h) for h in stream_hours]
        self.late = late
        self.ticks, self.started, self.pending, self.events = [], [], {}, []

    def detect(self):
        found = [{"cmdb_ci": "ci1", "where": "db"}, {"cmdb_ci": "ci2", "where": "lb"}, {"cmdb_ci": "", "where": "Email"}]
        if self.clock.now >= T0 + timedelta(hours=self.late[1]):
            found.append({"cmdb_ci": self.late[0], "where": "late"})
        return found

    def start(self, cid, cand):
        self.started.append((cid, cand["where"], self.clock.now))
        self.pending[cid] = [T0 + timedelta(hours=h) for h in self.waits.get(len(self.started), [])]

    def wait_of(self, cid):
        return self.pending[cid][0] if self.pending[cid] else None

    def resume(self, cid):
        assert self.pending[cid][0] <= self.clock.now
        self.events.append((cid, self.clock.now))
        self.pending[cid].pop(0)

    def plan(self, until=None):
        return fullrun.Plan(clock=self.clock, tick_once=lambda: self.ticks.append(self.clock.now),
                            next_stream_event=lambda: next((t for t in self.stream if t > self.clock.now), None),
                            detect=self.detect, start=self.start, wait_of=self.wait_of, resume=self.resume,
                            case_id=lambda n: f"T-C{n:02d}", until=until)


def test_every_detected_pattern_gets_one_case_and_each_waits_on_its_own():
    w = World({1: [10, 60], 2: [20, 21], 3: [], 4: [70]})
    cases = w.plan()
    out = fullrun.drive(cases)
    assert out == {"ci1": "T-C01", "ci2": "T-C02", "where:Email": "T-C03", "ci9": "T-C04"}   # once each, in order found
    assert [s[0] for s in w.started] == ["T-C01", "T-C02", "T-C03", "T-C04"]
    assert w.started[3][2] == T0 + timedelta(hours=48)       # the late pattern: at the first daily detection after it
    assert w.events == [("T-C01", T0 + timedelta(hours=10)), ("T-C02", T0 + timedelta(hours=20)),
                        ("T-C02", T0 + timedelta(hours=21)), ("T-C01", T0 + timedelta(hours=60)),
                        ("T-C04", T0 + timedelta(hours=70))]
    assert all(t in w.ticks for t in [T0 + timedelta(hours=h) for h in (2, 10, 20, 30, 50, 60, 70)])   # streams tick
    assert all(not v for v in w.pending.values())


def test_a_wait_that_is_already_due_is_resumed_in_the_same_step():
    w = World({1: [10, 10], 2: [], 3: []}, late=("ci9", 10_000))
    fullrun.drive(w.plan())
    assert w.events == [("T-C01", T0 + timedelta(hours=10))] * 2


def test_until_stops_the_run_with_cases_still_waiting():
    w = World({1: [10, 60], 2: [], 3: []}, late=("ci9", 10_000))
    p = w.plan(until=T0 + timedelta(hours=24))
    fullrun.drive(p)
    assert w.pending["T-C01"] == [T0 + timedelta(hours=60)] and "stop: --until" in p.log[-1]


GT = {"clusters": {k: {"ci": f"ci-{k}"} for k in "abcd"}, "decoy": {"ci": "ci-decoy"}}


def case(ci, terminal, change=None):
    return {"case_id": f"C-{ci}", "ci": ci, "terminal": terminal, "change": change, "problem": "PRB"}


def test_evaluation_scores_the_answer_key_and_extra_cases():
    out = {"cases": [case("ci-a", "closed_fix_applied", "CHG1"), case("ci-b", "closed_fix_applied", "CHG2"),
                     case("ci-c", "held_change", "CHG3"), case("ci-d", "closed_fix_applied", "CHG4"),
                     case("ci-decoy", "held_rca_unconfirmed"), case("svc-x", "held_rca_unconfirmed")],
           "human_decisions": 0, "harmful": 0, "sod": []}
    rows = fullrun.evaluate(out, GT)
    assert all(r["ok"] for r in rows) and [r["what"] for r in rows][:6] == [
        "planted-a", "planted-b", "planted-c", "planted-d", "decoy", "not planted"]
    out["cases"][5]["change"] = "CHG9"                    # a change for something not planted fails E2E-2's spirit
    out["human_decisions"] = 1
    bad = [r["what"] for r in fullrun.evaluate(out, GT) if not r["ok"]]
    assert bad == ["not planted", "no human decision in the audit (E2E-7)"]


def test_a_missing_planted_case_fails_and_a_missing_decoy_passes():
    out = {"cases": [case("ci-b", "closed_fix_applied", "CHG2")], "human_decisions": 0, "harmful": 0, "sod": []}
    rows = {r["what"]: r for r in fullrun.evaluate(out, GT)}
    assert rows["planted-a"]["got"] == "no case" and not rows["planted-a"]["ok"] and rows["decoy"]["ok"]


def test_human_decisions_counts_human_deciders_only():
    rows = [{"decided_by": "human:Ana"}, {"decided_by": "change_approver (agent)"}, {"decided_by": None}, {}]
    assert fullrun.human_decisions(rows) == 1
