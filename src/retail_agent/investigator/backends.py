"""Read-only clients for Prometheus, Loki and Tempo.

Guardrails: GET requests only, query ranges clipped to MAX_RANGE_S, result sizes
capped, short timeouts. Every response goes through one `get(backend, path,
params)` function, so tests replay recorded responses and `Recorder` captures
live ones as fixtures.
"""

from __future__ import annotations

import json
import logging
import os
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

MAX_RANGE_S = 6 * 3600
MAX_BYTES = 2_000_000
GetFn = Callable[[str, str, dict[str, Any]], Any]


class BackendError(Exception):
    pass


def fixture_key(backend: str, params: dict[str, Any]) -> str:
    """Recorded responses are keyed by backend and query text, not by time, so
    a fixture replays regardless of when it is run."""
    return f"{backend}:{params.get('query') or params.get('q') or ''}"


def http_getter(urls: dict[str, str], timeout_s: float = 10.0) -> GetFn:
    def get(backend: str, path: str, params: dict[str, Any]) -> Any:
        base = urls.get(backend)
        if not base:
            raise BackendError(f"{backend}: no URL configured")
        url = f"{base.rstrip('/')}{path}?{urllib.parse.urlencode(params)}"
        try:
            with urllib.request.urlopen(url, timeout=timeout_s) as resp:  # noqa: S310 - operator-configured URL
                body = resp.read(MAX_BYTES + 1)
        except Exception as exc:  # noqa: BLE001 - any transport failure is a missing signal, not a crash
            raise BackendError(f"{backend}: {exc}") from exc
        if len(body) > MAX_BYTES:
            raise BackendError(f"{backend}: response larger than {MAX_BYTES} bytes")
        return json.loads(body)
    return get


def urls_from_env() -> dict[str, str]:
    return {
        "prometheus": os.getenv("PROMETHEUS_URL", "http://localhost:9090"),
        "loki": os.getenv("LOKI_URL", "http://localhost:3100"),
        "tempo": os.getenv("TEMPO_URL", "http://localhost:3200"),
    }


class Recorder:
    """Wraps a getter and keeps every response for a JSON fixture: a list per
    key, in call order (the same query can run for two windows)."""

    def __init__(self, get: GetFn) -> None:
        self._get, self.responses = get, {}

    def __call__(self, backend: str, path: str, params: dict[str, Any]) -> Any:
        data = self._get(backend, path, params)
        self.responses.setdefault(fixture_key(backend, params), []).append(data)
        return data


def replay_getter(responses: dict[str, list[Any]]) -> GetFn:
    """Replays recorded responses in call order; the investigation runs its
    queries in a fixed order, so a replay sees exactly what the recording saw."""
    seen: dict[str, int] = {}

    def get(backend: str, path: str, params: dict[str, Any]) -> Any:
        key = fixture_key(backend, params)
        if key not in responses:
            raise BackendError(f"not recorded: {key}")
        i = seen.get(key, 0)
        seen[key] = i + 1
        return responses[key][min(i, len(responses[key]) - 1)]
    return get


def load_fixture(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


@dataclass
class Sample:
    labels: dict[str, str]
    value: float


class Backends:
    def __init__(self, get: GetFn) -> None:
        self.get = get

    # -- Prometheus ---------------------------------------------------------

    def promql(self, expr: str, at: float) -> list[Sample]:
        data = self.get("prometheus", "/api/v1/query", {"query": expr, "time": f"{at:.3f}"})
        if data.get("status") != "success":
            raise BackendError(f"prometheus: {data.get('error', 'query failed')}")
        result = data["data"]
        if result.get("resultType") == "scalar":
            return [Sample({}, float(result["result"][1]))]
        return [Sample(dict(r.get("metric", {})), float(r["value"][1])) for r in result.get("result", [])[:50]]

    def scalar(self, expr: str, at: float) -> float | None:
        """Sum of an instant vector; None when the series does not exist or is NaN."""
        values = [s.value for s in self.promql(expr, at) if s.value == s.value]
        return sum(values) if values else None

    # -- Loki ---------------------------------------------------------------

    def logql_scalar(self, expr: str, at: float) -> float | None:
        data = self.get("loki", "/loki/api/v1/query", {"query": expr, "time": int(at * 1e9)})
        if data.get("status") != "success":
            raise BackendError(f"loki: {data.get('error', 'query failed')}")
        return sum(float(r["value"][1]) for r in data.get("data", {}).get("result", []))  # no lines: 0

    def log_lines(self, query: str, start: float, end: float, limit: int = 200) -> list[tuple[dict, str]]:
        start = max(start, end - MAX_RANGE_S)
        data = self.get("loki", "/loki/api/v1/query_range", {
            "query": query, "start": int(start * 1e9), "end": int(end * 1e9),
            "limit": min(limit, 500), "direction": "backward"})
        out = []
        for stream in data.get("data", {}).get("result", []):
            for _ts, line, *meta in stream.get("values", []):
                labels = dict(stream.get("stream", {}))
                if meta and isinstance(meta[0], dict):  # structured metadata (Loki 3, categorize-labels)
                    labels.update(meta[0].get("structuredMetadata", {}))
                out.append((labels, line))
        return out[:limit]

    # -- Tempo --------------------------------------------------------------

    def traces(self, traceql: str, start: float, end: float, limit: int = 5) -> list[dict]:
        start = max(start, end - MAX_RANGE_S)
        data = self.get("tempo", "/api/search", {"q": traceql, "start": int(start), "end": int(end),
                                                 "limit": min(limit, 20)})
        return list(data.get("traces", []))[:limit]
