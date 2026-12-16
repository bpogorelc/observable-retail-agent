"""Deterministic evidence: a fixed pack of queries, each run over the incident
window and the baseline window before it.

Every item gets an id (E1, E2, ...) that the report and the optional narrative
cite. Telemetry text (log lines) is data: it is truncated and shown quoted,
never interpreted.
"""

from __future__ import annotations

import json
import re
import urllib.parse
from collections import Counter
from dataclasses import dataclass, field

from retail_agent.investigator.backends import BackendError, Backends

SERVICE = "retail-agent"
BREAKER_OPEN = 2  # agent_circuit_breaker_state: 0 closed, 1 half-open, 2 open
LOG_QUERY = f'{{service_name="{SERVICE}"}} | severity_text=~"WARNING|ERROR|CRITICAL"'
TRACE_QUERY = (f'{{ resource.service.name = "{SERVICE}" && '
               '(status = error || (name = "agent.turn" && duration > 30s)) }')


@dataclass(frozen=True)
class Window:
    start: float  # unix seconds
    end: float

    @property
    def seconds(self) -> int:
        return max(60, int(self.end - self.start))


@dataclass(frozen=True)
class Signal:
    key: str
    title: str
    unit: str  # ratio | s | count | state
    expr: str  # PromQL with {w} for the window length


# The query pack. {w} becomes the window length in seconds; increase() over the
# whole window makes every ratio "share of events in the window".
SIGNALS = [
    Signal("turns", "Turns", "count", "sum(increase(agent_turns_total[{w}s]))"),
    Signal("error_ratio", "Turns ending in an error", "ratio",
           '(sum(increase(agent_turns_total{{outcome="error"}}[{w}s])) or vector(0))'
           " / clamp_min(sum(increase(agent_turns_total[{w}s])), 1)"),
    Signal("turn_p95", "Turn latency p95", "s",
           "histogram_quantile(0.95, sum by (le) (increase(agent_turn_duration_seconds_bucket[{w}s])))"),
    # Per model: once a breaker opens the failing model is skipped, so its share
    # of all requests understates the failure.
    Signal("model_error_ratio", "Requests failing on the worst model", "ratio",
           'max((sum by (model) (increase(agent_llm_attempts_total{{result!="ok"}}[{w}s]))'
           " or sum by (model) (increase(agent_llm_attempts_total[{w}s])) * 0)"
           " / clamp_min(sum by (model) (increase(agent_llm_attempts_total[{w}s])), 1))"),
    Signal("fallback_ratio", "Model calls answered by a fallback model", "ratio",
           "(sum(increase(agent_llm_fallbacks_total[{w}s])) or vector(0))"
           " / clamp_min(sum(increase(gen_ai_client_operation_duration_seconds_count[{w}s])), 1)"),
    Signal("model_p95", "Model call latency p95", "s",
           "histogram_quantile(0.95, sum by (le) (increase(gen_ai_client_operation_duration_seconds_bucket[{w}s])))"),
    Signal("warehouse_error_ratio", "Warehouse queries failing (transient, auth, unknown)", "ratio",
           '(sum(increase(agent_warehouse_queries_total{{status="error", error_kind=~"transient|auth|unknown"}}[{w}s]))'
           " or vector(0)) / clamp_min(sum(increase(agent_warehouse_queries_total[{w}s])), 1)"),
    Signal("sql_repair_ratio", "Analysis turns needing SQL repair", "ratio",
           '(sum(increase(agent_sql_repair_rounds_count[{w}s])) - sum(increase(agent_sql_repair_rounds_bucket{{le=~"0|0.0"}}[{w}s])))'
           " / clamp_min(sum(increase(agent_sql_repair_rounds_count[{w}s])), 1)"),
]
ATTEMPTS_BY_MODEL = "sum by (model, result) (increase(agent_llm_attempts_total[{w}s]))"
BREAKERS = "max by (dependency) (max_over_time(agent_circuit_breaker_state[{w}s]))"


def log_count(seconds: int) -> str:
    return f"sum(count_over_time({LOG_QUERY} [{seconds}s]))"


def query_pack() -> list[str]:
    """Every PromQL query the investigator runs (checked against the emitted metrics in tests)."""
    return [s.expr for s in SIGNALS] + [ATTEMPTS_BY_MODEL, BREAKERS]


@dataclass
class Evidence:
    id: str
    key: str
    title: str
    unit: str
    value: float | None
    baseline: float | None = None
    query: str = ""
    datasource: str = "prometheus"
    details: list[str] = field(default_factory=list)

    def show(self, v: float | None) -> str:
        if v is None:
            return "no data"
        if self.unit == "ratio":
            return f"{v * 100:.1f}%"
        if self.unit == "s":
            return f"{v:.1f} s"
        if self.unit == "state":
            return {0: "closed", 1: "half-open", 2: "open"}.get(round(v), f"{v:g}")
        return f"{v:.0f}"

    def line(self) -> str:
        base = f" (baseline {self.show(self.baseline)})" if self.query and self.datasource == "prometheus" else ""
        return f"{self.id} {self.title}: {self.show(self.value)}{base}"


