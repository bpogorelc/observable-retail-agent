"""OpenTelemetry instrumentation: span structure, metrics, logs, privacy and
label cardinality. Uses in-memory exporters; nothing leaves the process."""

from __future__ import annotations

import dataclasses
import logging
import re

import pytest
from opentelemetry import metrics, trace
from opentelemetry.sdk.logs import LoggerProvider
from opentelemetry.sdk.logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from retail_agent import telemetry
from retail_agent.agent.models import QueryFix, Repair
from retail_agent.llm import LLMError, LLMResponse, ModelRouter
from retail_agent.observability import TraceStore, new_trace_id
from retail_agent.resilience import CircuitBreaker, RateLimiter
from retail_agent.tools.bigquery import QueryError, QueryErrorKind
from tests.test_graph import REVENUE, analysis_plan, make, run
from tests.test_resilience import APIError, F, FakeClock, P, S, router

# Global providers can be set only once per process: install them on first use.
_SPANS = InMemorySpanExporter()
_METRICS = InMemoryMetricReader()
_installed = False


@pytest.fixture
def otel():
    global _installed
    if not _installed:
        tp = TracerProvider()
        tp.add_span_processor(SimpleSpanProcessor(_SPANS))
        trace.set_tracer_provider(tp)
        metrics.set_meter_provider(MeterProvider(metric_readers=[_METRICS]))
        _installed = True
    _SPANS.clear()
    return _SPANS


def spans_named(prefix: str):
    return [s for s in _SPANS.get_finished_spans() if s.name.startswith(prefix)]


def points(name: str) -> list:
    out = []
    data = _METRICS.get_metrics_data()
    for rm in data.resource_metrics if data else []:
        for sm in rm.scope_metrics:
            for m in sm.metrics:
                if m.name == name:
                    out += list(m.data.data_points)
    return out


def total(name: str, **attrs) -> float:
    """Sum of counter values, or histogram counts, over points matching attrs."""
    value = 0.0
    for p in points(name):
        if all(p.attributes.get(k) == v for k, v in attrs.items()):
            value += getattr(p, "value", None) if hasattr(p, "value") else p.count
    return value


# ------------------------------------------------------------------ spans


def test_turn_span_tree_happy_path(otel):
    g, _, _ = make([analysis_plan("SELECT revenue"), "Revenue grew 20%."], {"revenue": REVENUE})
    with telemetry.turn_span("executive") as turn:
        run(g, "monthly revenue?")
    turn_id = turn.get_span_context().span_id

    nodes = spans_named("agent.node ")
    assert [s.name for s in nodes] == [f"agent.node {n}" for n in ("guard", "plan", "execute", "answer", "finalize")]
    # LangGraph runs nodes inside the turn's context, so they nest under it.
    assert all(s.parent.span_id == turn_id for s in nodes)

    (query,) = spans_named("warehouse.query")
    execute = next(s for s in nodes if s.name == "agent.node execute")
    assert query.parent.span_id == execute.context.span_id
    assert query.attributes["agent.query.status"] == "ok"
    assert query.attributes["db.response.returned_rows"] == 2
    assert query.status.status_code != StatusCode.ERROR


def test_repair_loop_shows_one_execute_span_per_round(otel):
    bad = QueryError(QueryErrorKind.SYNTAX, "Unrecognized name: revnue")
    g, _, _ = make(
        [analysis_plan("SELECT revnue"), Repair(fixes=[QueryFix(index=0, sql="SELECT revenue")]), "Fixed."],
        {"revnue": bad, "revenue": REVENUE},
    )
    before = total("agent.warehouse.queries", status="error", error_kind="syntax")
    run(g, "monthly revenue?")

    assert [s.name for s in spans_named("agent.node ")].count("agent.node execute") == 2
    failed, fixed = spans_named("warehouse.query")
    assert failed.status.status_code == StatusCode.ERROR and failed.attributes["error.type"] == "syntax"
    assert (failed.attributes["agent.query.attempt"], fixed.attributes["agent.query.attempt"]) == (1, 2)
    assert fixed.attributes["agent.query.status"] == "ok"
    assert total("agent.warehouse.queries", status="error", error_kind="syntax") == before + 1


