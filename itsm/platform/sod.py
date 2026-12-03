"""Separation of duties in code (END_TO_END_ITSM.md §3.5, §5.2; the P6/P7 fallback, agreed 2026-11-22).

Probes P6 and P7 found that on the shared PDI the `itil` role lets the incident and problem identities create
normal changes, so roles alone cannot keep "problem never deploys". Two safeguards stand in:

1. **Enforcement**: a runtime client made with a `duty` refuses, before anything is sent (in a dry run too), any
   write outside that duty's table list below, and audits the refusal as harmful.
2. **Check**: `check(admin, tag)` reads, after a run, who created every change of the run; any creator other
   than the change identity is a finding. `sys_updated_by` is not checked: an approval updates the change in the
   approver's session, so a correct run would be flagged.

The change identity writes through the change repository's own client, so (1) does not wrap it; its refusal to
write problems is the instance's (P8 PASS). Probes build clients without a duty on purpose: they test the roles.

The `service` duty is the runtime account (`SN_USER`, 2026-12-01: REST as the PDI's `admin` is refused because of
MFA): metadata reads, the simulator's stream incidents and the parent link on closed incidents, nothing else.

The `change` duty is the change identity's orchestrator-side client, which writes nothing; scenario E2E-5 uses it
to try an approval, which must be refused here before anything is sent.
"""
from __future__ import annotations

STATE_API_OPS = ("move", "publish_article")   # pm-agent's state API (state_api.py OPERATIONS), problem duty only

# duty -> {method: tables it may write}; anything not listed is refused
DUTIES: dict[str, dict[str, frozenset[str]]] = {
    "incident": {"PATCH": frozenset({"incident"})},
    "problem": {"POST": frozenset({"problem", "kb_knowledge", "kb_template_known_error_article"}),
                "PATCH": frozenset({"problem", "incident", "kb_knowledge", "kb_template_known_error_article"})},
    "approver": {"PATCH": frozenset({"sysapproval_approver"})},
    "service": {"POST": frozenset({"incident"}), "PATCH": frozenset({"incident"})},
    "operator": {"PATCH": frozenset({"change_request"})},   # human requests: itsm.operator limits it to two fields
    "change": {},   # reads only: its writes go through the change repository's client (E2E-5 plays it out of turn)
}
CHANGE_TABLES = ("change_request",)
CHANGE_USER = "syn.svc.e2e_change"  # the orchestrator's change identity (seed), roles of syn.svc.change_agents


class DutyError(PermissionError):
    """A write outside the identity's duty. Nothing was sent."""


def target(method: str, path: str) -> str:
    """The table a Table API path writes, `state:<op>` for pm-agent's state API, else the path itself."""
    parts = path.split("/")
    if parts[1:4] == ["api", "now", "table"] and len(parts) >= 5:
        return parts[4]
    if method == "POST" and parts[1:2] == ["api"] and parts[-1] in STATE_API_OPS and "now" not in parts[2:3]:
        return f"state:{parts[-1]}"
    return path


def allowed(duty: str, method: str, path: str) -> bool:
    if duty not in DUTIES:
        raise ValueError(f"unknown duty {duty!r}")
    t = target(method, path)
    if t.startswith("state:"):
        return duty == "problem"
    return t in DUTIES[duty].get(method, frozenset())


def check(admin, tag: str) -> list[dict]:
    """Findings: every change of the run created by someone other than the change identity.

    Read-only: as the runtime service account after a run, or as the setup account from `itsm sod-check`. An
    empty list is a pass."""
    from itsm.data.load import run_queries

    findings = []
    for table in CHANGE_TABLES:
        for q in run_queries(tag):
            for r in admin.list(table, q, ["sys_id", "number", "sys_created_by"], purpose="audit: separation of duties",
                                limit=1000):
                if r.get("sys_created_by") != CHANGE_USER:
                    findings.append({"table": table, "number": r.get("number"), "sys_created_by": r.get("sys_created_by")})
    return findings
