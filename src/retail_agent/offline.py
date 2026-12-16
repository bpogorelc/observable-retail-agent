"""Offline mode: the full agent with no API key and no cloud account.

Only the two outermost calls are replaced, so everything above them (model
router, retries, circuit breakers, fallbacks, SQL firewall, result guard,
telemetry) runs exactly as in production:

  * `OfflineModel.call` stands in for one raw Gemini request. For a plan it
    picks the closest golden trio by lexical retrieval and returns its approved
    SQL; a repair returns the approved SQL again; an answer is a short lead
    sentence plus table markers, so every figure shown comes from the data.
    Latency and token counts are simulated from a seeded RNG.
  * `OfflineBigQuery` stands in for `google.cloud.bigquery.Client`. It parses
    the SQL with sqlglot, rejects unknown columns the way BigQuery does, and
    returns a deterministic DataFrame shaped by the query's output columns.

Use `python -m retail_agent --offline` (or AGENT_MODE=offline) for the chat,
and `python -m retail_agent.sim` for incident scenarios (see `chaos.py`).
"""

from __future__ import annotations

import hashlib
import random
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date
from types import SimpleNamespace

import pandas as pd
import sqlglot
from sqlglot import exp

from retail_agent.agent.models import Plan, PlannedQuery, QueryFix, Repair
from retail_agent.config import Settings
from retail_agent.golden import GoldenStore, GoldenTrio, load_trios
from retail_agent.llm import LLMResponse, ModelRouter
from retail_agent.resilience import CircuitBreaker, RateLimiter
from retail_agent.tools.bigquery import BigQueryClient

PROVIDER = "offline"


def _cols(spec: str) -> list[dict]:
    return [{"name": n, "type": t, "description": ""} for n, t in (c.split(":") for c in spec.split())]


# The thelook_ecommerce tables the agent may use, with BigQuery types.
SCHEMA: dict[str, list[dict]] = {
    "orders": _cols("order_id:INTEGER user_id:INTEGER status:STRING gender:STRING created_at:TIMESTAMP "
                    "returned_at:TIMESTAMP shipped_at:TIMESTAMP delivered_at:TIMESTAMP num_of_item:INTEGER"),
    "order_items": _cols("id:INTEGER order_id:INTEGER user_id:INTEGER product_id:INTEGER "
                         "inventory_item_id:INTEGER status:STRING created_at:TIMESTAMP shipped_at:TIMESTAMP "
                         "delivered_at:TIMESTAMP returned_at:TIMESTAMP sale_price:FLOAT"),
    "products": _cols("id:INTEGER cost:FLOAT category:STRING name:STRING brand:STRING retail_price:FLOAT "
                      "department:STRING sku:STRING distribution_center_id:INTEGER"),
    "users": _cols("id:INTEGER first_name:STRING last_name:STRING email:STRING age:INTEGER gender:STRING "
                   "state:STRING street_address:STRING postal_code:STRING city:STRING country:STRING "
                   "latitude:FLOAT longitude:FLOAT traffic_source:STRING created_at:TIMESTAMP "
                   "user_geom:GEOGRAPHY"),
}
_KNOWN_COLUMNS = {c["name"] for cols in SCHEMA.values() for c in cols}

VOCAB: dict[str, list[str]] = {
    "brand": ["Calvin Klein", "Levi's", "Columbia", "Carhartt", "Diesel", "Tommy Hilfiger", "Nike",
              "Allegra K", "Hanes", "Ray-Ban", "Quiksilver", "Volcom"],
    "category": ["Jeans", "Outerwear & Coats", "Tops & Tees", "Sweaters", "Swim", "Dresses", "Active",
                 "Accessories", "Shorts", "Intimates"],
    "country": ["China", "United States", "Brasil", "South Korea", "France", "United Kingdom", "Germany",
                "Spain", "Japan", "Australia"],
    "state": ["Guangdong", "California", "Texas", "Shanghai", "Sao Paulo", "England", "New York",
              "Florida", "Beijing", "Gyeonggi-do"],
    "traffic_source": ["Search", "Organic", "Facebook", "Email", "Display"],
    "age_band": ["18-24", "25-34", "35-44", "45-54", "55-64", "65+"],
    "department": ["Men", "Women"],
    "status": ["Complete", "Shipped", "Processing", "Cancelled", "Returned"],
}
_RATE = re.compile(r"(pct|rate|share|percent)")
_MONEY = re.compile(r"(revenue|price|value|margin|cost|spend|change|sales)")


def _months(n: int) -> list[str]:
    """The last n full months, oldest first (YYYY-MM)."""
    y, m = date.today().year, date.today().month
    out = []
    for _ in range(n):
        m -= 1
        if m == 0:
            y, m = y - 1, 12
        out.append(f"{y:04d}-{m:02d}")
    return out[::-1]


def _seed(*parts: object) -> int:
    return int(hashlib.sha256("|".join(map(str, parts)).encode()).hexdigest()[:12], 16)


