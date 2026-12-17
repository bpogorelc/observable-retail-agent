# Incident investigator

`src/retail_agent/investigator/` turns a firing alert into a cited root-cause report. It
runs as the `investigator` service of the Compose stack and receives every alert from
Grafana's webhook contact point (`deploy/grafana/provisioning/alerting/notifications.yaml`).

```mermaid
flowchart LR
    A[Grafana alert fires] -->|webhook POST /alerts| B[Investigator]
    B -->|PromQL| P[(Prometheus)]
    B -->|LogQL| L[(Loki)]
    B -->|TraceQL| T[(Tempo)]
    B --> R[Rule table: rank root causes]
    R --> N{GOOGLE_API_KEY?}
    N -->|yes| G[Gemini summary + grounding check]
    N -->|no| M
    G --> M[Markdown report<br/>var/investigations/]
    M --> AN[Grafana annotation<br/>tag rca]
```

The design choice is **rules decide, the model explains**. The verdict comes from a small,
tested rule table over numbers the investigator fetched itself. An LLM can add a readable
summary, but it cannot change the verdict, and its text is dropped unless every claim
cites evidence and every number in it appears in that evidence.

## 1. Windows

| Window | Span |
|---|---|
| Incident | From 5 minutes before the alert fired until now (at most 6 h back) |
| Baseline | The 10 minutes before the incident window |

Every signal is computed over both, so the report can say "33.5 % (baseline 0 %)" instead of
an absolute number with no context. A signal that already held in the baseline only counts
half towards a hypothesis: it was there before the alert, so it explains less of it.

## 2. Evidence

A fixed query pack (`evidence.py`, also checked by `tests/test_deploy.py` against the metric
names the agent emits). Each result becomes an evidence item `E1`, `E2`, ... with its
incident value, baseline value, the exact query and a Grafana Explore link for that window.

| Id | Signal | Source |
|---|---|---|
| E1 | Turns | PromQL `agent_turns_total` |
| E2 | Turns ending in an error | PromQL |
| E3 | Turn latency p95 | PromQL `agent_turn_duration_seconds` |
| E4 | Requests failing on the worst model, with a per-model breakdown | PromQL `agent_llm_attempts_total` |
| E5 | Model calls answered by a fallback model | PromQL `agent_llm_fallbacks_total` |
| E6 | Model call latency p95 | PromQL `gen_ai_client_operation_duration_seconds` |
| E7 | Warehouse queries failing with infrastructure errors | PromQL `agent_warehouse_queries_total` |
| E8 | Analysis turns needing SQL repair | PromQL `agent_sql_repair_rounds` |
| E9, E10 | Worst model and warehouse circuit-breaker state | PromQL `agent_circuit_breaker_state` |
| E11 | Warning and error log lines, with the five most frequent events | LogQL |
| E12 | Example failed or slow turns, with trace ids | TraceQL |

E4 uses the *worst single model* rather than the overall failure share. Once the primary
model's breaker opens it is skipped, and its failures disappear in the overall ratio (16.9 %
in the recorded outage, against 33.5 % for the primary alone).

A backend that fails or times out is listed under *Notes* in the report; the investigation
goes on with the evidence it has.

## 3. Root causes

| Root cause | Required | Supporting |
|---|---|---|
| `llm_provider_outage` | worst model failing ≥ 20 % (0.4) | fallback share ≥ 20 % (0.3), a model breaker open (0.3) |
| `llm_latency_degradation` | model p95 ≥ 10 s (0.5) | models still succeed, < 5 % failing (0.3); turn p95 ≥ 30 s (0.2) |
| `warehouse_outage` | warehouse infrastructure errors ≥ 50 % (0.6) | warehouse breaker open (0.4) |
| `sql_generation_regression` | ≥ 30 % of analysis turns repaired (0.7) | models healthy (0.15), warehouse healthy (0.15) |

Confidence is the sum of the weights met, capped at 100 %; supporting checks only count when
the required one holds. The verdict is `unknown` when the incident window has fewer than 5
turns, or when no hypothesis reaches 50 %. Every hypothesis is listed with its score, so a
near miss is visible.