def test_model_failover_is_one_span_with_attempt_events(otel):
    r, calls, _ = router({P: [APIError(503), APIError(503), APIError(503)]})
    attempts_before = total("agent.llm.attempts", model=P, result="transient")
    fallbacks_before = total("agent.llm.fallbacks", model=F)

    resp = r.generate("q")

    assert resp.model == F and calls == [P, P, P, F]
    (span,) = spans_named("chat ")
    assert span.name == f"chat {P}"
    assert span.attributes["gen_ai.operation.name"] == "chat"
    assert span.attributes["gen_ai.request.model"] == P
    assert span.attributes["gen_ai.response.model"] == F
    assert span.attributes["agent.llm.fallbacks"] == 1
    failed = [e for e in span.events if e.name == "llm.attempt_failed"]
    assert len(failed) == 3 and {e.attributes["error.type"] for e in failed} == {"transient"}
    assert total("agent.llm.attempts", model=P, result="transient") == attempts_before + 3
    assert total("agent.llm.fallbacks", model=F) == fallbacks_before + 1


def test_unservable_model_call_marks_span_as_error(otel):
    r, _, _ = router({P: [APIError(400, "bad")], F: [APIError(400, "bad")]})
    before = total("gen_ai.client.operation.duration", **{"error.type": "model"})
    with pytest.raises(LLMError):
        r.generate("q")
    (span,) = spans_named("chat ")
    assert span.status.status_code == StatusCode.ERROR and span.attributes["error.type"] == "model"
    assert total("gen_ai.client.operation.duration", **{"error.type": "model"}) == before + 1


def test_tokens_and_cost_are_recorded(otel):
    def call(model, prompt, system, schema):
        return LLMResponse(text="ok", parsed=None, model=model, input_tokens=1000, output_tokens=200, latency_s=0)

    clk = FakeClock()
    r = ModelRouter(call, S, limiter=RateLimiter({}, clock=clk, sleep=clk.sleep), sleep=clk.sleep, clock=clk)
    tokens_before = total("gen_ai.client.token.usage", **{"gen_ai.token.type": "input"})
    r.generate("q")
    (span,) = spans_named("chat ")
    assert span.attributes["gen_ai.usage.input_tokens"] == 1000
    assert span.attributes["gen_ai.usage.output_tokens"] == 200
    assert span.attributes["agent.llm.cost_usd"] == pytest.approx(S.llm.cost_usd(P, 1000, 200))
    assert total("gen_ai.client.token.usage", **{"gen_ai.token.type": "input"}) == tokens_before + 1


# ------------------------------------------------------------------ privacy

EMAIL = "jane.doe@example.com"


def _router_with(settings):
    def call(model, prompt, system, schema):
        return LLMResponse(text=f"Contact {EMAIL}", parsed=None, model=model, input_tokens=1, output_tokens=1,
                           latency_s=0)

    clk = FakeClock()
    return ModelRouter(call, settings, limiter=RateLimiter({}, clock=clk, sleep=clk.sleep), sleep=clk.sleep, clock=clk)


def _all_exported_text() -> str:
    parts = []
    for s in _SPANS.get_finished_spans():
        parts += [str(v) for v in s.attributes.values()]
        parts += [str(v) for e in s.events for v in e.attributes.values()]
    return " ".join(parts)


def test_no_prompt_or_output_in_spans_by_default(otel):
    assert S.capture_content is False
    _router_with(S).generate(f"Revenue for {EMAIL}?", system="be brief")
    text = _all_exported_text()
    assert "Revenue for" not in text and EMAIL not in text and "be brief" not in text


def test_captured_content_is_pii_scrubbed(otel):
    _router_with(dataclasses.replace(S, capture_content=True)).generate(f"Revenue for {EMAIL}?")
    (span,) = spans_named("chat ")
    events = {e.name: e.attributes for e in span.events}
    assert "Revenue for" in events["gen_ai.input"]["gen_ai.input.messages"]
    assert EMAIL not in _all_exported_text()


# ------------------------------------------------------------------ turn metrics


