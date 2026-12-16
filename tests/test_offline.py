"""Offline mode: the whole agent runs with no API key and no cloud account."""

from __future__ import annotations

import dataclasses

import pytest
from google.api_core import exceptions as gexc

from retail_agent import cli
from retail_agent.agent.graph import new_turn_input
from retail_agent.cli import ChatSession
from retail_agent.config import get_settings, load_users
from retail_agent.golden import load_trios
from retail_agent.offline import OfflineBigQuery, build_offline_graph, offline_settings, offline_warehouse, synthesize
from retail_agent.tools.bigquery import QueryError, QueryErrorKind


def _noop(_: float) -> None:
    pass


@pytest.fixture
def settings(tmp_path):
    return dataclasses.replace(get_settings(), state_dir=tmp_path)


@pytest.fixture
def graph(settings):
    g, _ = build_offline_graph(settings, offline_warehouse(settings, sleep=_noop), sleep=_noop)
    return g


def _ask(graph, user_id: str, question: str) -> dict:
    return graph.invoke(new_turn_input(user_id, question), {"configurable": {"thread_id": f"t-{user_id}"}})


def test_every_golden_question_is_answered_offline_for_every_user(graph, settings):
    users = load_users(settings)
    for trio in load_trios(settings.golden_trios_dir):
        for uid, user in users.items():
            r = _ask(graph, uid, trio.question)
            assert r["plan"]["intent"] == "analysis", (uid, trio.id)
            assert [q["status"] for q in r["queries"]] == ["ok"], (uid, trio.id, r["queries"])
            assert "|" in r["answer"], "the answer shows the result table"
            if "brand" in r["queries"][0]["columns"] and not user.unrestricted:
                brands = {row[r["queries"][0]["columns"].index("brand")] for row in r["queries"][0]["rows"]}
                assert brands <= set(user.brands), (uid, trio.id, brands)


def test_offline_turn_records_model_calls_and_cost(graph):
    r = _ask(graph, "ceo", "Show me the revenue trend by month")
    calls = r["llm_calls"]
    assert [c["node"] for c in calls] == ["plan", "answer"]
    assert all(c["input_tokens"] > 0 and c["latency_s"] > 0 for c in calls)
    assert r["usage"]["cost_usd"] > 0  # priced like the configured models


def test_unrelated_message_gets_a_direct_reply(graph):
    r = _ask(graph, "ceo", "hello there")
    assert r["plan"]["intent"] == "smalltalk"
    assert "Offline demo" in r["answer"]
    assert not r.get("queries")


def test_synthetic_results_are_deterministic_and_shaped_by_the_sql():
    sql = ("SELECT FORMAT_DATE('%Y-%m', DATE(created_at)) AS month, SUM(sale_price) AS revenue, "
           "COUNT(*) AS orders, AVG(x) AS return_rate_pct FROM t GROUP BY month")
    a, b = synthesize(sql, seed=1), synthesize(sql, seed=1)
    assert a.equals(b)
    assert list(a.columns) == ["month", "revenue", "orders", "return_rate_pct"]
    assert len(a) == 12 and a["month"].is_monotonic_increasing
    assert (a["return_rate_pct"] < 100).all() and (a["orders"] >= 150).all()
    assert not a.equals(synthesize(sql, seed=2))


def test_limit_and_brand_scope_shape_the_rows():
    df = synthesize("SELECT p.brand, SUM(x) AS revenue FROM p WHERE brand IN ('Columbia', 'Carhartt') "
                    "GROUP BY 1 LIMIT 1")
    assert df["brand"].tolist() == ["Columbia"]


def test_unknown_column_fails_like_bigquery(settings):
    with pytest.raises(gexc.BadRequest, match="Unrecognized name: sales_price_v2"):
        OfflineBigQuery().query("SELECT SUM(sales_price_v2) AS revenue FROM `d.order_items`")
    bq = offline_warehouse(settings, sleep=_noop)
    with pytest.raises(QueryError) as err:
        bq.dry_run("SELECT SUM(sales_price_v2) AS revenue FROM `d.order_items`")
    assert err.value.kind == QueryErrorKind.SYNTAX and err.value.fixable_by_llm


def test_offline_state_is_kept_apart_from_live_state(settings):
    assert offline_settings(settings).state_dir == settings.state_dir / "offline"


def test_chat_session_runs_offline(tmp_path, monkeypatch):
    live = dataclasses.replace(get_settings(), state_dir=tmp_path)
    monkeypatch.setattr(cli, "get_settings", lambda: live)
    session = ChatSession(load_users(live)["denim_mgr"], offline=True)
    assert session.settings.state_dir == tmp_path / "offline"
    session.handle("Which brands generate the most revenue this year?")
    assert session.last_trace["outcome"] == "answered"
    assert session.last_trace["queries"][0]["scoped"]
    assert [c["name"] for c in session.bq.table_schema("products")][:2] == ["id", "cost"]
