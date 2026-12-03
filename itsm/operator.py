"""Operator actions from the live view: a person's requests, logged and labelled as human. The agents decide.

    python -m itsm operator resubmit --run-id <id> --case planted-a --by "Ana Ruiz" < backout_plan.txt
    python -m itsm operator rollback --run-id <id> --case planted-a --by "Ana Ruiz" --reason "error rate up"

- **resubmit**, for a case held at the approval step by rule A1: writes the new backout plan to the change's
  `backout_plan` with a work note, then continues the case (`itsm run --live --resume`). The approver agent
  re-reads the change from ServiceNow and runs A1 again; nothing here approves anything.
- **rollback**, for a case whose change was deployed and verified and which is still in its verification window:
  writes the request as a work note on the change. The deployment agent picks it up at the end of the window
  (`itsm.live`, `rollback`), checks it may act, executes the change's approved backout plan and verifies it.

Both go through the run's operator identity (`SN_OPERATOR_*`, seeded with `--add-identity operator`), whose client
may patch only `change_request`, and here only `backout_plan` and `work_notes`. Every request is an audit row with
`decided_by: human:<name>` in the run's live audit, which the live view shows.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from itsm import live
from itsm.case import CASE_NUMBERS, case_id_for
from itsm.data import load
from itsm.platform import settings
from itsm.platform.audit import Audit
from itsm.platform.settings import ROOT
from itsm.platform.sn import SNClient

FIELDS = frozenset({"backout_plan", "work_notes"})
A1_NAMES = {"a": "autonomy on, kill switch off", "b": "normal change, risk tier Low or Moderate", "c": "plans complete "
            "(deployment method; backout trigger and duration; success criteria)", "d": "no blocking conflict",
            "e": "not in a freeze, inside the window and lead time", "f": "problem Fix in Progress with a confirmed cause",
            "g": "at most 2 impacted services", "h": "caps not reached, circuit breaker closed",
            "i": "the fix is the catalog fix for the confirmed cause"}


class OperatorError(RuntimeError):
    """The request does not apply to the case as it is; nothing was written."""


def case_values(run_id: str, case_key: str, var: Path = ROOT / "var") -> dict:
    """The case graph's latest state for the case, read-only from its checkpoints."""
    from langgraph.checkpoint.sqlite import SqliteSaver

    p = var / f"case_checkpoints_{run_id}.sqlite"
    if not p.exists():
        raise OperatorError(f"run {run_id} has no case checkpoints")
    m = json.loads(load.manifest_path(run_id, var).read_text())
    con = sqlite3.connect(f"file:{p}?mode=ro", uri=True, check_same_thread=False)
    try:
        cp = SqliteSaver(con).get_tuple({"configurable": {"thread_id": case_id_for(m["tag"], case_key)}})
    finally:
        con.close()
    if cp is None:
        raise OperatorError(f"{case_key} has not run in {run_id}")
    return cp.checkpoint["channel_values"]


def held_by_a1(values: dict) -> list[str]:
    """The A1 criteria that held the case (false or not evaluated). Raises if the case is not held at approval."""
    if why := live.resumable(values):
        raise OperatorError(f"not a change held at approval: {why}")
    a1 = [d for d in values.get("decisions") or [] if d.get("rule") == "A1"]
    if not a1 or a1[-1]["result"] != "hold":
        raise OperatorError("the case was not held by rule A1")
    return [k for k, v in a1[-1]["criteria"].items() if v is not True]


def deployed_in_window(values: dict) -> None:
    """Raises unless the change was deployed and verified and the case is waiting in its verification window."""
    nodes = [(d.get("node"), d.get("result")) for d in values.get("decisions") or []]
    if ("deploy", "verified") not in nodes:
        raise OperatorError("nothing is deployed in this case: the change has not been deployed and verified")
    if values.get("terminal"):
        raise OperatorError(f"the case has ended ({values['terminal']}); a rollback now would need a new change")
    if any(n == "rollback" for n, _ in nodes):
        raise OperatorError("a rollback was already requested for this change")


def _operator(run_id: str, var: Path) -> tuple[SNClient, Audit, dict]:
    s = settings.load(required=("SN_INSTANCE_URL", "SN_OPERATOR_USER", "SN_OPERATOR_PASSWORD"))
    audit = Audit(var / f"audit_live_{run_id}.jsonl", run_id=run_id)
    op = SNClient(s.instance, s.get("SN_OPERATOR_USER"), s.get("SN_OPERATOR_PASSWORD"), identity=s.get("SN_OPERATOR_USER"),
                  audit=audit, secrets=s.secrets(), duty="operator")
    return op, audit, json.loads(load.manifest_path(run_id, var).read_text())


