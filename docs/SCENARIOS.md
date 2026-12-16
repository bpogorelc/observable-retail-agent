# Offline mode and incident scenarios

## Offline mode

```bash
python -m retail_agent --offline --user denim_mgr     # or AGENT_MODE=offline
```

The full agent runs without an API key or a cloud account. Only the two outermost calls
are replaced (`src/retail_agent/offline.py`):

| Replaced | By | What it does |
|---|---|---|
| One raw Gemini request | `OfflineModel.call` | Plan: picks the closest golden trio (lexical retrieval) and returns its approved SQL. Repair: returns the approved SQL again. Answer: a lead sentence plus table markers, so every figure comes from the data. Latency (median ~0.55 s) and tokens are simulated from a seeded RNG. |
| `google.cloud.bigquery.Client` | `OfflineBigQuery` | Parses the SQL with sqlglot, rejects unknown columns as BigQuery does (`Unrecognized name`), estimates bytes scanned from the tables, and returns a deterministic DataFrame shaped by the output columns (months, brands, categories... and plausible measures). Brand-scoped queries only return the user's brands. |

Everything between them runs unchanged: model router (retries, circuit breakers, fallback),
SQL firewall and brand scoping, result guard, repair loop, reports, memory and telemetry.
Model names and prices are the configured ones, so cost metrics look like production.
Offline state (traces, reports, logs) lives in `var/offline/`, apart from the live agent's.

Off-topic messages get a fixed reply listing example questions; report actions and
preferences are not simulated.

## Fault injection

`src/retail_agent/chaos.py` wraps the same two calls, below the router and below
`BigQueryClient`, so the production resilience code reacts to faults as it would for real.

| Fault | Target | Effect |
|---|---|---|
| `error` (`code`, `rate`) | `llm` (optionally one `model`) or `warehouse` | Provider error with the given HTTP code (503 by default) with probability `rate` |
| `latency` (`seconds`) | `llm` or `warehouse` | Added to every call |
| `bad_sql` (`rate`) | `llm` | A generated plan's SQL references a column that does not exist |

## Scenarios

```bash
python -m retail_agent.sim list
python -m retail_agent.sim run llm-primary-outage          # real time, about 12 minutes
python -m retail_agent.sim run llm-primary-outage --fast   # seconds, same behaviour
```

Each file in `scenarios/` defines a seed, a traffic rate, the users (default: all) and three
phases, `baseline` → `fault` → `recovery`, with the faults active in each. The runner asks
seeded questions from the golden set (plus some small talk), records every turn exactly like
the chat (spans, metrics, logs and the JSON turn trace), and prints what each phase did.
With `GRAFANA_URL` set (and `GRAFANA_USER` / `GRAFANA_PASSWORD` if needed), phase
boundaries are posted as Grafana annotations.

| Scenario | Fault | What happens | Expected alert | Root cause |
|---|---|---|---|---|
| `llm-primary-outage` | primary model 503 at 90 % | Retries fail, the primary's breaker opens, the fallback answers everything | `LLMFallbackHigh` | `llm_provider_outage` |
| `llm-latency` | primary model +20 s per call | No errors; model latency rises from ~0.5 s to ~20.5 s per call, turns take over 40 s | `AgentLatencyHigh` | `llm_latency_degradation` |
| `warehouse-outage` | warehouse 503 | Transport retries fail, the warehouse breaker opens, analysis turns end with no data | `WarehouseErrors` | `warehouse_outage` |
| `sql-regression` | 50 % of plans with broken SQL | The repair loop fixes the queries: answers still arrive, with more model calls | `SQLRepairRateHigh` | `sql_generation_regression` |

Example (`--fast`):

```
Scenario llm-primary-outage: 3 phases, 12 min simulated (fast); telemetry export off
  baseline     36 turns (answered 36); model calls 61 (failed 0, fallbacks 0, mean 0.55s); queries 25 (errors 0, repaired 0)
  fault        71 turns (answered 71); model calls 139 (failed 0, fallbacks 135, mean 0.61s); queries 68 (errors 0, repaired 0)
  recovery     36 turns (answered 36); model calls 66 (failed 0, fallbacks 20, mean 0.59s); queries 30 (errors 0, repaired 0)
Expected alert: LLMFallbackHigh; expected root cause: llm_provider_outage
```

Fallbacks continue briefly into recovery: the open breaker refuses the primary until its
cooldown ends, as in production.

### Time

The runner uses a `SimClock`. In real time it sleeps; with `--fast` it skips the sleeps but
still moves the clock on, so backoff and circuit-breaker cooldowns behave identically and
the same seed gives the same run. Reported model latency is the simulated one in both modes.
Run in real time against the Grafana stack to see alerts fire (their `for` windows are
minutes).

### Investigation

When the expected alert fires, the incident investigator (README, *Incident investigator*)
names the root cause in the last column. In the recorded real-time runs it did so for all
four scenarios with confidence 100 %, citing:

| Scenario | Evidence it cites (incident vs baseline) |
|---|---|
| `llm-primary-outage` | 33.5 % of the primary's requests failing (0 %), 57.9 % of calls answered by the fallback (0 %), primary breaker open |
| `llm-latency` | model call p95 28.0 s (1.0 s) with no failed requests, turn p95 42.0 s |
| `warehouse-outage` | 62.9 % of warehouse queries failing (0 %), warehouse breaker open |
| `sql-regression` | 38.0 % of analysis turns needing SQL repair (0 %), models and warehouse healthy |

## Tests

- `tests/test_offline.py`: every golden question is answered offline for every user with
  correct brand scoping; deterministic synthetic results; unknown columns fail as on
  BigQuery; the chat session runs offline.
- `tests/test_sim.py`: fault validation and rates, injected errors classified like provider
  errors, every scenario file valid, and each scenario (shortened, `--fast`) moving its
  signal: fallbacks and attempt metrics for the outage, latency, warehouse errors and
  recovery, repairs; runs are reproducible.
- `tests/test_investigator.py`: the investigator, replaying the backend responses recorded
  in those runs, names each scenario's root cause; rules, the narrative grounding check,
  the report and the webhook are tested with fakes.
