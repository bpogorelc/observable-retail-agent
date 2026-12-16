"""Fault injection and incident scenarios (offline agent, simulated clock)."""

from __future__ import annotations

import dataclasses

import pytest

from retail_agent.agent.models import Plan, PlannedQuery
from retail_agent.chaos import Fault, FaultSet, FaultyModelCall, InjectedAPIError, break_sql
from retail_agent.config import get_settings
from retail_agent.llm import LLMResponse
from retail_agent.resilience import ErrorKind, classify_llm_error
from retail_agent.sim import Annotator, SimClock, Simulator, list_scenarios, load_scenario
from tests.otel_support import total

ALERTS = {"AgentErrorRateHigh", "AgentLatencyHigh", "LLMFallbackHigh", "WarehouseErrors", "SQLRepairRateHigh"}


# ------------------------------------------------------------------ faults


def test_fault_validation():
    with pytest.raises(ValueError, match="target"):
        Fault(target="disk", type="error")
    with pytest.raises(ValueError, match="type"):
        Fault(target="llm", type="explode")
    with pytest.raises(ValueError, match="bad_sql"):
        Fault(target="warehouse", type="bad_sql")
    with pytest.raises(ValueError, match="rate"):
        Fault(target="llm", type="error", rate=1.5)


def test_fault_set_respects_rate_target_and_model():
    always = FaultSet([Fault("llm", "error", rate=1.0, model="m1")])
    assert always.error("llm", "m1") is not None
    assert always.error("llm", "m2") is None
    assert always.error("warehouse") is None
    never = FaultSet([Fault("llm", "error", rate=0.0)])
    assert never.error("llm", "m1") is None
    half = FaultSet([Fault("llm", "error", rate=0.5)], seed=3)
    hits = sum(half.error("llm", "m") is not None for _ in range(1000))
    assert 400 < hits < 600


def test_injected_errors_are_classified_like_provider_errors():
    assert classify_llm_error(InjectedAPIError(503, "UNAVAILABLE")).kind == ErrorKind.TRANSIENT
    assert classify_llm_error(InjectedAPIError(504, "DEADLINE_EXCEEDED")).kind == ErrorKind.TIMEOUT


def test_break_sql_renames_one_column():
    assert break_sql("SELECT SUM(oi.sale_price) FROM t WHERE status = 'x'") == \
        "SELECT SUM(oi.sale_price_v2) FROM t WHERE status = 'x'"


def _plan_call(model, prompt, system, schema):
    plan = Plan(intent="analysis", standalone_question="q",
                queries=[PlannedQuery(purpose="p", sql="SELECT SUM(sale_price) AS r FROM t")])
    return LLMResponse(text=plan.model_dump_json(), parsed=plan, model=model,
                       input_tokens=1, output_tokens=1, latency_s=0.5)


def test_faulty_model_call_adds_latency_and_breaks_sql():
    slept = []
    faults = FaultSet([Fault("llm", "latency", seconds=12, model="m"), Fault("llm", "bad_sql", rate=1.0)])
    call = FaultyModelCall(_plan_call, faults, sleep=slept.append)
    resp = call("m", "prompt", None, Plan)
    assert slept == [12] and resp.latency_s == 12.5
    assert "sale_price_v2" in resp.parsed.queries[0].sql and "sale_price_v2" in resp.text
    faults.clear()
    assert "sale_price_v2" not in call("m", "prompt", None, Plan).parsed.queries[0].sql


def test_sim_clock_skips_sleep_but_moves_time():
    clock = SimClock(scale=0.0)
    t0 = clock()
    clock.sleep(600)
    assert 600 <= clock() - t0 < 605


def test_annotator_is_best_effort():
    Annotator(None)("no url: nothing happens", [])
    Annotator("http://127.0.0.1:9", "u", "p")("unreachable: logged, not raised", ["scenario"])


# ------------------------------------------------------------------ scenarios


def test_scenario_files_are_valid():
    names = list_scenarios()
    assert set(names) >= {"llm-primary-outage", "llm-latency", "warehouse-outage", "sql-regression"}
    settings = get_settings()
    for name in names:
        sc = load_scenario(name)
        assert sc.name == name
        assert [p.name for p in sc.phases] == ["baseline", "fault", "recovery"]
        assert not sc.phases[0].faults and sc.phases[1].faults and not sc.phases[2].faults
        assert sc.expect["alert"] in ALERTS and sc.expect["root_cause"]
        for f in sc.phases[1].faults:
            assert f.model in (None, settings.llm.primary_model, settings.llm.fallback_model)


def _run(name: str, tmp_path, scale: float = 0.25):
    """Run a scenario on the simulated clock, with shortened phases."""
    sc = load_scenario(name)
    sc = dataclasses.replace(sc, phases=[dataclasses.replace(p, duration_s=p.duration_s * scale)
                                         for p in sc.phases])
    settings = dataclasses.replace(get_settings(), state_dir=tmp_path)
    return Simulator(sc, settings, fast=True).run()


def test_llm_primary_outage_moves_traffic_to_the_fallback(tmp_path, otel):
    before = total("agent.llm.fallbacks")
    base, fault, recovery = _run("llm-primary-outage", tmp_path)
    assert base.fallbacks == 0
    assert fault.fallbacks > fault.model_calls / 2
    assert fault.outcomes.get("error", 0) == 0
    assert fault.failed_model_calls == 0  # the fallback served every call
    assert total("agent.llm.fallbacks") - before >= fault.fallbacks
    assert total("agent.llm.attempts", result="transient") > 0


def test_llm_latency_slows_model_calls_without_errors(tmp_path):
    base, fault, recovery = _run("llm-latency", tmp_path)
    assert fault.mean_model_latency_s > base.mean_model_latency_s + 10
    assert recovery.mean_model_latency_s < 2
    assert fault.failed_model_calls == 0 and fault.fallbacks == 0


def test_warehouse_outage_fails_queries_and_recovers(tmp_path):
    base, fault, recovery = _run("warehouse-outage", tmp_path)
    assert base.query_errors == 0
    assert fault.query_errors == fault.queries > 0
    assert fault.outcomes["no_data"] > 0
    # The open breaker keeps failing fast for its 30 s cooldown, then queries succeed again.
    assert 0 < recovery.outcomes["answered"] and recovery.query_errors < recovery.queries


def test_sql_regression_drives_the_repair_loop(tmp_path):
    base, fault, recovery = _run("sql-regression", tmp_path)
    assert base.repaired_queries == 0 and recovery.repaired_queries == 0
    assert fault.repaired_queries > fault.queries / 4
    assert fault.query_errors == 0  # repairs fixed them
    assert fault.model_calls / fault.turns > base.model_calls / base.turns


def test_scenarios_are_reproducible(tmp_path):
    a = _run("sql-regression", tmp_path / "a", scale=0.1)
    b = _run("sql-regression", tmp_path / "b", scale=0.1)
    assert [(s.turns, s.repaired_queries, dict(s.outcomes)) for s in a] == \
        [(s.turns, s.repaired_queries, dict(s.outcomes)) for s in b]
