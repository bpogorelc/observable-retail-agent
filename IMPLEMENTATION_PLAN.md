# Implementation plan: observable-retail-agent

Status: **proposed** · Date: 2026-12-13 · Budget: **6–8 hours** of focused work.

The retail analytics agent (LangGraph + Gemini + BigQuery) becomes the *system
under observation*. It gets OpenTelemetry traces, metrics and logs, a local
Grafana stack, reproducible incident scenarios, and a small **incident
investigator** that reads the telemetry when an alert fires and writes a
root-cause report with cited evidence. Everything runs offline with one
command, without API keys.

Guiding rule: the smallest set of standard parts that tells the whole story.
Anything that does not fit the budget is listed under [Later](#8-later-out-of-scope).

---

## 1. Baseline

Verified on 2026-12-13 (Python 3.11.8, fresh virtual environment):
`pytest` **360 passed** · `ruff check .` clean · glossary check 0 problems.

Everything the agent does today must keep working, and the existing tests stay
green: graph routes, safety chain (input guard, SQL firewall, result guard, PII
scrub, figure check), resilience (rate limiter, circuit breakers, retries, model
fallback, budgets), golden trios, glossary, memory, saved reports with confirmed
hard delete, persona gate, CLI commands and the live evaluation harness.

## 2. Observability audit (summary)

**Keep.** `observability.py` writes one rich JSON trace per turn (node timeline,
model calls with tokens/cost/retries/fallbacks, queries, safety events, outcome),
scrubs PII everywhere, never keeps a deleted report's text, records prompts only
when switched on, and puts a trace id on every log line. `/trace`, `/stats` and
`/rate` stay as they are.

**Gaps this plan closes.**

| # | Gap | Fix |
|---|---|---|
| G1 | No OpenTelemetry; trace id is a custom 12-hex string | OTel spans; the JSONL record uses the OTel trace id |
| G2 | Flat node timeline, no parent/child, model calls and queries invisible as structure | Span per node, model call and query |
| G3 | Model latency covers only the successful attempt; failed attempts and backoff untimed; an unservable call is recorded as model `(unavailable)` | One span per logical call (includes retries and backoff), an event per failed attempt |
| G4 | Breaker state, breaker transitions and quota usage are only log lines | Gauges and counters |
| G5 | Metrics exist only as on-demand aggregates over local files | OTel metrics → Prometheus |
| G6 | Plain-text logs in a local file only | Logs over OTLP to Loki, correlated by trace id |
| G7 | No way to reproduce an incident; live mode needs keys and a billed GCP project | Offline mode + fault injection + scenarios |

**Known gaps left as-is** (documented, not fixed): the `degraded` outcome is
detected by matching answer wording; JSONL traces have no retention limit.

## 3. Target architecture

```mermaid
flowchart LR
    SIM[Scenario runner<br/>agent in-process + fault injector] -- OTLP traces, metrics, logs --> COL[OpenTelemetry Collector]
    COL --> TEMPO[Tempo]
    COL --> LOKI[Loki]
    COL --> PROM[Prometheus<br/>OTLP receiver]
    GRAF[Grafana<br/>dashboards + alerting] --> PROM & TEMPO & LOKI
    GRAF -- alert webhook --> INV[Investigator<br/>one HTTP endpoint]
    INV -- PromQL / LogQL / TraceQL --> PROM & LOKI & TEMPO
    INV -- annotation --> GRAF
```

The loop: a scenario injects a fault → the agent degrades gracefully and emits
telemetry → a Grafana alert fires → the investigator queries the three backends,
ranks hypotheses, writes a Markdown report and posts a Grafana annotation → the
scenario's expected root cause scores the result.

### Decisions

| Decision | Why |
|---|---|
| **OTel SDK for all three signals, pushed over OTLP to one Collector** | One pipeline, vendor neutral. Push suits short-lived scenario runs: no scrape target to keep alive, so no agent HTTP server is needed |
| **Prometheus ingests OTLP natively** (`--web.enable-otlp-receiver`) | No extra exporter component; standard Prometheus names (`agent_turns_total`, `..._seconds_bucket`) |
| **OTel GenAI semantic conventions** (`gen_ai.*`) for model spans and metrics, names kept in one module | Standard attribute names; easy to follow future renames |
| **No content in telemetry by default.** Spans and logs carry ids, models, tokens, status, sizes; prompts, answers and SQL text stay out unless `observability.capture_content` is on (then PII-scrubbed) | Same privacy stance as the existing traces |
| **The JSONL turn trace stays** as the content-level record, keyed by the OTel trace id | No functionality lost; `/trace <id>` and Tempo show the same turn |
| **Label allow-list for metrics** (`intent`, `outcome`, `node`, `model`, `error_type`, `dependency`, `status`); never user, thread, trace id or SQL | Prometheus cardinality; per-user detail lives in traces |
| **Instrument at existing seams only**: `_timed` node wrapper, `ModelRouter`, `BigQueryClient._guarded`, `CircuitBreaker`, `RateLimiter`, the turn wrapper | Small diff, no agent logic changes |
| **Telemetry off unless configured** (standard `OTEL_*` env vars) | Unit tests and the plain CLI behave exactly as today |
| **Investigator is read-only and bounded**; deterministic evidence first, LLM narrative optional | Cheap, testable, works offline; recommends fixes, never acts |

## 4. Work packages

Estimates are for one experienced engineer; each package ends with tests green.

### WP1. Telemetry foundation, about 1.5 h

New `src/retail_agent/telemetry.py` (one module):

- `setup_telemetry(service_name)`: tracer, meter and logger providers with
  resource attributes `service.name`, `service.version`, `deployment.environment`,
  `agent.mode`; OTLP/HTTP exporters; no-op unless `OTEL_EXPORTER_OTLP_ENDPOINT` is set.
- Spans:
  - `agent.turn` around each turn (CLI and scenario runner), with `user.role`, `agent.intent`,
    `agent.outcome`, `agent.cost_usd`, `agent.repair_rounds`; its trace id becomes the JSONL
    trace id (`TraceStore.get` accepts a unique prefix, so short ids still work);
  - `agent.node <name>` from `_timed` (the existing `node_timings` stay unchanged);
  - `gen_ai.chat <model>` from `ModelRouter.generate`: `gen_ai.operation.name`,
    `gen_ai.provider.name`, `gen_ai.request.model`, `gen_ai.response.model`,
    `gen_ai.usage.input_tokens` / `output_tokens`, `error.type`, plus events for each
    failed attempt, rate-limit wait and circuit-breaker skip;
  - `warehouse.query` from the `execute` node and `BigQueryClient`: status, error kind,
    rows, bytes, transport retries.
- Errors set span status `ERROR`; graceful degradation stays `OK` with `agent.degraded=true`.
- Logs: an OTel logging handler next to the existing file handler, so every record reaches
  Loki with `trace_id` / `span_id`. The ~10 most useful events (`llm.retry`,
  `llm.call_failed`, `circuit.opened`, `query.failed`, `security.*`, `budget.*`) get
  structured `extra` fields.
- First task: a test proving LangGraph runs nodes with the turn's context (spans nest
  correctly); if not, pass the parent context through `RunnableConfig` in `_timed`.

