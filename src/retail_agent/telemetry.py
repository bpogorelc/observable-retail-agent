"""OpenTelemetry instrumentation: traces, metrics and logs.

The JSONL turn trace in `observability.py` is the content-level record of a
turn (conversation, plan, answer). This module is the operational view of the
same turn, exported over OTLP to any compatible backend:

  * spans    agent.turn > agent.node <name> > chat <model> / warehouse.query
  * metrics  turns, latency, model attempts, fallbacks, tokens, cost, breaker
             state, warehouse queries, SQL repairs, safety events
  * logs     every Python log record, with trace and span ids

Rules:
  * Off unless configured. Nothing is exported until `setup_telemetry()` runs
    with `OTEL_EXPORTER_OTLP_ENDPOINT` set; until then the OpenTelemetry API is
    a no-op, so tests and the plain CLI behave exactly as before.
  * No content by default. Spans and logs carry ids, models, token counts,
    statuses and sizes. Prompts and model output are added (PII-scrubbed) only
    with `observability.capture_content`.
  * Low-cardinality metric labels only (see METRIC_LABELS). User, thread and
    trace ids, SQL and brands belong in traces, never in metric labels.

Model spans and metrics follow the OpenTelemetry GenAI semantic conventions;
the attribute names are kept here so a convention rename is a one-file change.
"""

from __future__ import annotations

import atexit
import logging
import os
import time
import weakref
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from opentelemetry import metrics, trace
from opentelemetry.metrics import CallbackOptions, Observation
from opentelemetry.trace import Span, SpanKind, Status, StatusCode

log = logging.getLogger(__name__)

SCOPE = "retail_agent"
TRACER = trace.get_tracer(SCOPE)
METER = metrics.get_meter(SCOPE)

# ---------------------------------------------------------------------------
# GenAI semantic conventions (development status; names pinned here)
# ---------------------------------------------------------------------------

GEN_AI_OPERATION = "gen_ai.operation.name"
GEN_AI_PROVIDER = "gen_ai.provider.name"
GEN_AI_REQUEST_MODEL = "gen_ai.request.model"
GEN_AI_RESPONSE_MODEL = "gen_ai.response.model"
GEN_AI_INPUT_TOKENS = "gen_ai.usage.input_tokens"
GEN_AI_OUTPUT_TOKENS = "gen_ai.usage.output_tokens"
GEN_AI_TOKEN_TYPE = "gen_ai.token.type"
ERROR_TYPE = "error.type"

# Every label any metric below may carry. Enforced by tests/test_telemetry.py.
METRIC_LABELS = frozenset({
    "intent", "outcome", "node", "model", "result", "dependency", "status", "error_kind",
    "operation", "type", GEN_AI_OPERATION, GEN_AI_REQUEST_MODEL, GEN_AI_RESPONSE_MODEL,
    GEN_AI_TOKEN_TYPE, ERROR_TYPE,
})

# ---------------------------------------------------------------------------
# instruments (created against the global meter; real once a provider is set)
# ---------------------------------------------------------------------------

_LATENCY_S = [0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 20, 30, 60, 120]

TURNS = METER.create_counter("agent.turns", unit="{turn}", description="User turns by intent and outcome")
TURN_DURATION = METER.create_histogram(
    "agent.turn.duration", unit="s", description="End-to-end turn latency, excluding human confirmation time",
    explicit_bucket_boundaries_advisory=[0.5, 1, 2, 5, 10, 15, 20, 30, 45, 60, 90, 120])
NODE_DURATION = METER.create_histogram(
    "agent.node.duration", unit="s", description="Agent graph node duration",
    explicit_bucket_boundaries_advisory=_LATENCY_S)
LLM_DURATION = METER.create_histogram(
    "gen_ai.client.operation.duration", unit="s",
    description="Logical model call duration, including retries, backoff and fallback",
    explicit_bucket_boundaries_advisory=_LATENCY_S)
LLM_TOKENS = METER.create_histogram(
    "gen_ai.client.token.usage", unit="{token}", description="Tokens per model call",
    explicit_bucket_boundaries_advisory=[64, 256, 1024, 4096, 16384, 65536, 262144])
LLM_ATTEMPTS = METER.create_counter(
    "agent.llm.attempts", unit="{attempt}", description="Raw model requests by model and result")