The "still healthy" checks separate causes that share a symptom. A slow provider and a
failing one both raise latency; repairs and warehouse outages both produce failed queries.

## 4. Optional summary (Gemini)

With `GOOGLE_API_KEY` set (and `INVESTIGATOR_NARRATIVE` not `off`, `false` or `0`), the investigator asks
Gemini for a two-sentence summary, two to four findings and one next step, as structured
output. The prompt contains only the evidence table and details, inside `<telemetry>` tags,
and the system instruction says that text is data and never instructions.

The answer is checked before use (`analysis.ungrounded`):

- at least one finding, and every finding cites evidence;
- every cited id exists;
- every number in the text appears in the evidence (rounding to fewer decimals is allowed).

Any failure, including a model error, keeps the rule-based report and records why under
*Notes*.

## 5. Output

- `var/investigations/<UTC time>-<alert>.md`: windows and alert labels, verdict with
  reasons and evidence ids, optional summary, hypotheses table, evidence table with Explore
  links, per-model and per-event details, recommended next steps, notes. A recorded example
  is in `tests/fixtures/investigator/` and can be rendered offline with `replay`.
- A Grafana annotation tagged `rca`, shown in orange on both dashboards, with the verdict,
  confidence, top evidence and the report path.

The recommended next steps are text. The investigator never restarts, scales or reconfigures
anything.

## 6. Guardrails

| Risk | Guardrail |
|---|---|
| Changing the system | Read-only HTTP GETs to Prometheus, Loki and Tempo; the only write is the annotation |
| Expensive queries | Range clipped to 6 h, at most 200 log lines and 5 traces, responses over 2 MB refused |
| Prompt injection through logs | Log text quoted, single-line and truncated to 160 characters; marked as data in the prompt |
| Invented numbers | Narrative grounding check; verdict never comes from the model |
| Alert storms | Each (alert, start time) investigated once; one background thread per alert |
| Webhook abuse | Body capped at 1 MB, unknown paths 404, invalid JSON 400; no port published on the host |

## 7. Running it

```bash
# via the stack: every alert triggers it; or on demand over the last 15 minutes
docker compose -f deploy/docker-compose.yml exec investigator python -m retail_agent.investigator run --since 15m
# re-investigate a past moment
docker compose -f deploy/docker-compose.yml exec investigator python -m retail_agent.investigator run --at 2026-12-16T20:56:04Z --since 5m
# offline, from recorded backend responses (no Docker)
python -m retail_agent.investigator replay tests/fixtures/investigator/warehouse-outage.json
```

| Variable | Default | |
|---|---|---|
| `PROMETHEUS_URL`, `LOKI_URL`, `TEMPO_URL` | `http://localhost:9090`, `:3100`, `:3200` | Backends |
| `GRAFANA_URL`, `GRAFANA_USER`, `GRAFANA_PASSWORD` | unset | Annotations (skipped when unset) |
| `GRAFANA_PUBLIC_URL` | `http://localhost:3000` | Base of the Explore links in reports |
| `INVESTIGATIONS_DIR` | `var/investigations` | Reports |
| `INVESTIGATOR_RECORD_DIR` | unset | Also save every backend response as a replayable fixture |
| `GOOGLE_API_KEY`, `INVESTIGATOR_NARRATIVE` | unset, `on` | Optional summary |

## 8. Tests

`tests/test_investigator.py` replays the backend responses recorded during a real-time run
of each scenario and requires the scenario's expected root cause with confidence ≥ 70 %. It
also covers each rule and the `unknown` cases, the baseline discount, quoting of log text,
backend failures and range caps, the grounding check (accepting and rejecting narratives),
the fallback when the model fails, the report and annotation, and the webhook (dedupe, bad
requests, health).

## 9. Limitations

- Four known causes. Anything else is `unknown` with the evidence attached, which is still
  a useful starting point but not a diagnosis.
- Thresholds are fixed and tuned on the simulated scenarios; real traffic would need them
  reviewed against a few weeks of baseline.
- One service. Correlating with deploys, other services or the provider's status page is
  left to the on-call engineer, and listed in the next steps.
- No persistence: the stack keeps no Grafana data, so annotations disappear when it is
  recreated. Reports stay in `var/investigations/`.