def _scope_brands(tree: exp.Expression) -> list[str]:
    """Brands named in a `brand IN (...)` filter (the firewall's brand scope)."""
    for node in tree.find_all(exp.In):
        if isinstance(node.this, exp.Column) and node.this.name.lower() == "brand":
            values = [e.this for e in node.expressions if isinstance(e, exp.Literal) and e.is_string]
            if values:
                return values
    return []


def synthesize(sql: str, seed: int = 0) -> pd.DataFrame:
    """A deterministic result with the query's output columns: one categorical
    dimension (months, brands, categories...) and plausible numeric measures."""
    tree = sqlglot.parse_one(sql, read="bigquery")
    names = [s.alias_or_name for s in tree.selects]
    rng = random.Random(_seed(seed, sql))
    vocab: dict[str, list[str]] = {**VOCAB, "brand": _scope_brands(tree) or VOCAB["brand"],
                                   "month": _months(12), "year": [str(date.today().year - i) for i in (3, 2, 1)]}
    dims = [n for n in names if n in vocab]
    n_rows = len(vocab[dims[0]]) if dims else 1
    limit = tree.args.get("limit")
    if limit is not None and isinstance(limit.expression, exp.Literal):
        n_rows = min(n_rows, int(limit.expression.this))
    data: dict[str, list] = {}
    for name in names:
        if name in vocab:
            data[name] = vocab[name][:n_rows]
        elif _RATE.search(name):
            data[name] = [round(rng.uniform(2, 45), 1) for _ in range(n_rows)]
        elif _MONEY.search(name):
            data[name] = [round(rng.uniform(5_000, 900_000), 2) for _ in range(n_rows)]
        else:  # counts: orders, customers, items
            data[name] = [rng.randint(150, 12_000) for _ in range(n_rows)]
    return pd.DataFrame(data, columns=names)


# ---------------------------------------------------------------------------
# warehouse
# ---------------------------------------------------------------------------


@dataclass
class _Job:
    total_bytes_processed: int
    df: pd.DataFrame | None = None

    def result(self, timeout=None, max_results=None):
        df = self.df if self.df is not None else pd.DataFrame()
        return SimpleNamespace(to_dataframe=lambda: df.head(max_results) if max_results else df)


