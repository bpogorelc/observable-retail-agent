# Runbook

One section per alert in `deploy/grafana/provisioning/alerting/rules.yaml`. Every alert
links here and to its dashboard. The rules are evaluated every 30 s over 2-minute rates and
fire after 2 minutes above threshold. Each section names the scenario in
[SCENARIOS.md](SCENARIOS.md) that reproduces the alert.

Every alert also triggers the incident investigator: its verdict appears as an orange
`rca` annotation on the dashboards, and the full report, with each piece of evidence and
an Explore link for it, is in `var/investigations/`. Read it first, then confirm.

General approach: start on the dashboard the alert links to, find when the signal moved,
then open a failed or slow turn from *Recent failed or slow turns* (Tempo). From the trace,
*Logs for this span* shows the turn's log lines (Loki).

## AgentErrorRateHigh

**Condition.** More than 5 % of turns end in an error. Errors are turns where the agent had
no usable answer at all, for example when the plan step could not reach any model.

**Check.**
1. *Overview → Turns by outcome*: which outcome grew, and since when?
2. *Dependencies*: is a model or the warehouse failing at the same time? If so, follow
   that alert's section.
3. *Warnings and errors* logs: look for `plan.failed` and `unhandled error in turn`.

**Mitigate.** If every model is failing, users get a "temporarily unavailable" reply;
check provider status and quotas (`/stats` shows today's quota). For crashes, the trace's
error span holds the exception type.

## AgentLatencyHigh

**Condition.** p95 turn latency above 30 s.
**Reproduce.** `llm-latency`.

**Check.**
1. *Dependencies → Model call latency p95*: one model slower than usual points at the
   provider. *Warehouse latency p95* covers the data side.
2. *Model attempts by result*: rising `timeout` or `transient` counts mean retries are
   adding the time; no errors and a slow model means the provider itself is slow.
3. Open a slow turn's trace: the widest `chat` or `warehouse.query` span is the cause;
   `rate_limit.wait` events mean the agent is waiting for its own quota.

**Mitigate.** Make the faster fallback model primary (`AGENT_PRIMARY_MODEL`), lower
`llm.request_timeout_s` so slow calls fail over sooner, or reduce report traffic, which
uses the slower reasoning model.

## LLMFallbackHigh

**Condition.** More than 20 % of model calls are answered by a model other than the one
requested.
**Reproduce.** `llm-primary-outage`.

**Check.**
1. *Dependencies → Circuit breakers*: an open `llm:<model>` breaker shows which model is
   being skipped.
2. *Model attempts by result* for that model: `transient` (5xx, per-minute 429),
   `daily_quota` or `model_error` (bad requests, invalid structured output) say why.
3. Logs: `llm.call_failed` and `circuit.opened` with the model and error type.

**Mitigate.** Users still get answers, but from one model with one quota. For a provider
outage, wait or switch the primary model. For `daily_quota`, the quota resets at midnight
UTC. A `model_error` spike after a prompt or model change means a regression: roll back.

## WarehouseErrors

**Condition.** More than half of warehouse queries fail with an infrastructure error
(`transient`, `auth` or `unknown`). SQL errors (`syntax`, `policy`, `too_expensive`) are
excluded: they are the model's, and drive `SQLRepairRateHigh` instead.
**Reproduce.** `warehouse-outage`.

**Check.**
1. *Dependencies → Warehouse queries* by `error_kind`: `transient` is the warehouse
   or network; `auth` is credentials or permissions.
2. *Circuit breakers*: `bigquery` open means the agent is failing fast on purpose.
3. Logs: `bq.retry`, `query.failed`, `circuit.opened name=bigquery`.

**Mitigate.** For `auth`, check the service account and its roles. For `transient`, check
the provider's status page; the breaker retries every 30 s and closes on the first success.
Users get "no data" answers meanwhile.

## SQLRepairRateHigh

**Condition.** More than 30 % of analysis turns need at least one SQL repair round.
**Reproduce.** `sql-regression`.

**Check.**
1. *Overview → Analysis turns needing SQL repair* and *Model calls per turn*: repairs cost
   an extra model call each.
2. *Dependencies → Warehouse queries*: the `error_kind` (`syntax`, `policy`,
   `too_expensive`) says what the model gets wrong.
3. Open a repaired turn's trace: two `agent.node execute` spans, the first with a failed
   `warehouse.query`. With `observability.capture_content` on in a test environment, the
   `chat` span holds the SQL the model wrote.

**Mitigate.** Usually a prompt, model or schema change: compare with the last deploy and
roll back. If one question family fails, add an approved golden trio for it
(`python -m retail_agent.golden`).
