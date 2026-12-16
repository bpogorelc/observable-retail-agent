"""Fault injection for the offline agent.

A `FaultSet` holds the faults active right now; the scenario runner swaps them
at phase boundaries. Two thin wrappers consult it on every call:

  * `FaultyModelCall` wraps one raw model request (below the router, so the
    router's retries, breakers and fallbacks react as they would in production);
  * `FaultyWarehouseClient` wraps the BigQuery client (below `BigQueryClient`,
    so its retries and breaker react too).

Fault types:
  error    raise a provider error (`code`, default 503) with probability `rate`
  latency  add `seconds` to every call
  bad_sql  break the SQL of a generated plan with probability `rate`
           (a column renamed to one that does not exist, as a model regression would)

`target` is `llm` or `warehouse`; `model` limits an llm fault to one model.
"""

from __future__ import annotations

import random
import re
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from retail_agent.agent.models import Plan

FAULT_TYPES = ("error", "latency", "bad_sql")
TARGETS = ("llm", "warehouse")


@dataclass(frozen=True)
class Fault:
    target: str
    type: str
    rate: float = 1.0
    seconds: float = 0.0
    code: int = 503
    model: str | None = None

    def __post_init__(self) -> None:
        if self.target not in TARGETS:
            raise ValueError(f"fault target must be one of {TARGETS}, got {self.target!r}")
        if self.type not in FAULT_TYPES:
            raise ValueError(f"fault type must be one of {FAULT_TYPES}, got {self.type!r}")
        if self.type == "bad_sql" and self.target != "llm":
            raise ValueError("bad_sql applies to the llm target")
        if not 0 <= self.rate <= 1:
            raise ValueError(f"fault rate must be within 0..1, got {self.rate}")

    def applies(self, target: str, model: str | None = None) -> bool:
        return self.target == target and (self.model is None or self.model == model)


class InjectedAPIError(Exception):
    """Shaped like google-genai's APIError: classified by its `code`."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(f"{code} {message}")
        self.code = code


_LLM_MESSAGES = {429: "RESOURCE_EXHAUSTED (injected)", 500: "INTERNAL (injected)",
                 503: "UNAVAILABLE. The model is overloaded (injected)", 504: "DEADLINE_EXCEEDED (injected)"}


class FaultSet:
    """The faults in effect; thread-safe, seeded."""

    def __init__(self, faults: Iterable[Fault] = (), seed: int = 0) -> None:
        self._faults = tuple(faults)
        self._rng = random.Random(seed)
        self._lock = threading.Lock()

    @property
    def active(self) -> tuple[Fault, ...]:
        return self._faults

    def set(self, faults: Iterable[Fault]) -> None:
        self._faults = tuple(faults)

    def clear(self) -> None:
        self._faults = ()

    def _hit(self, rate: float) -> bool:
        with self._lock:
            return self._rng.random() < rate

    def matching(self, target: str, model: str | None = None) -> list[Fault]:
        return [f for f in self._faults if f.applies(target, model)]

    def delay(self, target: str, model: str | None = None) -> float:
        return sum(f.seconds for f in self.matching(target, model) if f.type == "latency")

    def error(self, target: str, model: str | None = None) -> Fault | None:
        return next((f for f in self.matching(target, model) if f.type == "error" and self._hit(f.rate)), None)

    def breaks_sql(self, model: str | None = None) -> bool:
        return any(f.type == "bad_sql" and self._hit(f.rate) for f in self.matching("llm", model))


_COLUMN = re.compile(r"\b(sale_price|created_at|order_id|user_id|status|brand|category|cost)\b")


def break_sql(sql: str) -> str:
    """Rename the first well-known column to one that does not exist."""
    return _COLUMN.sub(lambda m: f"{m.group(1)}_v2", sql, count=1)


class FaultyModelCall:
    """Wraps a raw model call `(model, prompt, system, schema) -> LLMResponse`."""

    def __init__(self, call: Callable, faults: FaultSet, sleep: Callable[[float], None] = time.sleep) -> None:
        self.call, self.faults, self.sleep = call, faults, sleep

    def __call__(self, model, prompt, system, schema):
        delay = self.faults.delay("llm", model)
        if delay:
            self.sleep(delay)
        fault = self.faults.error("llm", model)
        if fault is not None:
            raise InjectedAPIError(fault.code, _LLM_MESSAGES.get(fault.code, "error (injected)"))
        resp = self.call(model, prompt, system, schema)
        resp.latency_s = round(resp.latency_s + delay, 3)
        if isinstance(resp.parsed, Plan) and resp.parsed.queries and self.faults.breaks_sql(model):
            for q in resp.parsed.queries:
                q.sql = break_sql(q.sql)
            resp.text = resp.parsed.model_dump_json()
        return resp


class FaultyWarehouseClient:
    """Wraps a `google.cloud.bigquery.Client`-like object (query, get_table)."""

    def __init__(self, client, faults: FaultSet, sleep: Callable[[float], None] = time.sleep) -> None:
        self.client, self.faults, self.sleep = client, faults, sleep

    def query(self, sql: str, job_config=None):
        from google.api_core import exceptions as gexc

        delay = self.faults.delay("warehouse")
        if delay:
            self.sleep(delay)
        fault = self.faults.error("warehouse")
        if fault is not None:
            raise gexc.from_http_status(fault.code, "Service unavailable (injected warehouse fault)")
        return self.client.query(sql, job_config=job_config)

    def get_table(self, ref: str):
        return self.client.get_table(ref)
