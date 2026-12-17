# Observability

The agent produces two complementary records of every turn:

| Record | What it holds | Where | For |
|---|---|---|---|
| **OpenTelemetry** (`src/retail_agent/telemetry.py`) | Spans, metrics and logs: structure, timings, models, tokens, cost, statuses, error types. **No content** by default. | OTLP → any compatible backend | Dashboards, alerting, incident investigation |
| **JSON turn trace** (`src/retail_agent/observability.py`) | The content: conversation, the model's plan, SQL, the answer (all PII-scrubbed) | `var/traces/*.jsonl`, `/trace`, `/stats` | Deep dives on one answer, evaluation, the learning loop |

When tracing is on, both use the same id: the JSON trace id is the OpenTelemetry trace
id, and `/trace <first 12 characters>` finds the turn.

## Enabling export

Telemetry is off unless an OTLP endpoint is configured, so tests and the plain CLI behave
exactly as without it. Standard OpenTelemetry environment variables apply:

```bash
export OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318   # OTLP/HTTP (collector or backend)
export OTEL_SERVICE_NAME=retail-agent                       # optional, this is the default
export AGENT_ENVIRONMENT=local                              # deployment.environment.name
export OTEL_METRIC_EXPORT_INTERVAL=10000                    # ms, default here 10 s
python -m retail_agent --user ceo
```

For a ready-made backend, `docker compose -f deploy/docker-compose.yml up -d` starts a
collector on `localhost:4318` with Prometheus, Tempo, Loki and Grafana behind it (see the
README and [RUNBOOK.md](RUNBOOK.md)).

`OTEL_SDK_DISABLED=true` switches it off again; `OTEL_EXPORTER_OTLP_HEADERS` carries
credentials for a hosted backend.

## Traces

One trace per user turn:

```
agent.turn                         user.role, agent.intent, agent.outcome, agent.tokens, agent.cost_usd,
│                                  agent.model_calls, agent.queries, agent.repair_rounds, agent.degraded
├─ agent.node guard
├─ agent.node plan
│  └─ chat <model>                 gen_ai.operation.name, gen_ai.provider.name, gen_ai.request.model,
│                                  gen_ai.response.model, gen_ai.usage.input_tokens / output_tokens,
│                                  agent.llm.retries, agent.llm.fallbacks, agent.llm.rate_wait_s, agent.llm.cost_usd
│                                  events: llm.attempt_failed, llm.model_skipped, rate_limit.wait, circuit.opened
├─ agent.node execute              (once per SQL repair round)
│  └─ warehouse.query              db.system.name, agent.query.index, agent.query.attempt, agent.query.status,
│                                  agent.query.scoped, db.response.returned_rows, agent.query.bytes_processed
│                                  events: warehouse.retry
├─ agent.node repair
│  └─ chat <model>
├─ agent.node answer
│  └─ chat <model>
└─ agent.node finalize
```

- A `chat` span covers one *logical* model call: every attempt, backoff wait and fallback.
  Each failed attempt is an event with its `error.type` (`transient`, `timeout`,
  `daily_quota`, `model_error`), so an outage on the primary model is visible inside the
  span even when the fallback model answers.
- Status `ERROR` with `error.type` marks real failures: a model call no model could serve, a
  failed query attempt, a turn that crashed. A gracefully degraded answer stays `OK` with
  `agent.degraded=true`.
- Model spans follow the OpenTelemetry GenAI semantic conventions. The attribute names
  are kept in one place (`telemetry.py`), because those conventions are still evolving.

## Metrics

Names as they appear in Prometheus:

| Metric | Type | Labels |
|---|---|---|
| `agent_turns_total` | counter | `intent`, `outcome` |
| `agent_turn_duration_seconds` | histogram | `intent`, `outcome` |
| `agent_node_duration_seconds` | histogram | `node` |
| `gen_ai_client_operation_duration_seconds` | histogram | `gen_ai_operation_name`, `gen_ai_request_model`, `gen_ai_response_model`, `error_type` |
| `gen_ai_client_token_usage` | histogram | `gen_ai_operation_name`, `gen_ai_request_model`, `gen_ai_response_model`, `gen_ai_token_type` |
| `agent_llm_attempts_total` | counter | `model`, `result` (`ok`, `transient`, `timeout`, `daily_quota`, `model_error`) |
| `agent_llm_fallbacks_total` | counter | `model` (the model that answered) |
| `agent_llm_cost_usd_total` | counter | `model` |
| `agent_circuit_breaker_state` | gauge | `dependency` (`llm:<model>`, `bigquery`): 0 closed, 1 half-open, 2 open |
| `agent_warehouse_queries_total` | counter | `status`, `error_kind` |
| `agent_warehouse_duration_seconds` | histogram | `operation` (`dry_run`, `execute`) |
| `agent_sql_repair_rounds` | histogram | (none) |
| `agent_safety_events_total` | counter | `type` (`input_blocked`, `sql_blocked`, `result_guard`, `output_scrubbed`, ...) |

