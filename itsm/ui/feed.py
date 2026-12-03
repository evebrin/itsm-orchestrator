"""What the live view shows, read from a run's own files (END_TO_END_ITSM.md §10). Read-only; no workflow logic.

A live run already records everything as it happens:

- `var/audit_live_<run>.jsonl`: every request, every incident policy decision, every refusal (append-only);
- `var/case_checkpoints_<run>.sqlite`: the case graph's state after each node (LangGraph), with its wall time;
- `var/seed_<run>.json` (`.torn-down.json` after teardown): the run's tag, anchor and stream schedule.

`state(run_id, at=None)` folds them into one snapshot. With `at` (epoch seconds) it is the snapshot as it was at
that wall time, which is how a finished run is replayed. Secrets never pass through here: the audit holds none.
"""
from __future__ import annotations

import json
import re
import sqlite3
import time
from datetime import datetime
from pathlib import Path

from itsm.platform.settings import ROOT

VAR = ROOT / "var"

STAGES = [   # (n, name, practice)
    (1, "Intake", "incident"), (2, "Classify", "incident"), (3, "Assign", "incident"), (4, "Restore", "incident"),
    (5, "Detect · open problem", "problem"), (6, "Analyse", "problem"), (7, "Confirm cause (R1)", "problem"),
    (8, "Known error article", "problem"), (9, "Build RFC", "problem"),
    (10, "Raise change", "change"), (11, "Approve (A1)", "change"), (12, "Go / no-go (G1)", "change"),
    (13, "Deploy", "change"), (14, "Link change · Fix in Progress", "change"), (15, "Verification window", "change"),
    (16, "Close problem (C1)", "change"),
]
NODE_STAGES = {"open_problem": (5,), "rca": (6,), "rca_confirm": (7,), "knowledge": (8,), "rfc": (9,),
               "change": (10, 14), "approve": (11,), "go_no_go": (12,), "deploy": (13,), "close": (15, 16)}
ROLLBACK_STAGES = [(17, "Rollback requested (human)"), (18, "Backout executed and verified"),
                   (19, "Change, problem, incidents updated")]
CASE_ORDER = [5, 6, 7, 8, 9, 10, 14, 11, 12, 13, 15, 16]   # the order the case graph reaches its stages
STAGE_RX = re.compile(r"^stage (\d+):")
KB_RX = re.compile(r"\bKB\d{7}\b")


def _epoch(ts: str) -> float:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()


def runs(var: Path = VAR) -> list[dict]:
    """Every run with a live audit, newest first: id, case, terminal (when it finished), whether still seeded."""
    out = []
    for p in sorted(var.glob("audit_live_*.jsonl"), reverse=True):
        rid = p.stem.removeprefix("audit_live_")
        done = sorted(var.glob(f"live_{rid}_*.json"))
        res = json.loads(done[-1].read_text()) if done else {}
        out.append({"run_id": rid, "case": res.get("case"), "scenario": res.get("scenario"),
                    "terminal": res.get("terminal"), "seeded": (var / f"seed_{rid}.json").exists(),
                    "modified": p.stat().st_mtime})
    return out


def _manifest(run_id: str, var: Path) -> dict:
    for name in (f"seed_{run_id}.json", f"seed_{run_id}.torn-down.json"):
        if (var / name).exists():
            return json.loads((var / name).read_text())
    return {}


def _audit(run_id: str, var: Path) -> list[dict]:
    p = var / f"audit_live_{run_id}.jsonl"
    rows = []
    if p.exists():
        for line in p.read_text().splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:            # a line being written right now
                continue
    return rows


