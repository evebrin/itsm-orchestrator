"""Named E2E scenarios change only the orchestrator's own data."""
import pytest

from itsm import scenarios
from itsm.agents.rules import PLAN_CHECKS
from itsm.data.generate import plan


def test_no_backout_trigger_removes_only_that_sentence_and_fails_criterion_c():
    catalog = plan()["catalog"]
    out = scenarios.apply("no-backout-trigger", catalog, "log_growth")
    before = next(c for c in catalog if c["mechanism"] == "log_growth")
    after = next(c for c in out if c["mechanism"] == "log_growth")
    assert "Trigger:" in before["backout_plan"] and "Trigger:" not in after["backout_plan"]
    assert "Backout duration: 15 minutes." in after["backout_plan"] and after["backout_plan"].startswith("1. Disable")
    assert PLAN_CHECKS["backout_plan"].search(before["backout_plan"]) and not PLAN_CHECKS["backout_plan"].search(after["backout_plan"])
    assert [c for c in out if c["mechanism"] != "log_growth"] == [c for c in catalog if c["mechanism"] != "log_growth"]
    assert out is not catalog and before["backout_plan"] != after["backout_plan"]   # the generated catalog is untouched


def test_unknown_scenario_and_none():
    catalog = plan()["catalog"]
    assert scenarios.apply(None, catalog, "log_growth") is catalog
    with pytest.raises(ValueError, match="unknown scenario"):
        scenarios.apply("nope", catalog, "log_growth")