Turn-level metrics are computed from the same record as the JSON trace, so `/stats` and
the metrics share one definition of outcome, latency and cost. Turn latency excludes the
time a user spends at the delete confirmation.

**Cardinality rule.** Labels come from a fixed allow-list (`telemetry.METRIC_LABELS`,
enforced by a test). User, conversation and trace ids, SQL and brands never become labels;
they belong in traces and logs.

## Logs

Every Python log record is also emitted as an OpenTelemetry log record, in the context of
the active span, so it carries `trace_id` and `span_id`. Key events have structured fields
(`event`, `model`, `error_type`, `dependency`, `error_kind`, `attempt`, ...):
`llm.retry`, `llm.skip`, `llm.call_failed`, `rate_limiter.wait`,
`rate_limiter.daily_quota_exhausted`, `circuit.opened`, `circuit.closed`, `bq.retry`,
`query.failed`, `security.input_blocked`, `security.sql_blocked`,
`security.output_scrubbed`, `budget.repair_skipped`, `budget.exceeded`,
`answer.unsupported_figures`.

The local file log (`var/logs/agent.log`, with the trace id on every line) is unchanged.

## Privacy

- Spans, metrics and logs carry no prompts, model output, result rows or answers by default.
- `observability.capture_content: true` (or `AGENT_CAPTURE_CONTENT=1`) adds the system
  instructions, prompt and model output to each `chat` span as events, PII-scrubbed and
  truncated to 8,000 characters. Prompts only ever contain query results that passed the
  result guard.
- Report text is never exported, as in the JSON traces.
- Telemetry backends are usually readable by more people than the application, so keep
  content capture off outside development.

## Sending telemetry elsewhere

The agent only speaks OTLP, so any backend that accepts OTLP works without code changes:

- **Directly**: point `OTEL_EXPORTER_OTLP_ENDPOINT` at the backend's OTLP/HTTP endpoint and
  put its credentials in `OTEL_EXPORTER_OTLP_HEADERS` (for example
  `Authorization=Basic <base64 of instance:token>` for a hosted Grafana Cloud stack).
- **Through a collector** (recommended): keep the agent pointed at a local collector and
  change only its exporters. `deploy/otel-collector/config.yaml` is the starting point; batching,
  retries, sampling and credentials then live in one place outside the application.

## Design decisions

| Decision | Why |
|---|---|
| OpenTelemetry SDK, OTLP only, no vendor SDK | One instrumentation, any backend; the local stack and a hosted one differ only in the collector's exporters |
| Telemetry off unless an endpoint is set | Tests and the plain CLI need no collector and behave as before; no silent export |
| One `chat` span per logical model call, failed attempts as events | Retries and fallbacks stay inside one span, so the trace tree shows the turn's structure, not provider noise; the events and `agent_llm_attempts_total` keep every attempt |
| GenAI semantic conventions for model spans and metrics, names kept in `telemetry.py` | Dashboards built for those conventions work as they are; the conventions are still moving, so renames touch one file |
| Turn metrics computed from the JSON turn record | `/stats`, the metrics and the dashboards share one definition of outcome, latency and cost |
| Label allow-list enforced by a test | Ids, SQL and brands in labels would explode Prometheus series; they belong in traces and logs, which are indexed differently |
| Metadata only by default, content capture opt-in and scrubbed | Telemetry backends are read by more people than the application; prompts and answers can hold business data |
| Prometheus native OTLP ingestion, no exporter sidecar | Fewer moving parts; metric names follow the standard OTLP translation (`.` → `_`, unit and `_total` suffixes) |
| Logs through the OTel log bridge, not a log shipper | Every record carries the active trace and span id, which is what makes trace ↔ log links work |
| Alerts on ratios over 2 minutes with a 2-minute `for` | Robust to traffic level; one bad turn does not page, a sustained fault does within about 4 minutes |