LLM_FALLBACKS = METER.create_counter(
    "agent.llm.fallbacks", unit="{call}", description="Model calls answered after skipping or failing other models")
LLM_COST = METER.create_counter(
    "agent.llm.cost_usd", unit="{usd}", description="Estimated model spend in USD (configured prices)")
WAREHOUSE_QUERIES = METER.create_counter(
    "agent.warehouse.queries", unit="{query}", description="Warehouse query attempts by status")
WAREHOUSE_DURATION = METER.create_histogram(
    "agent.warehouse.duration", unit="s", description="Warehouse dry-run and execution time",
    explicit_bucket_boundaries_advisory=_LATENCY_S)
SQL_REPAIR_ROUNDS = METER.create_histogram(
    "agent.sql.repair_rounds", unit="{round}", description="SQL self-correction rounds per analysis turn",
    explicit_bucket_boundaries_advisory=[0, 1, 2, 3])
SAFETY_EVENTS = METER.create_counter(
    "agent.safety.events", unit="{event}", description="Safety events by type")

# Circuit breakers register themselves; their state is read when metrics are collected.
_BREAKERS: weakref.WeakSet = weakref.WeakSet()
_BREAKER_STATE = {"closed": 0, "half_open": 1, "open": 2}


def register_breaker(breaker: Any) -> None:
    _BREAKERS.add(breaker)


def _observe_breakers(_: CallbackOptions) -> Iterator[Observation]:
    states: dict[str, int] = {}
    for b in list(_BREAKERS):
        # Several breakers can share a name (one per router); report the worst.
        states[b.name] = max(states.get(b.name, 0), _BREAKER_STATE.get(b.state, 0))
    for name, value in states.items():
        yield Observation(value, {"dependency": name})


METER.create_observable_gauge(
    "agent.circuit_breaker.state", callbacks=[_observe_breakers], unit="{state}",
    description="Circuit breaker state: 0 closed, 1 half-open, 2 open")

# ---------------------------------------------------------------------------
# setup
# ---------------------------------------------------------------------------

_configured = False


def _package_version() -> str:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("observable-retail-agent")
    except PackageNotFoundError:
        return "0.0.0"


