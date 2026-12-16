"""In-memory OpenTelemetry providers shared by the telemetry tests.

Import from here (never from another test module): pytest loads test files
under their own names, so a second import path would create a second copy
of this state, and global providers can be installed only once per process.
"""

from __future__ import annotations

from opentelemetry import metrics, trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

# Global providers can be set only once per process: install them on first use.
_SPANS = InMemorySpanExporter()
_METRICS = InMemoryMetricReader()
_installed = False


def install() -> InMemorySpanExporter:
    """Install the in-memory providers (once) and clear recorded spans."""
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