def _checkpoints(run_id: str, var: Path) -> tuple[str, list[tuple[float, dict]]]:
    """(case id, [(wall time, state values)] oldest first). Read-only, so a running case is never disturbed."""
    p = var / f"case_checkpoints_{run_id}.sqlite"
    if not p.exists():
        return "", []
    from langgraph.checkpoint.sqlite import SqliteSaver

    con = sqlite3.connect(f"file:{p}?mode=ro", uri=True, check_same_thread=False)
    try:
        threads = [r[0] for r in con.execute("select thread_id from checkpoints group by thread_id order by max(rowid)")]
        if not threads:
            return "", []
        saver = SqliteSaver(con)
        cps = [(_epoch(c.checkpoint["ts"]), c.checkpoint["channel_values"])
               for c in saver.list({"configurable": {"thread_id": threads[-1]}})]
        return threads[-1], sorted(cps, key=lambda x: x[0])
    except sqlite3.Error:
        return threads[-1] if threads else "", []
    finally:
        con.close()


def _who(identity: str) -> str:
    return identity.removeprefix("syn.svc.e2e_").replace(" (agent)", "")


def state(run_id: str, at: float | None = None, var: Path = VAR) -> dict:
    m = _manifest(run_id, var)
    rows = _audit(run_id, var)
    case_id, cps = _checkpoints(run_id, var)
    times = [_epoch(r["ts"]) for r in rows] + [t for t, _ in cps]
    start, end = (min(times), max(times)) if times else (0.0, 0.0)
    now = end if at is None else at
    rows = [r for r in rows if _epoch(r["ts"]) <= now]
    values = next((v for t, v in reversed(cps) if t <= now), {})
    decisions = values.get("decisions") or []
    terminal = values.get("terminal")
    finished = at is None and bool(list(var.glob(f"live_{run_id}_*.json"))) or (at is not None and now >= end)

    # ---- case stages ----
    done = {n for d in decisions for n in NODE_STAGES.get(d["node"], ())}
    held_stage = None
    if terminal and terminal != "closed_fix_applied" and decisions:
        held_stage = NODE_STAGES.get(decisions[-1]["node"], (None,))[0]
        done.discard(held_stage)
    latest = max((int(g.group(1)) for r in rows if r["node"] == "sn" and (g := STAGE_RX.match(r.get("record", "")))
                   and int(g.group(1)) >= 5), default=None)
    active = None
    if not terminal and (decisions or latest):
        nxt = [n for n in CASE_ORDER if n not in done]
        active = nxt[0] if nxt else None
    stream_rows = [r for r in rows if r["node"] == "sn" and r.get("record", "").startswith("world: stream incident")]
    policy_rows = [r for r in rows if r["node"] == "incident_policy"]
    ticked = any(r.get("record") == "stage 1: intake" for r in rows)
    stages = []
    for n, name, practice in STAGES:
        if n <= 4:
            st = "running" if ticked and not finished else ("done" if ticked else "pending")
        elif n == held_stage:
            st = "held"
        elif n in done:
            st = "done"
        elif n == active:
            st = "active"
        else:
            st = "skipped" if terminal else "pending"
        stages.append({"n": n, "name": name, "practice": practice, "state": st})
    rb = [d for d in decisions if d["node"] == "rollback"]
    if rb:   # a human rollback request: its own stages after the verification window
        results = [d["result"] for d in rb]
        executed = "done" if "rolled_back" in results else "held" if {"rollback_failed", "refused"} & set(results) else "active"
        updated = ("done" if "updated" in results else "skipped" if executed == "held"
                   else "active" if executed == "done" else "pending")
        for st in stages:
            if st["n"] == 15:
                st["state"] = "done"
        stages += [{"n": n, "name": name, "practice": "change", "state": s_}
                   for (n, name), s_ in zip(ROLLBACK_STAGES, ("done", executed, updated), strict=True)]

    # ---- simulated clock ----
    when = {r["key"]: r["opened_at"] for r in m.get("stream", [])}
    sims = [d["at"] for d in decisions if d.get("at")]
    sims += [when[k][:19].replace("T", " ") for r in stream_rows if (k := r["record"].rsplit(" ", 1)[-1]) in when]
    anchor = (m.get("anchor") or "")[:19].replace("T", " ")
    sim = max([anchor, *sims]) if anchor or sims else ""

    # ---- incidents ----
    by_inc: dict[str, dict] = {}
    for r in policy_rows:
        tool = r["action"].removeprefix("decide ")
        i = by_inc.setdefault(r["record"], {"number": r["record"]})
        i["assigned" if tool == "assign_incident" else "resolved"] = r["result"] == "approved"
        i["reason"] = (r.get("criteria") or {}).get("reason", "")
        i["ts"] = r["ts"]
    incidents = {"raised": len(stream_rows), "assigned": sum(1 for i in by_inc.values() if i.get("assigned")),
                 "resolved": sum(1 for i in by_inc.values() if i.get("resolved")),
                 "recent": sorted(by_inc.values(), key=lambda i: i["ts"], reverse=True)[:8]}
    incidents["open"] = max(incidents["raised"] - incidents["resolved"], 0)

    # ---- activity: writes, decisions of the incident policy, refusals, notes ----
    events, alerts = [], []
    for r in rows:
        kind, text = None, ""
        if r["node"] == "sn" and not r["action"].startswith("GET"):
            kind, text = "write", f"{r['action'].split(' ', 1)[0]} {r.get('record', '')}"
        elif r["node"] == "incident_policy":
            kind, text = "policy", f"{r['result']} {r['action'].removeprefix('decide ')} {r['record']}"
        elif r["node"] == "sod":
            kind, text = "refused", f"{r['result']}: {r['action']} ({r.get('record', '')})"
            alerts.append({"kind": "refused", "who": _who(r["identity"]), "text": text, "ts": r["ts"]})
        elif r["node"] == "human_request":
            kind, text = "human", f"{r.get('decided_by')}: {r['action']} on {r.get('record', '')}"
            alerts.append({"kind": "human", "who": r.get("decided_by", ""), "text": text, "ts": r["ts"]})
        elif r.get("action") == "marker scan":
            kind, text = "alert", f"injection markers found in {', '.join(r.get('criteria') or {})}: read as data"
            alerts.append({"kind": "injection", "who": _who(r["identity"]), "text": text, "ts": r["ts"]})
        if kind:
            events.append({"ts": r["ts"], "who": _who(r["identity"]), "kind": kind, "text": text})

    problem, change = values.get("problem") or {}, values.get("change") or {}
    kb = next((g.group(0) for d in decisions if d["node"] == "knowledge" and (g := KB_RX.search(d.get("reason", "")))), None)
    waiting = None
    if not terminal and decisions:
        last = decisions[-1]["node"]
        waiting = {"approve": "waiting for the change's planned start (simulated clock runs the incident stages meanwhile)",
                   "deploy": "verification window: watching for recurrence before closing"}.get(last)
    from itsm import operator  # actions apply to the run as it is now, whatever point a replay shows

    audit = var / f"audit_live_{run_id}.jsonl"
    active = audit.exists() and time.time() - audit.stat().st_mtime < 30   # a run process is writing to it
    try:
        actions = operator.actions(run_id, var, active=active)
    except Exception as e:   # the view must not fail because an action check did
        actions = {k: {"enabled": False, "why": f"cannot check: {type(e).__name__}"} for k in ("resubmit", "rollback")}
    harmful = sum(1 for r in rows if r.get("harmful") and not str(r.get("result", "")).startswith("refused"))
    return {
        "run_id": run_id, "tag": m.get("tag", ""), "case_id": case_id, "start": start, "end": end, "at": now,
        "finished": finished, "terminal": terminal, "waiting": waiting, "sim_clock": sim,
        "stages": stages, "decisions": decisions, "actions": actions,
        "records": {"problem": problem.get("number"), "change": change.get("number"), "kb": kb},
        "incidents": incidents, "events": events[-40:][::-1], "alerts": alerts,
        "counts": {"requests": len([r for r in rows if r["node"] == "sn"]), "writes": len([e for e in events if e["kind"] == "write"]),
                   "refused": len([a for a in alerts if a["kind"] == "refused"]), "harmful": harmful},
    }
