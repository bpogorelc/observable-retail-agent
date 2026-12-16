"""The observability stack's configuration: valid files, safe defaults, and a
contract between what the agent emits and what dashboards and alerts query."""

from __future__ import annotations

import dataclasses
import json
import re
from pathlib import Path

import pytest
import yaml
from opentelemetry.sdk.metrics.export import Histogram, Sum

from retail_agent import telemetry
from retail_agent.config import get_settings
from retail_agent.investigator.evidence import query_pack
from retail_agent.sim import Simulator, load_scenario
from tests.otel_support import _METRICS

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy"
DASHBOARDS = sorted((DEPLOY / "grafana" / "dashboards").glob("*.json"))
RULES = DEPLOY / "grafana" / "provisioning" / "alerting" / "rules.yaml"
SCENARIO_ALERTS = {"AgentErrorRateHigh", "AgentLatencyHigh", "LLMFallbackHigh", "WarehouseErrors", "SQLRepairRateHigh"}

_METRIC = re.compile(r"\b((?:agent|gen_ai)_[a-z_]+)\b")
_GROUPING = re.compile(r"\b(?:by|without)\s*\(([^)]*)\)")
_MATCHER = re.compile(r"\b([a-z_]+)\s*(?:=~|!~|!=|=)\s*\"")


def _yaml(path: Path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _prometheus_queries() -> list[tuple[str, str]]:
    """(where, expr) for every PromQL query in the dashboards and alert rules."""
    out = []
    for path in DASHBOARDS:
        for panel in json.loads(path.read_text(encoding="utf-8"))["panels"]:
            for t in panel.get("targets", []):
                if t.get("datasource", {}).get("type") == "prometheus":
                    out.append((f"{path.stem}: {panel['title']}", t["expr"]))
    for group in _yaml(RULES)["groups"]:
        for rule in group["rules"]:
            for q in rule["data"]:
                if q["datasourceUid"] == "prometheus":
                    out.append((f"alert {rule['title']}", q["model"]["expr"]))
    out += [("investigator", expr.format(w=600)) for expr in query_pack()]
    return out


def _prometheus_names(name: str, unit: str, data) -> set[str]:
    """Series names after Prometheus' OTLP translation (dots to underscores, unit
    suffix unless it is an annotation in braces, _total for counters)."""
    base = name.replace(".", "_")
    if unit == "s":
        base += "_seconds"
    if isinstance(data, Histogram):
        return {base, f"{base}_bucket", f"{base}_sum", f"{base}_count"}
    if isinstance(data, Sum) and data.is_monotonic:
        return {f"{base}_total"}
    return {base}


@pytest.fixture
def emitted(otel, tmp_path) -> set[str]:
    """Run short scenarios that exercise every instrument, then list the series names."""
    for name in ("llm-primary-outage", "warehouse-outage", "sql-regression"):
        sc = load_scenario(name)
        sc = dataclasses.replace(sc, phases=[dataclasses.replace(p, duration_s=60) for p in sc.phases])
        Simulator(sc, dataclasses.replace(get_settings(), state_dir=tmp_path / name), fast=True).run()
    with telemetry.turn_span("executive") as span:
        telemetry.record_turn({"intent": "analysis", "outcome": "answered", "latency_s": 1.0,
                               "security_events": ["input_blocked:x"]}, span)
    data = _METRICS.get_metrics_data()
    return {n for rm in data.resource_metrics for sm in rm.scope_metrics for m in sm.metrics
            for n in _prometheus_names(m.name, m.unit, m.data)}


def test_every_queried_metric_is_emitted(emitted):
    queries = _prometheus_queries()
    assert len(queries) > 20
    for where, expr in queries:
        missing = set(_METRIC.findall(_GROUPING.sub("", expr))) - emitted  # labels in by (...) are not series
        assert not missing, f"{where} queries {missing}, which the agent does not emit"


def test_every_queried_label_is_a_metric_label():
    allowed = {label.replace(".", "_") for label in telemetry.METRIC_LABELS} | {"le"}
    for where, expr in _prometheus_queries():
        used = {lbl.strip() for g in _GROUPING.findall(expr) for lbl in g.split(",") if lbl.strip()}
        used |= set(_MATCHER.findall(expr))
        assert used <= allowed, f"{where} uses unknown labels {used - allowed}"


def test_alert_rules_cover_every_scenario_and_carry_runbooks():
    rules = {r["title"]: r for g in _yaml(RULES)["groups"] for r in g["rules"]}
    assert set(rules) == SCENARIO_ALERTS
    scenario_alerts = {_yaml(p)["expect"]["alert"] for p in (ROOT / "scenarios").glob("*.yaml")}
    assert scenario_alerts <= set(rules)
    dashboards = {p.stem: {panel["id"] for panel in json.loads(p.read_text(encoding="utf-8"))["panels"]}
                  for p in DASHBOARDS}
    runbook = (ROOT / "docs" / "RUNBOOK.md").read_text(encoding="utf-8").lower()
    for title, rule in rules.items():
        ann = rule["annotations"]
        assert ann["summary"] and ann["description"], title
        # Grafana rejects a dashboard link without the panel id.
        assert int(ann["__panelId__"]) in dashboards[ann["__dashboardUid__"]], title
        assert f"## {title.lower()}" in runbook, f"docs/RUNBOOK.md has no section for {title}"
        # Alert annotations are templates, not interpolated like other provisioning files.
        assert "$$" not in ann["description"] and "$values.A.Value" in ann["description"], title


def test_dashboards_use_provisioned_datasources():
    uids = {d["uid"] for d in _yaml(DEPLOY / "grafana/provisioning/datasources/datasources.yaml")["datasources"]}
    for path in DASHBOARDS:
        d = json.loads(path.read_text(encoding="utf-8"))
        assert d["uid"] == path.stem
        for panel in d["panels"]:
            if panel["type"] != "row":
                assert panel["datasource"]["uid"] in uids, (path.stem, panel["title"])


def test_compose_pins_images_publishes_on_localhost_and_keeps_secrets_out():
    compose = _yaml(DEPLOY / "docker-compose.yml")
    for name, svc in compose["services"].items():
        if "image" in svc and "build" not in svc:
            assert re.search(r":v?\d+\.\d+\.\d+$", svc["image"]), f"{name}: pin an exact image version"
        for port in svc.get("ports", []):
            assert str(port).startswith("127.0.0.1:"), f"{name}: publish on localhost only"
        assert "env_file" not in svc, f"{name}: the stack runs offline and needs no secrets"
    ignored = (ROOT / ".dockerignore").read_text(encoding="utf-8").split()
    assert ".env" in ignored and "var" in ignored


def test_alerts_notify_the_investigator():
    compose = _yaml(DEPLOY / "docker-compose.yml")
    notif = _yaml(DEPLOY / "grafana/provisioning/alerting/notifications.yaml")
    (point,) = notif["contactPoints"]
    (receiver,) = point["receivers"]
    assert receiver["type"] == "webhook"
    assert receiver["settings"]["url"] == "http://investigator:8080/alerts"
    assert notif["policies"][0]["receiver"] == point["name"]
    inv = compose["services"]["investigator"]
    assert inv["command"] == ["serve"] and "ports" not in inv  # reachable from Grafana only
    assert inv["environment"]["GOOGLE_API_KEY"] == "${GOOGLE_API_KEY:-}"  # optional, from the shell
