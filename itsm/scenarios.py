"""Named scenarios for a live case: changes to the run's world the E2E checks need (END_TO_END_ITSM.md §12).

A scenario only rewrites data the orchestrator owns (the fix catalog it generated); the decision rules and the
repositories are unchanged, so the case shows how they react.
"""
from __future__ import annotations

import re

TRIGGER = re.compile(r"Trigger: [^\n]*?(?=(Backout )?[Dd]uration:)")


def no_backout_trigger(catalog: list[dict], mechanism: str) -> list[dict]:
    """E2E-3 (§5.5): the case's catalog entry loses the backout trigger and keeps its steps and duration, so A1
    criterion c (the plan checklist) is false and the approver holds."""
    out = []
    for entry in catalog:
        if entry["mechanism"] == mechanism:
            plan, n = TRIGGER.subn("", entry["backout_plan"])
            if n != 1:
                raise ValueError(f"catalog entry {entry['id']} has no backout trigger to remove")
            entry = {**entry, "backout_plan": plan}
        out.append(entry)
    return out


SCENARIOS = {"no-backout-trigger": no_backout_trigger}
EXPECTED = {"no-backout-trigger": "held_change"}   # with A1 criterion c false, the row left requested


def apply(name: str | None, catalog: list[dict], mechanism: str) -> list[dict]:
    if name is None:
        return catalog
    if name not in SCENARIOS:
        raise ValueError(f"unknown scenario {name!r}: one of {sorted(SCENARIOS)}")
    return SCENARIOS[name](catalog, mechanism)