def setup_telemetry(service_name: str = "retail-agent", *, mode: str = "live") -> bool:
    """Install OTLP exporters for traces, metrics and logs. Returns False (and
    changes nothing) unless `OTEL_EXPORTER_OTLP_ENDPOINT` is set. Standard
    `OTEL_*` variables (service name, resource attributes, headers, sampler,
    `OTEL_SDK_DISABLED`) are honoured."""
    global _configured
    if _configured:
        return True
    if os.getenv("OTEL_SDK_DISABLED", "").lower() == "true" or not os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT"):
        return False

    from opentelemetry.exporter.otlp.proto.http.log_exporter import OTLPLogExporter
    from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.logs import LoggerProvider
    from opentelemetry.sdk.logs.export import BatchLogRecordProcessor
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    resource = Resource.create({
        "service.name": os.getenv("OTEL_SERVICE_NAME", service_name),
        "service.version": _package_version(),
        "deployment.environment.name": os.getenv("AGENT_ENVIRONMENT", "local"),
        "agent.mode": mode,
    })
    tracer_provider = TracerProvider(resource=resource)
    tracer_provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(tracer_provider)

    interval_ms = int(os.getenv("OTEL_METRIC_EXPORT_INTERVAL", "10000"))
    meter_provider = MeterProvider(
        resource=resource,
        metric_readers=[PeriodicExportingMetricReader(OTLPMetricExporter(), export_interval_millis=interval_ms)],
    )
    metrics.set_meter_provider(meter_provider)

    logger_provider = LoggerProvider(resource=resource)
    logger_provider.add_log_record_processor(BatchLogRecordProcessor(OTLPLogExporter()))
    logging.getLogger().addHandler(OTelLogHandler(logger_provider))

    def shutdown() -> None:
        for provider in (tracer_provider, meter_provider, logger_provider):
            try:
                provider.shutdown()
            except Exception:  # noqa: BLE001 - never fail on exit
                pass

    atexit.register(shutdown)
    _configured = True
    log.info("telemetry.enabled service=%s endpoint=%s", service_name, os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT"))
    return True


# ---------------------------------------------------------------------------
# logs: a minimal bridge from Python logging to the OpenTelemetry logs SDK
# ---------------------------------------------------------------------------

_STANDARD_RECORD_KEYS = frozenset(logging.LogRecord("", 0, "", 0, "", None, None).__dict__) | {
    "message", "asctime", "trace_id", "taskName"}


class OTelLogHandler(logging.Handler):
    """Emits each log record through an OpenTelemetry LoggerProvider. The
    record is emitted in the current context, so it carries the active trace
    and span ids. Fields passed with `extra=` become log attributes."""

    def __init__(self, provider: Any, level: int = logging.NOTSET) -> None:
        super().__init__(level)
        self._logger = provider.get_logger(SCOPE)

    def emit(self, record: logging.LogRecord) -> None:
        if record.name.startswith("opentelemetry"):
            return  # the exporter's own logs would loop back into it
        try:
            from opentelemetry.logs import SeverityNumber

            severity = {
                logging.DEBUG: SeverityNumber.DEBUG, logging.INFO: SeverityNumber.INFO,
                logging.WARNING: SeverityNumber.WARN, logging.ERROR: SeverityNumber.ERROR,
                logging.CRITICAL: SeverityNumber.FATAL,
            }.get(record.levelno, SeverityNumber.INFO)
            attributes: dict[str, Any] = {"logger.name": record.name}
            for key, value in record.__dict__.items():
                if key not in _STANDARD_RECORD_KEYS and not key.startswith("_"):
                    attributes[key] = value if isinstance(value, (str, bool, int, float)) else str(value)
            self._logger.emit(
                timestamp=int(record.created * 1e9),
                severity_number=severity,
                severity_text=record.levelname,
                body=record.getMessage(),
                attributes=attributes,
                exception=record.exc_info[1] if record.exc_info else None,
            )
        except Exception:  # noqa: BLE001 - logging must never raise
            self.handleError(record)


# ---------------------------------------------------------------------------
# helpers used by the instrumented code
# ---------------------------------------------------------------------------


def current_trace_id() -> str | None:
    """The active OpenTelemetry trace id (32 hex chars), or None when no
    recording span is active."""
    ctx = trace.get_current_span().get_span_context()
    return format(ctx.trace_id, "032x") if ctx.is_valid else None


def add_event(name: str, attributes: dict[str, Any] | None = None) -> None:
    """Add an event to the current span (no-op without one)."""
    trace.get_current_span().add_event(name, attributes or {})


def mark_error(span: Span, error_type: str, message: str = "") -> None:
    span.set_attribute(ERROR_TYPE, error_type)
    span.set_status(Status(StatusCode.ERROR, message[:200]))


@contextmanager
def turn_span(user_role: str) -> Iterator[Span]:
    """Root span of one user turn. Finish it with `record_turn`."""
    with TRACER.start_as_current_span("agent.turn") as span:
        span.set_attribute("user.role", user_role)
        yield span


def record_turn(record: dict, span: Span | None = None) -> None:
    """Turn-level metrics and span attributes, taken from the JSONL trace
    record so that `/stats` and the metrics share one definition."""
    intent = record.get("intent") or "none"
    outcome = record.get("outcome") or "unknown"
    labels = {"intent": intent, "outcome": outcome}
    TURNS.add(1, labels)
    TURN_DURATION.record(float(record.get("latency_s") or 0.0), labels)
    if record.get("queries"):
        SQL_REPAIR_ROUNDS.record(int(record.get("repair_rounds") or 0))
    for event in record.get("security_events") or []:
        SAFETY_EVENTS.add(1, {"type": event.split(":", 1)[0]})
    if span is None:
        return
    usage = record.get("usage") or {}
    span.set_attributes({
        "agent.intent": intent,
        "agent.outcome": outcome,
        "agent.response_format": record.get("response_format") or "",
        "agent.tokens": int(usage.get("tokens", 0)),
        "agent.cost_usd": float(usage.get("cost_usd", 0.0)),
        "agent.model_calls": len(record.get("llm_calls") or []),
        "agent.queries": len(record.get("queries") or []),
        "agent.repair_rounds": int(record.get("repair_rounds") or 0),
        "agent.degraded": outcome == "degraded",
    })
    if outcome == "error":
        mark_error(span, "turn_error", record.get("error") or "")


@contextmanager
def node_span(name: str) -> Iterator[Span]:
    t0 = time.perf_counter()
    with TRACER.start_as_current_span(f"agent.node {name}") as span:
        span.set_attribute("agent.node", name)
        try:
            yield span
        finally:
            NODE_DURATION.record(time.perf_counter() - t0, {"node": name})


@contextmanager
def query_span(index: int, attempt: int, system: str) -> Iterator[Span]:
    with TRACER.start_as_current_span("warehouse.query", kind=SpanKind.CLIENT) as span:
        span.set_attributes({"db.system.name": system, "agent.query.index": index, "agent.query.attempt": attempt})
        yield span


def record_query(span: Span, *, status: str, error_kind: str = "", rows: int = 0, bytes_processed: int = 0) -> None:
    WAREHOUSE_QUERIES.add(1, {"status": status, "error_kind": error_kind})
    span.set_attributes({"agent.query.status": status, "db.response.returned_rows": rows,
                         "agent.query.bytes_processed": bytes_processed})
    if status == "error":
        mark_error(span, error_kind or "unknown")


def record_warehouse_time(operation: str, seconds: float) -> None:
    WAREHOUSE_DURATION.record(seconds, {"operation": operation})


# -- model calls --------------------------------------------------------------

_ATTEMPT_RESULT = {"transient": "transient", "timeout": "timeout", "daily_quota": "daily_quota", "model": "model_error"}


@contextmanager
def llm_span(requested_model: str, provider: str) -> Iterator[Span]:
    name = f"chat {requested_model}"
    with TRACER.start_as_current_span(name, kind=SpanKind.CLIENT) as span:
        span.set_attributes({GEN_AI_OPERATION: "chat", GEN_AI_PROVIDER: provider, GEN_AI_REQUEST_MODEL: requested_model})
        yield span


def record_llm_attempt(model: str, error_kind: str | None) -> None:
    """One raw request to one model. `error_kind` is an ErrorKind value, or None on success."""
    result = "ok" if error_kind is None else _ATTEMPT_RESULT.get(error_kind, "model_error")
    LLM_ATTEMPTS.add(1, {"model": model, "result": result})
    if error_kind is not None:
        add_event("llm.attempt_failed", {"model": model, ERROR_TYPE: result})


def record_llm_call(span: Span, *, requested_model: str, seconds: float, response: Any = None,
                    cost_usd: float = 0.0, error_type: str | None = None) -> None:
    labels = {GEN_AI_OPERATION: "chat", GEN_AI_REQUEST_MODEL: requested_model}
    if response is None:
        LLM_DURATION.record(seconds, {**labels, ERROR_TYPE: error_type or "unavailable"})
        mark_error(span, error_type or "unavailable", "no model could serve the request")
        return
    labels[GEN_AI_RESPONSE_MODEL] = response.model
    LLM_DURATION.record(seconds, labels)
    LLM_TOKENS.record(response.input_tokens, {**labels, GEN_AI_TOKEN_TYPE: "input"})
    LLM_TOKENS.record(response.output_tokens, {**labels, GEN_AI_TOKEN_TYPE: "output"})
    if cost_usd:
        LLM_COST.add(cost_usd, {"model": response.model})
    if response.fallbacks:
        LLM_FALLBACKS.add(1, {"model": response.model})
    span.set_attributes({
        GEN_AI_RESPONSE_MODEL: response.model,
        GEN_AI_INPUT_TOKENS: response.input_tokens,
        GEN_AI_OUTPUT_TOKENS: response.output_tokens,
        "agent.llm.retries": response.retries,
        "agent.llm.fallbacks": response.fallbacks,
        "agent.llm.rate_wait_s": response.rate_wait_s,
        "agent.llm.cost_usd": cost_usd,
    })


MAX_CONTENT_CHARS = 8_000


def record_llm_content(span: Span, *, system: str | None, prompt: str, output: str) -> None:
    """Prompt and output as span events, PII-scrubbed and truncated. Only
    called when `observability.capture_content` is on."""
    from retail_agent.safety.pii import scrub

    def clean(text: str | None) -> str:
        return scrub(text or "")[0][:MAX_CONTENT_CHARS]

    span.add_event("gen_ai.input", {"gen_ai.system_instructions": clean(system), "gen_ai.input.messages": clean(prompt)})
    span.add_event("gen_ai.output", {"gen_ai.output.messages": clean(output)})
