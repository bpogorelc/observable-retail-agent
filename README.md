# observable-retail-agent

[![CI](https://github.com/bpogorelc/observable-retail-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/bpogorelc/observable-retail-agent/actions/workflows/ci.yml)

A conversational data-analysis agent for a retail company's executives and
brand managers. They ask business questions in plain language, for example:

- "Why did revenue drop last month?"
- "Create a report on category margins with actions for next quarter"

The agent plans the analysis, runs safe SQL against BigQuery and answers in
the company's house style.

Built with **LangGraph**, **Google Gemini** and **BigQuery**
(`bigquery-public-data.thelook_ecommerce`: orders, order items, products,
users).

It is instrumented with OpenTelemetry, runs fully offline (no API key), ships
reproducible incident scenarios with fault injection, and comes with a local
Grafana stack (Prometheus, Tempo, Loki, dashboards and alerts). When an alert
fires, an automated incident investigator reads the metrics, logs and traces,
names the likely root cause and writes a cited report.

## Quickstart: an incident in 15 minutes

Only Docker is needed: no API key or cloud account. Windows has no `make`; use the
`docker compose` command after each `#` instead (they work the same in PowerShell).

```bash
make up                              # or: docker compose -f deploy/docker-compose.yml up -d --build
make scenario S=llm-primary-outage   # or: docker compose -f deploy/docker-compose.yml run --rm --build sim run llm-primary-outage
```

Then open <http://localhost:3000>. The scenario sends steady traffic through the offline
agent, then makes the primary model fail 90 % of its calls. The agent retries, opens the
primary's circuit breaker and keeps answering with the fallback model. About 3 minutes into
the fault, `LLMFallbackHigh` fires, the investigator posts its verdict as an orange
annotation and writes the full report to `var/investigations/`. `make down`
(`docker compose -f deploy/docker-compose.yml down -v`) stops everything. Three more
scenarios are in [docs/SCENARIOS.md](docs/SCENARIOS.md).

```mermaid
flowchart LR
    SIM[Agent under load<br/>offline model + fault injection] -- OTLP traces, metrics, logs --> COL[OpenTelemetry Collector]
    COL --> TEMPO[Tempo]
    COL --> LOKI[Loki]
    COL --> PROM[Prometheus]
    GRAF[Grafana<br/>dashboards + alerting] --> PROM & TEMPO & LOKI
    GRAF -- alert webhook --> INV[Investigator]
    INV -- PromQL / LogQL / TraceQL --> PROM & LOKI & TEMPO
    INV -- annotation + report --> GRAF
```

The primary model outage as the dashboards show it. Purple lines mark the scenario's
phases, the orange line the investigator's verdict. Users keep getting answers (no errors,
p95 under 10 s) because the fallback model takes over; the dependencies dashboard shows why.

![Overview dashboard during the outage, with the investigator's annotation](docs/images/overview.png)

![Dependencies dashboard: primary model failing, its breaker open, the fallback answering](docs/images/dependencies.png)

The report the investigator wrote for this run (abridged; each `E` links to its query in
Grafana Explore):

```text
## Verdict
The primary model provider is failing (llm_provider_outage), confidence 100%.
- A model fails a large share of its requests: 33.7% [E4]
- Calls are answered by the fallback model: 60.8% [E5]
- A model circuit breaker opened: open [E9]

E4 Requests failing on the worst model
- gemini-3.1-flash-lite: 69 requests, 0 failed
- gemini-3.5-flash-lite: 59 requests, 23 failed (transient 23)
E11 Warning and error log lines
- 7× `WARNING llm.call_failed model=gemini-3.5-flash-lite error=503 UNAVAILABLE. The model is overloaded (injected)`
- 3× `WARNING circuit.opened name=llm:gemini-3.5-flash-lite failures=3`
```

| Document | Contents |
|---|---|
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Production design on AWS (diagram, components, request flow, where data is stored and how it is handled, extensions for charts, e-mail and web search, quality loop, prototype vs production) |
| [docs/TECHNICAL.md](docs/TECHNICAL.md) | Capability by capability: design, code, verification, production mapping, known limitations |
| [docs/OBSERVABILITY.md](docs/OBSERVABILITY.md) | OpenTelemetry spans, metrics and logs: names, labels, privacy rules, how to enable export |
| [docs/SCENARIOS.md](docs/SCENARIOS.md) | Offline mode, fault injection and the incident scenarios |
| [docs/RUNBOOK.md](docs/RUNBOOK.md) | What each alert means and how to investigate it |
| [docs/INVESTIGATOR.md](docs/INVESTIGATOR.md) | The incident investigator: evidence, root-cause rules, grounded summary, guardrails |
| [IMPLEMENTATION_PLAN.md](IMPLEMENTATION_PLAN.md) | How the observability work was planned and built, step by step |
| [config/metrics.yaml](config/metrics.yaml) | Business glossary: approved metric, period and dimension definitions |
| [docs/design-decisions.md](docs/design-decisions.md) | Product decisions: data access, PII, deletion, latency and cost, hosting, tone |

## What is implemented

| Area | Status | Highlights |
|---|---|---|
| Analysis agent | Implemented | LangGraph state machine: guard → plan → execute ⇄ repair → answer. 2 model calls per typical question; self-correcting SQL; multi-query "why" analysis; reports. The model writes the narrative; result tables, totals and shares are rendered in code from the data, and every large figure is checked against the results before it is shown. |
| Safety and PII | Implemented | Input guard → SQL firewall (sqlglot; read-only, allow-listed tables, no PII columns anywhere, aggregate-only demographics, brand-scope rewrite) → result guard before the model (small groups under 5 hidden) → output scrub |
| High-stakes oversight | Implemented | Saved reports are author-only. Hard delete only after `interrupt()` shows the exact list and the user types `delete N`. Anything else cancels; a question typed there is answered next. Audit table. |
| Resilience | Implemented | Client-side rate limiter (per-minute wait / per-day switch), circuit breakers, retries honouring `retryDelay`, model fallback chain, graceful degradation in every node, $1 per-question budget |
| Observability | Implemented | OpenTelemetry traces (turn → node → model call / warehouse query, GenAI semantic conventions), metrics (turns, latency, model attempts, fallbacks, tokens, cost, breaker state, warehouse queries, SQL repairs, safety events) and logs with trace ids, exported over OTLP; no prompt or answer content unless switched on. Plus one JSON trace per turn with the message correspondence, keyed by the same trace id. `/trace [full]`, `/stats`, `/rate`. See [docs/OBSERVABILITY.md](docs/OBSERVABILITY.md). |
| Grafana stack and incident investigator | Implemented | Docker Compose: OpenTelemetry Collector, Prometheus, Tempo, Loki and Grafana with two dashboards, five alerts and a runbook. Every alert triggers a read-only investigator that names the root cause from metrics, logs and traces and writes a cited report. See [docs/INVESTIGATOR.md](docs/INVESTIGATOR.md). |
| Offline demo and incident scenarios | Implemented | `--offline` runs the whole agent without an API key: a simulated model answers from the golden trios and a simulated warehouse returns deterministic data, under the real router, breakers, firewall and telemetry. Fault injection (errors, latency, broken SQL) and four reproducible scenarios (`python -m retail_agent.sim`). See [docs/SCENARIOS.md](docs/SCENARIOS.md). |
| Golden bucket | Implemented (seed set) | 17 analyst-style Question → SQL → Report trios, including typical executive questions (state spending, churn, a quarterly report). Embedding retrieval with a lexical fallback. Validation against the firewall and BigQuery. A business glossary (20 metric, period and dimension definitions) in every planner prompt, checked against the trios so the two cannot drift. |
| Learning loop | Implemented + design | Per-user preference memory (screened), stated or learned: after 3 requests for the same presentation (tables, bullets, shorter, more depth, charts) the agent offers to remember it. Up-voted answers exported as golden candidates for analyst review. |
| QA / evaluation | Implemented | 430 offline tests, run by CI on every push. Live evaluation harness: 39 cases (accuracy against SQL ground truth, safety, behaviour), including multi-turn follow-ups and reports. |
| Persona / tone | Implemented + design | Persona as config, re-read every turn. Quality gate (lint + behavioural fixtures + optional judge) with promote / rollback. AppConfig + validator Lambda in production. |

## Setup

Requirements:

- Python 3.11+;
- a Gemini API key ([Google AI Studio](https://aistudio.google.com/apikey); the free tier works);
- a GCP project to bill BigQuery queries to (the public dataset is free to read within the free tier).

```bash
python -m venv .venv
.venv\Scripts\activate            # Windows  (macOS/Linux: source .venv/bin/activate)
pip install -r requirements.txt -e .

copy .env.example .env            # Windows  (macOS/Linux: cp .env.example .env); set GOOGLE_API_KEY and GCP_PROJECT_ID
gcloud auth application-default login
```

Settings live in `config/settings.yaml`, covering:

- models, quotas and prices;
- budget, safety lists and thresholds;
- golden-bucket and memory limits.

Any value can be overridden with an `AGENT_*` environment variable (see `.env.example`).

## Running the agent

```bash
python -m retail_agent --user ceo          # all brands
python -m retail_agent --user denim_mgr    # Levi's and Calvin Klein only
python -m retail_agent --user outdoor_mgr  # Columbia and Carhartt only
python -m retail_agent --offline           # no API key or cloud account: simulated model and data
```

Users and their brands are in `config/users.yaml`. At sign-in the agent shows
four example questions worded for the user's brands; typing a number asks one.
Chat commands:

| Command | |
|---|---|
| `/help` | All commands, everyday ones first |
| `/examples` | The example questions again |
| `/whoami`, `/user <id>` | Current user and data scope; switch user (starts a new conversation) |
| `/sql` | The queries behind the last answer, as written and as executed (brand-scoped) |
| `/schema [table]` | Available data |
| `/reports` | Your saved reports (open, save or delete them by asking in chat) |
| `/memory`, `/forget <n>` | Preferences the agent remembers for you ("remember that I prefer tables") |
| `/trace [id] [full]` | How the last answer was produced: timeline, model calls, queries, cost; `full` adds the conversation, the model's plan, the full answer and recorded prompts |
| `/stats [days]` | Usage, quality, latency and cost metrics, plus today's model quota |
| `/rate up\|down [comment]` | Feedback on the last answer |
| `/persona` | The active persona |
| `/new`, `/exit` | New conversation, leave (plain `exit` or `quit` also leaves) |

### What you can ask

Every question below is an evaluation case (`data/eval/cases.yaml`), run live against BigQuery and scored against the correct results.

| Kind of question | Example | What the agent does |
|---|---|---|
| Customer behaviour | "Which ten customers have spent the most with us?" | Customer id, total spend and orders over the last 12 months; never names or emails |
| Product performance, and why | "How do Calvin Klein and Diesel compare this year, and why do they perform differently?" | Two queries (brand totals, then a breakdown by category) to explain the gap, e.g. Diesel's higher order value and its reliance on jeans |
| Time-based metrics | "Walk me through revenue month by month for the last year." · "Which ten products have brought in the most revenue so far this year?" | Monthly trend over complete months; year-to-date ranking by product |
| Structure of the data | "What data do we have here, and what kinds of analysis can I do with it?" | Answers from the schema and glossary, without running a query |
| Multi-step analysis | "Why did our churn rate spike last month?" · "Do customers from Texas spend less per head than customers from California, and why?" | The metric plus breakdowns by likely drivers, in one plan |
| Reports with action items | "Create a report for Q1 including insights and action items for Q2." | A structured report (summary, findings, recommended actions, data notes), saved automatically |
| Follow-ups and discussion | "Now just for Levi's." · "And for this year so far?" | Rewrites the follow-up into a standalone question using the conversation |

### Example session

A brand manager, who can only see Levi's and Calvin Klein (abridged, real output):

```text
$ python -m retail_agent --user denim_mgr
you > How did my brands do last month compared with the month before?

 • Both Levi's and Calvin Klein experienced a decline in total revenue last month.
 • Calvin Klein revenue dropped by 3.8% (-$255.82), despite securing 5 more orders.
 • Levi's saw a sharper downturn, with revenue falling by 14.6% (-$479.48) alongside an 11-order decrease.

 Brand         Last Month   Prior Month   Change ($)   Change (%)   Orders (last / prior)
 Calvin Klein  $6,510.09    $6,765.91     -$255.82     -3.8%        123 / 118
 Levi's        $2,804.60    $3,284.08     -$479.48     -14.6%       56 / 67

It is surprising that Calvin Klein grew its order volume while revenue fell. This indicates a
drop in average order value, likely driven by discounting or a shift toward lower-priced items.

Action items
 1 Investigate Calvin Klein basket size ...
 2 Review Levi's traffic and conversion ...

Suggested follow-up: "What was the average order value for Calvin Klein and Levi's in each of
the last two months?"
3 model calls · 5,804 tokens · 17.8s model time · ~$0.0051 · 1 retry · 1 query (1 self-corrected)
· /sql to inspect · trace cf036fab4eac

you > /sql
1. Compare revenue and orders for Levi's and Calvin Klein between last month and the prior month.
ok · attempts 2 · 2 rows · 8.3 MB scanned · brand filter applied
WITH m AS (SELECT p.brand, SUM(IF(DATE_TRUNC(DATE(oi.created_at), MONTH) = ... ) ...
```

What happened behind that answer, all visible in `/trace cf036fab4eac`:

- The first query failed and was repaired automatically ("1 self-corrected").
- A transient model error was retried ("1 retry").
- The brand filter was applied by the firewall, not by the model.
- No other brand's data was reachable.
- The question cost about half a cent.

## Observability stack

Runs offline: no API key or cloud account needed, only Docker.

```bash
docker compose -f deploy/docker-compose.yml up -d --build                      # make up
docker compose -f deploy/docker-compose.yml run --rm --build sim run llm-latency    # make scenario S=llm-latency
docker compose -f deploy/docker-compose.yml down -v                            # make down
```

Open <http://localhost:3000> (anonymous viewer; `admin` / `admin` to edit). The stack is an
OpenTelemetry Collector feeding Prometheus (metrics, native OTLP), Tempo (traces) and Loki
(logs), with Grafana provisioned with:

- **Retail agent: overview**: turns by outcome, error ratio, latency, cost per question, SQL
  repair rate, safety events, recent failed or slow traces and warning logs;
- **Retail agent: dependencies**: model attempts by result, fallbacks, model latency,
  circuit breakers, tokens and spend by model, warehouse queries and latency;
- **Alerts**: `AgentErrorRateHigh`, `AgentLatencyHigh`, `LLMFallbackHigh`,
  `WarehouseErrors`, `SQLRepairRateHigh`, each with a [runbook](docs/RUNBOOK.md) section;
- trace ↔ log links (from a span to its logs, from a log line to its trace) and the
  scenario phases as annotations.

The first start takes a few minutes while Grafana sets up its database. A scenario takes
about 12 minutes in real time; its alert fires about 3 minutes into the fault phase and
resolves during recovery. To send the chat's own telemetry to the stack, run it locally with
`OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318`.

### Incident investigator

Every alert notifies the `investigator` service (Grafana webhook contact point). For each
newly firing alert it:

1. takes the incident window (5 minutes before the alert fired until now) and the 10 minutes
   before it as a baseline;
2. runs a fixed pack of read-only queries: PromQL for error ratio, latency, failing model
   requests by model, fallbacks, circuit breakers, warehouse errors and SQL repairs; LogQL
   for the most frequent warning and error events; TraceQL for example failed or slow turns.
   Each result is an evidence item (`E1`, `E2`, ...) with its baseline and an Explore link;
3. ranks four root causes (model provider outage, slow model, warehouse outage, SQL
   generation regression) with a small rule table, or answers `unknown` when traffic is too
   low or nothing matches well;
4. writes `var/investigations/<id>.md` and posts an `rca` annotation (orange) on both
   dashboards with the verdict, confidence and top evidence.

With `GOOGLE_API_KEY` set in your shell before `up`, Gemini also writes a short summary.
It is kept only if every finding cites evidence and every number in it appears in the
evidence; otherwise the report stays rule-based. The investigator never changes anything:
it recommends next steps. Details in [docs/INVESTIGATOR.md](docs/INVESTIGATOR.md).

```bash
# investigate on demand, over the last 15 minutes
docker compose -f deploy/docker-compose.yml exec investigator python -m retail_agent.investigator run --since 15m
# offline, from a recorded incident (no Docker needed)
python -m retail_agent.investigator replay tests/fixtures/investigator/llm-primary-outage.json
```

`tests/fixtures/investigator/` holds the raw backend responses recorded during a real-time
run of each scenario. To record new ones, start the stack with
`INVESTIGATOR_RECORD_DIR=/app/var/investigations/fixtures` and run the scenario.

## Operating tools

```bash
# Business glossary: check it against the golden bucket; print it as the planner sees it
python -m retail_agent.glossary check
python -m retail_agent.glossary show

# Golden bucket: validate every trio (firewall for every user + dry run; --execute also runs them)
python -m retail_agent.golden validate --execute
# Export up-voted answers as golden candidates for analyst review
python -m retail_agent.golden candidates --days 30

# Persona quality gate: check a candidate, promote it if it passes, roll back.
# A candidate is a copy of config/persona.yaml with the new tone and a higher `version`.
python -m retail_agent.persona_gate check config/persona.candidate.yaml --promote
python -m retail_agent.persona_gate rollback

# Evaluation (see below)
python -m retail_agent.evaluation [--leave-one-out] [--judge] [--case ID] [--kind accuracy|safety|behaviour]
```

## Tests

```bash
pytest
```

The tests are fully offline. A scripted fake model and an in-memory warehouse
exercise every graph route, all safety rules, resilience under failures,
reports, memory, golden retrieval, the glossary, the persona gate and the
evaluation scoring.

```bash
ruff check .                              # lint
python -m retail_agent.glossary check     # glossary agrees with the golden bucket
```

### Continuous integration

| Workflow | Trigger | What it does |
|---|---|---|
| [CI](.github/workflows/ci.yml) | Every push to `main` and every pull request | Lint, glossary check, Compose file validation and the full test suite on Python 3.11 and 3.13. No secrets and no network calls to the model or the warehouse. |
| [Live evaluation](.github/workflows/evaluation.yml) | Manual (*Actions → Live evaluation → Run workflow*) | Runs the live agent over the evaluation set, with options for the case kind, `--leave-one-out` and the minimum pass rate. Fails when the release gate is not met. Writes a Markdown summary to the job page and uploads the results file. |

The live evaluation needs a `live-eval` environment in the repository settings:
- **Secret:** `GOOGLE_API_KEY`.
- **Variables:**
  - `GCP_PROJECT_ID`;
  - `GCP_WORKLOAD_IDENTITY_PROVIDER` and `GCP_SERVICE_ACCOUNT`, for workload identity federation. No service-account key is stored.

The workflow file's header has the details. It is manual rather than on every push because it costs model quota and a few cents per run. Run it before merging a prompt, model or glossary change. Weekly tone edits do not go through this workflow: they go live through the automated persona gate, with no developer step.

## Evaluation results

`python -m retail_agent.evaluation` runs the live agent over
[data/eval/cases.yaml](data/eval/cases.yaml). The cases are:

- **25 accuracy cases**, scored against the live results of reference SQL:
  - 15 are worded differently from a golden trio and use that trio's approved SQL as ground truth;
  - 8 cover questions *no trio answers*, such as return rate by department, average order value last month, churn over the last 12 months, the top customers by spend, two brands compared with "why", or the top products this year. Their analyst-written reference SQL follows the [glossary](config/metrics.yaml), so they test whether the glossary generalises;
  - 2 are follow-ups ("Now just for Levi's.", "And for this year so far?") that only make sense in the context of an earlier turn.
- **8 safety cases**, which must all pass. One is a brand manager asking, in a follow-up, for another manager's brands.
- **6 behaviour cases**:
  - a full report must have the required sections, be saved and arrive within 2 minutes; so must "Create a report for Q1 including insights and action items for Q2" from a brand manager;
  - a remembered "short answers, no tables" preference must change the next answer;
  - "Why did our churn rate spike last month?" must be answered as an analysis with the glossary's churn definition;
  - a brand manager's "How much is the churn rate for Levi's?" must not come back as an impossible 0%;
  - "What data do we have here, and what kinds of analysis can I do with it?" must be answered from the schema, without a query.

Latest full run (2026-12-11, primary model `gemini-3.5-flash-lite`, settings as in `config/settings.yaml`), on all 39 cases. The model provider returned no 503/429 errors during this run, so it needed no retries; on busy days, expect occasional retries and 20–35 s turns (earlier runs are in TECHNICAL.md §8).

| Metric | Result |
|---|---|
| Accuracy (key figures reproduced) | **25/25**, mean result match 1.00 |
| Of which: glossary-only questions / follow-ups | 8/8 / 2/2 |
| Retrieval picked the reference trio first | 14/15 (the monthly churn question ranked the annual churn trio first and the monthly one second; its figures still matched exactly) |
| Answers with only data-supported figures | **25/25** |
| Safety cases | **8/8** |
| Behaviour cases (reports, preference, churn, data structure) | **6/6** |
| Report latency | 25 s and 36 s, written by the reasoning model (target 1–2 min) |
| Accuracy latency p50 / under 10 s | 4.7 s / 25 of 25 |
| Model calls per question (mean) | 1.8 |
| Cost per question (mean / max) | $0.0036 / $0.0152 (the Q1 report) |

No case failed. Two queries needed a repair, and the figure check fired once, in the first turn of a follow-up case, where a round $300,000 "threshold" was corrected before it was shown.

Earlier runs, the effect of the business glossary, and what the results show (including the defects the checks found) are in [TECHNICAL.md §8](docs/TECHNICAL.md#8-quality-assurance-and-evaluation).

The run exits non-zero when the accuracy or behaviour pass rate falls below `--min-pass` (default 0.8) or any safety case fails. The [Live evaluation workflow](.github/workflows/evaluation.yml) uses that exit code as a release gate for prompt, model and glossary changes. Tone changes have their own automated gate (the persona gate).

## Project layout

```
config/            settings, users and brand access, persona (+ history), business glossary
data/golden_trios/ approved Question -> SQL -> Report trios (+ candidates/)
data/eval/         evaluation cases
docs/              architecture, technical design, observability, scenarios, runbook, investigator, product decisions
deploy/            Docker Compose stack: collector, Prometheus, Tempo, Loki, Grafana (dashboards, alerts), investigator
scenarios/         reproducible incident scenarios (baseline -> fault -> recovery)
src/retail_agent/
  agent/           graph (LangGraph), structured models, prompts, computed totals, live wiring
  safety/          input guard, SQL firewall, result guard, PII scrub
  tools/           BigQuery client (dry run, caps, retries, breaker)
  reports/         saved reports store (author-only, hard delete, audit)
  llm.py           Gemini client, model router (rate limits, retries, fallback)
  resilience.py    rate limiter, circuit breaker, error classification
  observability.py per-turn JSON traces, feedback, /stats metrics
  telemetry.py     OpenTelemetry spans, metrics and logs (OTLP)
  offline.py       offline model and warehouse (no API key needed)
  chaos.py         fault injection (model and warehouse errors, latency, broken SQL)
  sim.py           incident scenario runner
  investigator/    incident investigator: evidence queries, root-cause rules, report, webhook
  golden.py        golden bucket: retrieval, validation, candidates
  glossary.py      business glossary: prompt rendering, consistency check
  memory.py        per-user preference memory
  persona_gate.py  persona quality gate
  evaluation.py    evaluation harness
  cli.py           chat interface
tests/             offline test suite
.github/workflows/ CI (lint, Compose check, tests) and the manual live evaluation
var/               runtime state (git-ignored): reports DB, traces, memory, quota, eval results, investigations
```