class OfflineBigQuery:
    """Stand-in for `google.cloud.bigquery.Client` (only what BigQueryClient uses)."""

    def __init__(self, seed: int = 0, latency_s: Callable[[], float] | None = None,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.seed = seed
        self.latency_s = latency_s or (lambda: 0.0)
        self.sleep = sleep

    def query(self, sql: str, job_config=None) -> _Job:
        from google.api_core import exceptions as gexc

        try:
            tree = sqlglot.parse_one(sql, read="bigquery")
        except sqlglot.errors.SqlglotError as exc:
            raise gexc.BadRequest(f"Syntax error: {str(exc)[:200]}") from exc
        aliases = {a.alias for a in tree.find_all(exp.Alias)} | {c.alias for c in tree.find_all(exp.CTE)}
        for col in tree.find_all(exp.Column):
            if col.name and col.name not in _KNOWN_COLUMNS and col.name not in aliases:
                raise gexc.BadRequest(f"Unrecognized name: {col.name}")
        tables = {t.name for t in tree.find_all(exp.Table)}
        scanned = sum({"order_items": 12, "orders": 6, "products": 2, "users": 9}.get(t, 1) for t in tables)
        bytes_ = scanned * 1_000_000 + _seed(sql) % 1_000_000
        if getattr(job_config, "dry_run", False):
            return _Job(bytes_)
        self.sleep(self.latency_s())
        return _Job(bytes_, synthesize(sql, self.seed))

    def get_table(self, ref: str):
        table = ref.rsplit(".", 1)[-1]
        fields = [SimpleNamespace(name=c["name"], field_type=c["type"], description="") for c in SCHEMA[table]]
        return SimpleNamespace(schema=fields)


# ---------------------------------------------------------------------------
# model
# ---------------------------------------------------------------------------

_CURRENT = re.compile(r"Current message:\n(.*?)(?:\n\nNote:|\Z)", re.S)
_FAILURE = re.compile(r"^\[(\d+)\] purpose: (.*)$", re.M)
_RESULT = re.compile(r"^### Result (\d+):", re.M)
_REPORT = re.compile(r"\breport\b", re.I)


class OfflineModel:
    """Answers the agent's three kinds of model call from the golden trios.
    `call` has the signature ModelRouter expects for one raw request."""

    def __init__(self, trios: list[GoldenTrio], *, seed: int = 0, min_score: float = 0.3,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.trios = trios
        self.store = GoldenStore(trios, min_lexical_score=min_score)
        self.sql_by_purpose = {t.question: t.sql.strip() for t in trios}
        self.rng = random.Random(seed)
        self.sleep = sleep

    def call(self, model: str, prompt: str, system: str | None, schema) -> LLMResponse:
        if schema is Plan:
            parsed = self._plan(prompt)
        elif schema is Repair:
            parsed = self._repair(prompt)
        elif schema is None:
            parsed = None
        else:
            raise ValueError(f"offline model cannot produce {schema.__name__}")
        text = parsed.model_dump_json() if parsed is not None else self._answer(prompt)
        latency = self.rng.lognormvariate(-0.6, 0.35)  # median ~0.55 s
        self.sleep(latency)
        return LLMResponse(text=text, parsed=parsed, model=model,
                           input_tokens=(len(prompt) + len(system or "")) // 4,
                           output_tokens=max(len(text) // 4, 1), latency_s=round(latency, 3))

    def _plan(self, prompt: str) -> Plan:
        m = _CURRENT.search(prompt)
        question = (m.group(1) if m else prompt).strip()
        matches = self.store.search(question, k=1)
        if not matches:
            examples = "; ".join(t.question for t in self.trios[:3])
            return Plan(intent="smalltalk", standalone_question=question,
                        reply=f"Offline demo: I answer the approved example questions, for instance: {examples}")
        trio = matches[0].trio
        return Plan(intent="analysis", standalone_question=question,
                    response_format="report" if _REPORT.search(question) else "answer",
                    queries=[PlannedQuery(purpose=trio.question, sql=trio.sql.strip())])

    def _repair(self, prompt: str) -> Repair:
        fixes = []
        for idx, purpose in _FAILURE.findall(prompt):
            sql = self.sql_by_purpose.get(purpose.strip())
            fixes.append(QueryFix(index=int(idx), sql=sql or "", accept_empty=sql is None))
        return Repair(fixes=fixes)

    @staticmethod
    def _answer(prompt: str) -> str:
        m = re.search(r"As understood in context: (.*)", prompt)
        topic = (m.group(1) if m else "your question").strip().rstrip("?")
        tables = "\n\n".join(f"[[TABLE {n}]]" for n in _RESULT.findall(prompt))
        return f"Here is what the data shows for: {topic}.\n\n{tables}".strip()


# ---------------------------------------------------------------------------
# wiring
# ---------------------------------------------------------------------------


def offline_settings(settings: Settings) -> Settings:
    """Offline runs keep their own state (traces, reports, quota counters) and
    never touch the live agent's files."""
    return replace(settings, state_dir=settings.state_dir / "offline")


def offline_warehouse(settings: Settings, *, seed: int = 0, faults=None,
                      sleep: Callable[[float], None] = time.sleep,
                      clock: Callable[[], float] = time.monotonic) -> BigQueryClient:
    rng = random.Random(seed + 1)
    client = OfflineBigQuery(seed, latency_s=lambda: rng.lognormvariate(-1.6, 0.4), sleep=sleep)
    if faults is not None:
        from retail_agent.chaos import FaultyWarehouseClient

        client = FaultyWarehouseClient(client, faults, sleep=sleep)
    bq = BigQueryClient(settings, client=client, sleep=sleep)
    bq.breaker = CircuitBreaker("bigquery", failure_threshold=3, cooldown_s=30, clock=clock)
    return bq


def build_offline_graph(settings: Settings, bq: BigQueryClient, *, reports=None, memory=None,
                        checkpointer=None, seed: int = 0, faults=None,
                        sleep: Callable[[float], None] = time.sleep,
                        clock: Callable[[], float] = time.monotonic):
    """The agent graph with the offline model; `bq` comes from `offline_warehouse`.
    Returns (graph, router)."""
    from langgraph.checkpoint.memory import MemorySaver

    from retail_agent.agent.graph import AgentDeps, build_graph
    from retail_agent.config import load_users
    from retail_agent.safety.sql_firewall import SQLFirewall
    from retail_agent.schema_context import schema_prompt

    trios = load_trios(settings.golden_trios_dir)
    model = OfflineModel(trios, seed=seed, min_score=settings.golden_min_lexical_score, sleep=sleep)
    call = model.call
    if faults is not None:
        from retail_agent.chaos import FaultyModelCall

        call = FaultyModelCall(call, faults, sleep=sleep)
    # No provider quotas offline: an empty limits table never throttles.
    limiter = RateLimiter({}, None, sleep=sleep)
    router = ModelRouter(call, settings, limiter=limiter, sleep=sleep, clock=clock, provider=PROVIDER)
    schema = {t: bq.table_schema(t) for t in settings.bigquery.allowed_tables}
    deps = AgentDeps(
        llm=router,
        warehouse=bq,
        settings=settings,
        schema_text=schema_prompt(schema, settings),
        users=load_users(settings),
        firewall=SQLFirewall(schema, settings),
        reports=reports,
        golden=GoldenStore(trios, min_lexical_score=settings.golden_min_lexical_score),
        memory=memory,
    )
    return build_graph(deps, checkpointer=checkpointer or MemorySaver()), router