def _patch(op: SNClient, sys_id: str, payload: dict, purpose: str) -> None:
    extra = set(payload) - FIELDS
    if extra:
        raise OperatorError(f"the operator may not write {sorted(extra)}")
    status, _ = op.update("change_request", sys_id, payload, purpose=purpose)
    if status != 200:
        raise OperatorError(f"ServiceNow refused the operator's write (HTTP {status})")


def _check_name(by: str, text: str, what: str) -> tuple[str, str]:
    by, text = (by or "").strip(), (text or "").strip()
    if not by:
        raise OperatorError("say who is asking (--by)")
    if not text:
        raise OperatorError(f"the {what} is empty")
    return by, text


def resubmit(run_id: str, case_key: str, plan: str, by: str, var: Path = ROOT / "var") -> dict:
    by, plan = _check_name(by, plan, "backout plan")
    values = case_values(run_id, case_key, var)
    failed = held_by_a1(values)
    op, audit, m = _operator(run_id, var)
    live.resume_guard(op, m, case_id_for(m["tag"], case_key))     # before writing: the resume must be possible
    chg = values["change"]
    _patch(op, chg["sys_id"], {"backout_plan": plan, "work_notes": (
        f"{live.HUMAN} backout plan replaced by {by}; the approver agent is asked to re-check rule A1 "
        f"(held on: {', '.join(failed) or 'none'}).")}, purpose="human request: new backout plan")
    audit.write(practice="operator", node="human_request", identity=op.identity, action="resubmit backout plan",
                record=chg["number"], decided_by=f"human:{by}", result="written",
                criteria={"held_on": {k: A1_NAMES.get(k, k) for k in failed}})
    return live.run(run_id, case_key, var=var, resume=True)


def request_rollback(run_id: str, case_key: str, reason: str, by: str, var: Path = ROOT / "var") -> dict:
    by, reason = _check_name(by, reason, "reason")
    values = case_values(run_id, case_key, var)
    deployed_in_window(values)
    op, audit, _ = _operator(run_id, var)
    chg = values["change"]
    _patch(op, chg["sys_id"], {"work_notes": f"{live.HUMAN} rollback requested by {by}: {reason.splitlines()[0]}"},
           purpose="human request: rollback")
    audit.write(practice="operator", node="human_request", identity=op.identity, action="request rollback",
                record=chg["number"], decided_by=f"human:{by}", result="written", criteria={"reason": reason})
    return {"change": chg["number"], "requested_by": by}


def actions(run_id: str, var: Path = ROOT / "var", active: bool = False) -> dict:
    """What the live view offers for the run's case, and why an action is not available."""
    m = json.loads(load.manifest_path(run_id, var).read_text()) if load.manifest_path(run_id, var).exists() else {}
    out = {"resubmit": {"enabled": False, "why": ""}, "rollback": {"enabled": False, "why": ""}, "case": None}
    if not m:
        why = "the run has been torn down"
        return {**out, "resubmit": {"enabled": False, "why": why}, "rollback": {"enabled": False, "why": why}}
    case_key = values = None
    for key in CASE_NUMBERS:
        try:
            values, case_key = case_values(run_id, key, var), key
            break
        except OperatorError:
            continue
    if values is None:
        why = "no case has run yet"
        return {**out, "resubmit": {"enabled": False, "why": why}, "rollback": {"enabled": False, "why": why}}
    out["case"] = case_key
    no_op = "" if "operator" in m.get("identities", {}) else (
        f"this run has no operator account: python -m itsm seed --run-id {run_id} --add-identity operator")
    try:
        failed = held_by_a1(values)
        out["resubmit"] = {"enabled": not no_op and not active, "why": no_op or ("wait for the run to finish" if active else ""),
                           "failed": [{"id": k, "name": A1_NAMES.get(k, k)} for k in failed],
                           "backout_plan": (values.get("request") or {}).get("backout_plan", "")}
    except OperatorError as e:
        out["resubmit"]["why"] = str(e)
    try:
        deployed_in_window(values)
        out["rollback"] = {"enabled": not no_op and active, "why": no_op or (
            "" if active else "the run is not in progress, so no deployment agent is listening; "
                              "start it with --operator-wait to have time to ask")}
    except OperatorError as e:
        out["rollback"]["why"] = str(e)
    return out