Tests (in-memory exporters): span tree for the happy path, a repair loop and model
failover; no PII or content in exported attributes by default.

### WP2. Metrics, about 45 min

Recorded at the same seams as WP1:

| Metric (Prometheus name) | Type | Labels |
|---|---|---|
| `agent_turns_total` | counter | `intent`, `outcome` |
| `agent_turn_duration_seconds` | histogram | `intent`, `outcome` |
| `agent_node_duration_seconds` | histogram | `node` |
| `gen_ai_client_operation_duration_seconds` | histogram | `gen_ai_request_model`, `error_type` |
| `gen_ai_client_token_usage` | histogram | `gen_ai_request_model`, `gen_ai_token_type` |
| `agent_llm_attempts_total` | counter | `model`, `result` (`ok`, `transient`, `timeout`, `daily_quota`, `model_error`) |
| `agent_llm_fallbacks_total` | counter | `model` (the one that answered) |
| `agent_llm_cost_usd_total` | counter | `model` |
| `agent_circuit_breaker_state` | gauge | `dependency` (0 closed, 1 half-open, 2 open) |
| `agent_warehouse_queries_total` | counter | `status`, `error_kind` |
| `agent_warehouse_duration_seconds` | histogram | `operation` (`dry_run`, `execute`) |
| `agent_sql_repair_rounds` | histogram | — |
| `agent_safety_events_total` | counter | `type` |

`CircuitBreaker` gets an optional `on_transition` callback (default no-op). A test checks
that every instrument uses only allow-listed labels.

### WP3. Offline mode, about 1 h

`src/retail_agent/offline.py`, selected by `AGENT_MODE=offline` (default in Docker) or
`python -m retail_agent --offline`:

- **OfflineModel** replaces one raw Gemini request, below the real `ModelRouter`, so
  retries, breakers and fallback between the configured models work unchanged: for a plan,
  it picks the closest golden trio with the existing lexical retrieval and returns its
  approved SQL (the firewall still applies brand scoping); answers are a lead sentence plus
  table markers, so every figure comes from the data; repairs return the approved SQL.
  Token counts are estimated from text length and latency is drawn from a seeded
  distribution, so metrics look realistic.
