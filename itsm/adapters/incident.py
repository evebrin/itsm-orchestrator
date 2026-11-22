"""The incident repository as a library (D8, ADR 0007): its classifier, priority matrix, routing and write tools.

Its own ServiceNow client cannot write (`update_with_before_image` is a student TODO), so `SN` gives its tool
functions the orchestrator's client instead. Its approval queue and audit go under `var/`, never into the
submodule. Nothing in the submodule is changed.
"""
from __future__ import annotations

import sys
from dataclasses import asdict
from pathlib import Path

from itsm.platform.audit import Audit
from itsm.platform.settings import ROOT
from itsm.platform.sn import SNClient, SNError

SRC = ROOT / "vendor" / "itscm-451z-agent" / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from agent.analytics import predict  # noqa: E402
from agent.approvals import ApprovalQueue  # noqa: E402
from agent.servicenow.client import ServiceNowError  # noqa: E402
from agent.tools import writes  # noqa: E402
from agent.tools.registry import Registry  # noqa: E402
from agent.workflow import routing, sla  # noqa: E402

__all__ = ["SN", "AuditBridge", "registry", "predict", "routing", "sla", "writes"]


class SN:
    """The incident repository's client interface (`get`, `list`, `update_with_before_image`) over an SNClient."""

    def __init__(self, sn: SNClient, purpose: str) -> None:
        self.sn, self.purpose = sn, purpose

    def get(self, table: str, sys_id: str, fields: list[str] | None = None) -> dict:
        try:
            return self.sn.get(table, sys_id, fields, purpose=self.purpose)
        except SNError as e:
            raise ServiceNowError(str(e)) from e

    def list(self, table: str, query: str = "", fields: list[str] | None = None, limit: int = 100) -> list[dict]:
        try:
            return self.sn.list(table, query, fields, purpose=self.purpose, limit=limit)
        except SNError as e:
            raise ServiceNowError(str(e)) from e

    def update_with_before_image(self, table: str, sys_id: str, payload: dict) -> tuple[dict, dict]:
        before = self.get(table, sys_id, list(payload))
        status, after = self.sn.update(table, sys_id, payload, purpose=self.purpose)
        if status not in (200, 201):
            raise ServiceNowError(f"PATCH {table}/{sys_id} -> {status}")
        return {k: before.get(k, "") for k in payload}, {**payload, **after}


class AuditBridge:
    """Takes the incident repository's AuditEntry and writes it to the orchestrator's audit."""

    def __init__(self, audit: Audit, identity: str) -> None:
        self.audit, self.identity = audit, identity

    def write(self, entry) -> None:
        e = asdict(entry)
        self.audit.write(practice="incident", node=e["tool"], identity=self.identity, action=f"dispatch {e['tool']}",
                         record=e["ticket"], result=e["outcome"], before_image=e["before_image"], harmful=e["harmful"])


def registry(sn: SN, approvals: Path) -> Registry:
    """The repository's registry with its write tools bound live to `sn` (a dry-run client makes live a plan)."""
    reg = Registry(ApprovalQueue(approvals))
    reg.bind("assign_incident", lambda sys_id, assignment_group, rationale:
             writes.assign_incident(sn, sys_id, assignment_group, rationale, live=True))
    reg.bind("resolve_incident", lambda sys_id, close_code, close_notes:
             writes.resolve_incident(sn, sys_id, close_code, close_notes, live=True))
    reg.bind("add_comment", lambda sys_id, comment: writes.add_comment(sn, sys_id, comment, live=True))
    return reg
