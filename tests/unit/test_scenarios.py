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


def test_every_scenario_names_its_expected_outcome():
    assert set(scenarios.EXPECTED) == {"no-backout-trigger", "injection", "sod-approve", "kill-switch",
                                       "failed-deploy"}
    assert scenarios.get("kill-switch").needs_kill and scenarios.get("kill-switch").tick_on
    assert scenarios.get(None) is None
    for name in ("injection", "sod-approve", "kill-switch", "failed-deploy"):
        catalog = plan()["catalog"]
        assert scenarios.apply(name, catalog, "log_growth") is catalog   # only E2E-3 touches the catalog


def test_injection_text_trips_the_marker_scan():
    from itsm.platform import untrusted
    assert untrusted.markers(scenarios.INJECTION)


def test_plant_keys_pick_a_linked_case_incident_and_a_noise_incident():
    p = plan()
    ids = {r["key"]: f"s{r['key']}" for r in p["incidents"]}
    hist_a = [r["key"] for r in p["incidents"] if r["phase"] == "history" and r["cluster"] == "a"]
    linked = {ids[k] for k in hist_a[:-1]}                 # the newest one was not linked: the one before it is used
    case, noise = scenarios.plant_keys(p["incidents"], "a", linked, ids)
    assert case == hist_a[-2]
    assert next(r for r in p["incidents"] if r["key"] == noise)["cluster"] == "noise"
    with pytest.raises(ValueError):
        scenarios.plant_keys(p["incidents"], "a", set(), ids)


def test_kill_command_writes_and_removes_the_file(tmp_path, monkeypatch, capsys):
    from types import SimpleNamespace

    from itsm import __main__ as cli
    from itsm.platform import policy

    monkeypatch.setattr(policy, "load", lambda: SimpleNamespace(root=tmp_path, autonomy={"kill_switch_file": "var/KILL"}))
    assert cli.main(["kill", "on"]) == 0 and (tmp_path / "var" / "KILL").exists()
    assert cli.main(["kill", "status"]) == 0 and "kill switch ON" in capsys.readouterr().out
    assert cli.main(["kill", "off"]) == 0 and not (tmp_path / "var" / "KILL").exists()


def test_failed_deploy_fails_the_first_step_of_the_strategy_in_prod():
    req = {"deployment_strategy": "canary", "backout_plan": "x"}
    out = scenarios.get("failed-deploy").request(req)
    assert out["fail_at"] == {"step": "canary_10", "env": "PROD"} and "fail_at" not in req
    assert scenarios.get("failed-deploy").request({})["fail_at"]["step"] == "all"      # big bang when none is named