- **OfflineBigQuery** replaces the Google BigQuery client, below the real `BigQueryClient`
  (retries, breaker, error classification): parses the SQL with sqlglot, rejects unknown
  columns, takes the output column names and returns a seeded, deterministic DataFrame
  (categorical columns from a fixed brand/category/month vocabulary, numeric columns from
  seeded ranges). Bytes scanned are estimated from the tables referenced.
- Test: every golden trio runs end to end offline for every user without errors.

### WP4. Fault injection and scenarios, about 45 min

- `src/retail_agent/chaos.py`: `FaultyModelCall` and `FaultyWarehouseClient` wrappers around
  the two replaced calls, with fault types `error(code, rate)`, `latency(seconds)`,
  `bad_sql(rate)`; seeded RNG. A simulated clock lets `--fast` skip sleeps while backoff and
  breaker cooldowns still behave as in real time.
- `scenarios/*.yaml`: seed, traffic rate, question mix, phases (`baseline`, `fault`,
  `recovery`), expected alert and expected root cause.
- Runner: `python -m retail_agent.sim run <scenario>` runs the offline agent in-process,
  switches faults at phase boundaries, writes Grafana annotations for the phases (when
  Grafana is reachable) and prints the outcome. `--fast` compresses time for tests.

| Scenario | Fault | Expected alert | Root cause |
|---|---|---|---|
| `llm-primary-outage` | primary model 503 at 90 % | `LLMFallbackHigh` | `llm_provider_outage` |
| `llm-latency` | primary model +20 s per call | `AgentLatencyHigh` | `llm_latency_degradation` |
| `warehouse-outage` | warehouse 503 | `WarehouseErrors` | `warehouse_outage` |
| `sql-regression` | 50 % of generated SQL broken | `SQLRepairRateHigh` | `sql_generation_regression` |

Test: each scenario in `--fast` mode with in-memory exporters moves its expected metric
(for example fallbacks > 0 and breaker open for the outage).

### WP5. Docker Compose stack, dashboards and alerts, about 2 h

`deploy/` with pinned image versions:

- `docker-compose.yml`: `otel-collector`, `prometheus`, `tempo`, `loki`, `grafana`,
  `investigator`, and a `sim` service (`docker compose run --rm sim <scenario>`).
  Single-binary Tempo and Loki with local storage, healthchecks, only Grafana (3000) published.
- `Dockerfile`: `python:3.11-slim`, non-root, one image for `sim` and `investigator`.
- Collector: OTLP receiver → `memory_limiter`, `batch` → Tempo, Loki (OTLP), Prometheus (OTLP).
- Grafana provisioning: datasources with trace ↔ logs links (Tempo `tracesToLogsV2`, Loki
  derived field on `trace_id`), two dashboards, alert rules and the investigator webhook
  contact point.
- **Dashboards**:
  1. *Agent overview*: turns by outcome, error ratio, p50/p95 turn latency, cost per question,
     SQL repair rate, safety events, alert and RCA annotations, recent error logs.
  2. *Dependencies*: model attempts by result and model, model latency, fallbacks, breaker state
     timeline, tokens and cost by model, warehouse queries and latency.
- **Alerts** (each with `summary`, `runbook_url` and dashboard link):

  | Alert | Condition (sketch) |
  |---|---|
  | `AgentErrorRateHigh` | error turns / all turns > 5 % for 2 m |
  | `AgentLatencyHigh` | p95 turn latency > 30 s for 2 m |
  | `LLMFallbackHigh` | fallbacks / model calls > 20 % for 2 m, or any LLM breaker open |
  | `WarehouseErrors` | warehouse error ratio > 50 % for 2 m |
  | `SQLRepairRateHigh` | turns needing repair > 40 % for 5 m |

- `Makefile` targets `up`, `down`, `scenario S=…`, `test`, `lint`, with the raw `docker compose`
  commands repeated in the README for Windows users without `make`.
- Contract test: every metric referenced by a dashboard panel or alert rule exists in the
  instrument list.

### WP6. Incident investigator, about 1.5 h

`src/retail_agent/investigator/` (small, linear; no graph needed). As built:

1. **Triage**: parse the Grafana webhook payload (alert name, labels, `startsAt`); incident
   window `startsAt − 5 m … now`, baseline window = the 10 m before it (scenario baselines
   are short, so a longer baseline would mostly hold other runs).