def explore_url(grafana: str, datasource: str, query: str, window: Window) -> str:
    q = {"refId": "A", "datasource": {"uid": datasource}}
    if datasource == "tempo":
        q.update(queryType="traceql", query=query)
    else:
        q["expr"] = query
    panes = {"a": {"datasource": datasource, "queries": [q],
                   "range": {"from": str(int(window.start * 1000)), "to": str(int(window.end * 1000))}}}
    return (f"{grafana.rstrip('/')}/explore?schemaVersion=1&orgId=1&panes="
            + urllib.parse.quote(json.dumps(panes, separators=(",", ":"))))


def quote(text: str, limit: int = 160) -> str:
    """Telemetry text for a report: one line, truncated, without backticks."""
    text = re.sub(r"\s+", " ", str(text)).replace("`", "'").strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _scalar(backends: Backends, expr: str, at: float, errors: list[str]) -> float | None:
    try:
        return backends.scalar(expr, at)
    except BackendError as exc:
        errors.append(str(exc))
        return None


def collect(backends: Backends, incident: Window, baseline: Window) -> tuple[list[Evidence], list[str]]:
    """The evidence list and any backend errors (a failed query is a missing
    signal, never a crash)."""
    items: list[Evidence] = []
    errors: list[str] = []

    def add(**kw) -> Evidence:
        ev = Evidence(id=f"E{len(items) + 1}", **kw)
        items.append(ev)
        return ev

    for s in SIGNALS:
        inc = s.expr.format(w=incident.seconds)
        ev = add(key=s.key, title=s.title, unit=s.unit, query=inc,
                 value=_scalar(backends, inc, incident.end, errors),
                 baseline=_scalar(backends, s.expr.format(w=baseline.seconds), baseline.end, errors))
        if s.key == "model_error_ratio":
            try:
                rows = backends.promql(ATTEMPTS_BY_MODEL.format(w=incident.seconds), incident.end)
            except BackendError as exc:
                errors.append(str(exc))
                rows = []
            per_model: dict[str, Counter] = {}
            for r in rows:
                per_model.setdefault(r.labels.get("model", "?"), Counter())[r.labels.get("result", "?")] += r.value
            for model, results in sorted(per_model.items()):
                total = sum(results.values())
                failed = total - results.get("ok", 0)
                ev.details.append(f"{model}: {total:.0f} requests, {failed:.0f} failed"
                                  + (f" ({', '.join(f'{k} {v:.0f}' for k, v in results.items() if k != 'ok')})"
                                     if failed >= 0.5 else ""))

    # Circuit breakers: worst state reached in each window.
    expr = BREAKERS.format(w=incident.seconds)
    states: dict[str, tuple[float, float]] = {}
    for win, idx in ((incident, 0), (baseline, 1)):
        try:
            for r in backends.promql(BREAKERS.format(w=win.seconds), win.end):
                cur = list(states.get(r.labels.get("dependency", "?"), (0.0, 0.0)))
                cur[idx] = r.value
                states[r.labels.get("dependency", "?")] = (cur[0], cur[1])
        except BackendError as exc:
            errors.append(str(exc))
    for key, title, match in (("llm_breaker", "Worst model circuit breaker state", lambda d: d.startswith("llm:")),
                              ("warehouse_breaker", "Warehouse circuit breaker state", lambda d: d == "bigquery")):
        deps = {d: v for d, v in states.items() if match(d)}
        ev = add(key=key, title=title, unit="state", query=expr,
                 value=max((v[0] for v in deps.values()), default=None),
                 baseline=max((v[1] for v in deps.values()), default=None))
        ev.details = [f"{d}: {ev.show(v[0])}" for d, v in sorted(deps.items()) if v[0] >= 1]

    # Logs: how many warnings and errors, and the most frequent events.
    ev = add(key="log_events", title="Warning and error log lines", unit="count", query=LOG_QUERY,
             datasource="loki", value=None)
    try:
        ev.value = backends.logql_scalar(log_count(incident.seconds), incident.end)
    except BackendError as exc:
        errors.append(str(exc))
    try:
        lines = backends.log_lines(LOG_QUERY, incident.start, incident.end)
    except BackendError as exc:
        errors.append(str(exc))
        lines = []
    events = Counter()
    sample: dict[str, str] = {}
    for labels, line in lines:
        name = (line.split() or ["?"])[0]
        events[name] += 1
        sample.setdefault(name, f"{labels.get('severity_text', '')} {line}".strip())
    ev.details = [f"{n}× `{quote(sample[name])}`" for name, n in events.most_common(5)]

    # Traces: a few example failed or slow turns.
    ev = add(key="traces", title="Example failed or slow traces", unit="count", query=TRACE_QUERY,
             datasource="tempo", value=None)
    try:
        found = backends.traces(TRACE_QUERY, incident.start, incident.end)
        ev.value = float(len(found))
        ev.details = [f"`{quote(t.get('traceID', '?'), 40)}` {quote(t.get('rootTraceName', ''), 40)}, "
                      f"{t.get('durationMs', 0) / 1000:.1f} s" for t in found]
    except BackendError as exc:
        errors.append(str(exc))
    return items, errors