def test_record_turn_metrics_and_attributes(otel):
    record = {"intent": "analysis", "outcome": "error", "error": "RuntimeError: boom", "latency_s": 3.2,
              "queries": [{}], "repair_rounds": 1, "llm_calls": [{}, {}],
              "security_events": ["sql_blocked:users.email", "result_guard:2 groups hidden"],
              "usage": {"tokens": 1234, "cost_usd": 0.004}}
    turns_before = total("agent.turns", intent="analysis", outcome="error")
    blocked_before = total("agent.safety.events", type="sql_blocked")
    with telemetry.turn_span("brand_manager") as span:
        telemetry.record_turn(record, span)
    assert total("agent.turns", intent="analysis", outcome="error") == turns_before + 1
    assert total("agent.safety.events", type="sql_blocked") == blocked_before + 1
    (turn,) = spans_named("agent.turn")
    assert turn.attributes["agent.cost_usd"] == 0.004 and turn.attributes["agent.repair_rounds"] == 1
    assert turn.attributes["user.role"] == "brand_manager"
    assert turn.status.status_code == StatusCode.ERROR


def test_circuit_breaker_state_is_exported(otel):
    clk = FakeClock()
    br = CircuitBreaker("llm:test-model", failure_threshold=2, cooldown_s=60, clock=clk)

    def state() -> float:
        return next(p.value for p in points("agent.circuit_breaker.state")
                    if p.attributes["dependency"] == "llm:test-model")

    assert state() == 0
    br.failure()
    br.failure()
    assert state() == 2
    clk.t += 61
    assert state() == 1
    br.success()
    assert state() == 0


def test_metric_labels_stay_within_the_allow_list(otel):
    g, _, _ = make([analysis_plan("SELECT revenue"), "ok"], {"revenue": REVENUE})
    with telemetry.turn_span("executive") as span:
        out = run(g, "q")
        telemetry.record_turn({"intent": "analysis", "outcome": "answered", "latency_s": 1.0,
                               "queries": out["queries"], "security_events": ["input_blocked:x"]}, span)
    router({P: [APIError(503)]})[0].generate("q")

    seen = {k for name in _metric_names() for p in points(name) for k in p.attributes}
    assert seen, "no metrics recorded"
    assert seen <= telemetry.METRIC_LABELS, seen - telemetry.METRIC_LABELS


def _metric_names() -> set[str]:
    data = _METRICS.get_metrics_data()
    return {m.name for rm in data.resource_metrics for sm in rm.scope_metrics for m in sm.metrics}


# ------------------------------------------------------------------ trace ids and logs


def test_trace_id_is_the_otel_trace_id_and_prefix_lookup_works(otel, tmp_path):
    with telemetry.turn_span("executive") as span:
        tid = new_trace_id()
    assert tid == format(span.get_span_context().trace_id, "032x")
    assert re.fullmatch(r"[0-9a-f]{12}", new_trace_id())       # no active span: short random id

    store = TraceStore(tmp_path)
    store.write({"type": "turn", "trace_id": tid, "outcome": "answered"})
    assert store.get(tid)["trace_id"] == tid
    assert store.get(tid[:12])["trace_id"] == tid
    assert store.get(tid[:3]) is None                          # too short to be a prefix


def test_log_records_carry_trace_context_and_extra_fields(otel):
    exporter = InMemoryLogRecordExporter()
    provider = LoggerProvider()
    provider.add_log_record_processor(SimpleLogRecordProcessor(exporter))
    logger = logging.getLogger("retail_agent.test_telemetry")
    handler = telemetry.OTelLogHandler(provider)
    logger.addHandler(handler)
    try:
        with telemetry.turn_span("executive") as span:
            logger.warning("circuit.opened name=%s", "bigquery", extra={"event": "circuit.opened", "failures": 3})
    finally:
        logger.removeHandler(handler)

    (rec,) = exporter.get_finished_logs()
    lr = getattr(rec, "log_record", rec)
    assert lr.body == "circuit.opened name=bigquery"
    assert lr.trace_id == span.get_span_context().trace_id
    assert lr.attributes["event"] == "circuit.opened" and lr.attributes["failures"] == 3


def test_setup_is_a_no_op_without_an_endpoint(monkeypatch):
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    assert telemetry.setup_telemetry() is False