2. **Evidence** (deterministic, `evidence.py`): a fixed pack of PromQL queries (turns, error
   ratio, turn and model latency p95, failing model requests with a per-model breakdown,
   fallbacks, breaker states, warehouse errors, SQL repair rate), each over the incident and
   the baseline window; one LogQL count plus the top warning/error events; one TraceQL search
   for example failed or slow traces. Each result is an evidence item `E1…En` with a value,
   a baseline and a Grafana Explore link.
3. **Hypotheses** (`analysis.py`): a rule table, one required signal and weighted supporting
   signals per root cause; a signal already present in the baseline counts half; `unknown`
   below 5 turns or confidence 0.5.
4. **Narrative (optional)**: with a Gemini key, `GeminiClient` writes a summary as structured
   output. Every finding must cite a valid evidence id and every number must appear in the
   evidence (rounding allowed); otherwise the deterministic report is used.
5. **Output**: `var/investigations/<id>.md` and a Grafana annotation tagged `rca`.
6. **Entry points**: `POST /alerts` (standard-library HTTP server: one endpoint needs no
   framework), `python -m retail_agent.investigator run --since 15m`, and `replay <fixture>`
   for offline runs from recorded responses.
7. **Guardrails**: read-only HTTP GETs, query range ≤ 6 h, capped result sizes, telemetry
   text quoted and truncated, and marked as data in the LLM prompt; each alert start is
   investigated once.

Tests: recorded Prometheus/Loki/Tempo responses per scenario (JSON fixtures captured from
real-time runs); the investigator names the right root cause for all four; rules, grounding
check, report, webhook and backend failure handling are tested with fakes.

### WP7. Documentation and CI, about 45 min

As built:

- README: a two-command quickstart (`make up`, `make scenario S=llm-primary-outage`, open
  Grafana) with the stack diagram and screenshots of both dashboards during the outage,
  including the investigator's annotation; then the existing agent sections.
- `docs/OBSERVABILITY.md`: spans, metrics, logs, label and privacy rules, plus how to send
  telemetry to another OTLP backend and a table of design decisions.
- `docs/INVESTIGATOR.md`: windows, the evidence pack, the root-cause rules, the grounded
  summary, output, guardrails and limitations. The scenarios and runbooks stay in
  `docs/SCENARIOS.md` and `docs/RUNBOOK.md` rather than a separate `INCIDENTS.md`, to keep
  one place for each.
- `docs/TECHNICAL.md` §5 and §11 cover the stack and the investigator;
  `docs/ARCHITECTURE.md` already maps telemetry to OTLP.
- CI: `docker compose -f deploy/docker-compose.yml config` added; the new tests run in the
  existing suite without network or Docker services.

## 5. Schedule and commit points

| Step | Package | Time | Suggested commit |
|---|---|---|---|
| 0 | Repository cleanup (done) | — | Initial import |
| 1 | WP1 + WP2 (done) | 2 h 15 | `Add OpenTelemetry traces, metrics and logs` |
| 2 | WP3 + WP4 (done) | 1 h 45 | `Add offline mode, fault injection and incident scenarios` |
| 3 | WP5 (done) | 2 h | `Add Docker Compose Grafana stack with dashboards and alerts` |
| 4 | WP6 (done) | 1 h 30 | `Add automated incident investigator` |
| 5 | WP7 (done) | 45 min | `Document observability, scenarios and investigator` |
| | **Total** | **≈ 8 h** | |

If time runs short, cut in this order: the LLM narrative (WP6 step 4), the Loki/Tempo
evidence (keep PromQL only), the second dashboard.

## 6. Testing

- The existing 360 tests stay green after every step.
- New offline tests: span tree and attributes, privacy of exported data, metric label
  allow-list, offline mode over all golden trios, each scenario's metric signature,
  investigator verdicts from recorded fixtures, report grounding check, dashboard/alert
  contract.
- Manual end-to-end check before the final commit: `make up`, run each scenario, confirm the
  alert fires and the annotation names the right root cause.

## 7. Risks

| Risk | Mitigation |
|---|---|
| OTel context not propagated into LangGraph nodes | Tested first in WP1; explicit parent context as fallback |
| Prometheus OTLP metric names differ from the expected ones | Contract test pins the names; translation strategy set in `prometheus.yml` |
| Alerts flaky in short runs | Thresholds plus volume guards; tests assert metric movement, not alert timing |
| Investigator misreads noisy evidence | Baseline comparison, minimum-volume guards, explicit `unknown`, confidence in the report |

## 8. Later (out of scope)

Agent HTTP API, SLO burn-rate alerts and recording rules, tail sampling, exemplars,
Tempo span metrics and service graph, more scenarios (quota, cost runaway, prompt injection,
faithfulness regression), an LLM tool loop for the investigator, gated remediation,
end-to-end CI with Docker, Kubernetes/Helm.
