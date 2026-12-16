"""Reproducible incident scenarios against the offline agent.

    python -m retail_agent.sim list
    python -m retail_agent.sim run llm-primary-outage [--fast] [--seed N]

A scenario (`scenarios/<name>.yaml`) is traffic plus phases: usually
`baseline` -> `fault` -> `recovery`, each with a duration and the faults active
during it (see `chaos.py`). The runner sends seeded questions from the golden
set as the configured users, records every turn exactly like the chat does
(OpenTelemetry spans, metrics and logs, plus the JSONL turn trace), marks
phase boundaries as Grafana annotations when GRAFANA_URL is set, and prints
what each phase did.

Time runs on a `SimClock`: in real time by default, so dashboards and alerts
see a live incident; with `--fast` sleeps are skipped while the clock still
advances, so a ten-minute scenario runs in seconds with the same retries,
backoff and circuit-breaker cooldowns.
"""

from __future__ import annotations

import argparse
import base64
import json
import logging
import os
import random
import sys
import time
import urllib.request
import uuid
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from retail_agent import telemetry
from retail_agent.chaos import Fault, FaultSet
from retail_agent.config import PROJECT_ROOT, Settings, get_settings, load_users
from retail_agent.golden import load_trios

log = logging.getLogger(__name__)

SCENARIO_DIR = PROJECT_ROOT / "scenarios"
SMALLTALK = ["Hello!", "What can you do?", "Thanks, that helps."]
MODEL_ROLES = ("primary", "fallback", "reasoning")


# ---------------------------------------------------------------------------
# scenario files
# ---------------------------------------------------------------------------


@dataclass
class Phase:
    name: str
    duration_s: float
    faults: list[Fault] = field(default_factory=list)


@dataclass
class Scenario:
    name: str
    description: str
    phases: list[Phase]
    seed: int = 42
    rate_per_min: float = 6.0
    users: list[str] = field(default_factory=list)  # empty: all users
    expect: dict = field(default_factory=dict)      # {alert, root_cause}


def _fault(raw: dict, settings: Settings) -> Fault:
    raw = dict(raw)
    if raw.get("model") in MODEL_ROLES:  # "primary" -> the configured model name
        raw["model"] = getattr(settings.llm, f"{raw['model']}_model")
    return Fault(**raw)


def load_scenario(name_or_path: str | Path, settings: Settings | None = None) -> Scenario:
    settings = settings or get_settings()
    path = Path(name_or_path)
    if not path.suffix:
        path = SCENARIO_DIR / f"{name_or_path}.yaml"
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    phases = [Phase(p["name"], float(p["duration_s"]), [_fault(f, settings) for f in p.get("faults") or []])
              for p in raw["phases"]]
    if not phases:
        raise ValueError(f"{path}: a scenario needs at least one phase")
    return Scenario(name=raw["name"], description=raw.get("description", "").strip(), phases=phases,
                    seed=int(raw.get("seed", 42)), rate_per_min=float(raw.get("rate_per_min", 6)),
                    users=list(raw.get("users") or []), expect=dict(raw.get("expect") or {}))


def list_scenarios() -> list[str]:
    return sorted(p.stem for p in SCENARIO_DIR.glob("*.yaml"))


# ---------------------------------------------------------------------------
# time and annotations
# ---------------------------------------------------------------------------


class SimClock:
    """Monotonic clock whose `sleep` can be skipped (`scale=0`) while time
    still moves on, so breakers and backoff behave as in real time."""

    def __init__(self, scale: float = 1.0) -> None:
        self.scale = scale
        self._offset = 0.0

    def __call__(self) -> float:
        return time.monotonic() + self._offset

    def sleep(self, seconds: float) -> None:
        if seconds <= 0:
            return
        if self.scale >= 1:
            time.sleep(seconds)
            return
        time.sleep(seconds * self.scale)
        self._offset += seconds * (1 - self.scale)


class Annotator:
    """Grafana annotations for scenario phases. Best effort: never fails a run."""

    def __init__(self, url: str | None, user: str | None = None, password: str | None = None) -> None:
        self.url = url.rstrip("/") if url else None
        self.auth = base64.b64encode(f"{user}:{password}".encode()).decode() if user else None
        self._warned = False

    @classmethod
    def from_env(cls) -> Annotator:
        return cls(os.getenv("GRAFANA_URL"), os.getenv("GRAFANA_USER"), os.getenv("GRAFANA_PASSWORD"))

    def __call__(self, text: str, tags: list[str]) -> None:
        if not self.url:
            return
        body = json.dumps({"time": int(time.time() * 1000), "tags": tags, "text": text}).encode()
        req = urllib.request.Request(f"{self.url}/api/annotations", data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
        if self.auth:
            req.add_header("Authorization", f"Basic {self.auth}")
        try:
            urllib.request.urlopen(req, timeout=3).close()  # noqa: S310 - operator-configured URL
        except Exception as exc:  # noqa: BLE001
            if not self._warned:
                log.warning("sim.annotation_failed url=%s error=%s", self.url, exc)
                self._warned = True


# ---------------------------------------------------------------------------
# running
# ---------------------------------------------------------------------------


@dataclass
class PhaseStats:
    """What one phase did, from the turn trace records."""

    name: str
    faults: list[Fault]
    turns: int = 0
    outcomes: Counter = field(default_factory=Counter)
    model_calls: int = 0
    failed_model_calls: int = 0
    fallbacks: int = 0
    queries: int = 0
    query_errors: int = 0
    repaired_queries: int = 0
    model_seconds: float = 0.0  # simulated model latency, summed

    def add(self, record: dict) -> None:
        self.turns += 1
        self.outcomes[record["outcome"]] += 1
        calls = record.get("llm_calls", [])
        self.model_calls += len(calls)
        self.failed_model_calls += sum(1 for c in calls if c.get("error"))
        self.fallbacks += sum(c.get("fallbacks", 0) for c in calls)
        self.model_seconds += sum(c.get("latency_s", 0.0) for c in calls)
        queries = record.get("queries", [])
        self.queries += len(queries)
        self.query_errors += sum(1 for q in queries if q.get("status") == "error")
        self.repaired_queries += sum(1 for q in queries if q.get("attempts", 1) > 1)

    @property
    def mean_model_latency_s(self) -> float:
        ok = self.model_calls - self.failed_model_calls
        return self.model_seconds / ok if ok else 0.0


class Simulator:
    def __init__(self, scenario: Scenario, settings: Settings | None = None, *, fast: bool = False,
                 seed: int | None = None, annotate: Callable[[str, list[str]], None] | None = None) -> None:
        from retail_agent.observability import TraceStore
        from retail_agent.offline import build_offline_graph, offline_settings, offline_warehouse

        self.scenario = scenario
        self.settings = offline_settings(settings or get_settings())
        self.seed = scenario.seed if seed is None else seed
        self.clock = SimClock(scale=0.0 if fast else 1.0)
        self.faults = FaultSet(seed=self.seed)
        self.annotate = annotate or (lambda text, tags: None)
        self.rng = random.Random(self.seed)
        self.traces = TraceStore(self.settings.state_dir / "traces")
        bq = offline_warehouse(self.settings, seed=self.seed, faults=self.faults,
                               sleep=self.clock.sleep, clock=self.clock)
        self.graph, _ = build_offline_graph(self.settings, bq, seed=self.seed, faults=self.faults,
                                            sleep=self.clock.sleep, clock=self.clock)
        users = load_users(self.settings)
        self.roles = {uid: u.role for uid, u in users.items()}
        self.users = [u for u in (scenario.users or list(users)) if u in users]
        if not self.users:
            raise ValueError(f"scenario {scenario.name}: none of its users exist")
        trios = load_trios(self.settings.golden_trios_dir)
        self.questions = [q for t in trios for q in (t.question, *t.paraphrases)]

    def _question(self) -> str:
        return self.rng.choice(SMALLTALK) if self.rng.random() < 0.1 else self.rng.choice(self.questions)

    def turn(self, user_id: str, question: str) -> dict:
        """One turn, recorded like the chat records it."""
        from retail_agent.agent.graph import new_turn_input
        from retail_agent.observability import build_trace, current_trace_id, new_trace_id

        thread = f"sim-{user_id}-{uuid.uuid4().hex[:8]}"
        with telemetry.turn_span(self.roles[user_id]) as span:
            trace_id = new_trace_id()
            token = current_trace_id.set(trace_id)
            t0, result, error = time.perf_counter(), {}, None
            try:
                result = self.graph.invoke(new_turn_input(user_id, question),
                                           {"configurable": {"thread_id": thread}})
            except Exception as exc:  # noqa: BLE001 - a crashed turn is data, not the end of the run
                error = f"{type(exc).__name__}: {exc}"[:300]
                log.exception("sim.turn_crashed")
            finally:
                record = build_trace(result, trace_id=trace_id, user_id=user_id, thread_id=thread,
                                     question=question, latency_s=time.perf_counter() - t0, error=error)
                self.traces.write(record)
                telemetry.record_turn(record, span)
                current_trace_id.reset(token)
        return record

    def run_phase(self, phase: Phase) -> PhaseStats:
        self.faults.set(phase.faults)
        stats = PhaseStats(phase.name, phase.faults)
        interval = 60.0 / self.scenario.rate_per_min
        start = self.clock()
        while self.clock() - start < phase.duration_s:
            t0 = self.clock()
            stats.add(self.turn(self.rng.choice(self.users), self._question()))
            self.clock.sleep(interval - (self.clock() - t0))
        self.faults.clear()
        return stats

    def run(self, on_phase: Callable[[PhaseStats], None] | None = None) -> list[PhaseStats]:
        sc, tags = self.scenario, ["scenario", self.scenario.name]
        self.annotate(f"Scenario {sc.name} started", tags)
        results = []
        for phase in sc.phases:
            faults = ", ".join(_describe(f) for f in phase.faults) or "no faults"
            self.annotate(f"{sc.name}: phase {phase.name} ({faults})", [*tags, phase.name])
            log.info("sim.phase scenario=%s phase=%s faults=%s", sc.name, phase.name, faults,
                     extra={"event": "sim.phase", "scenario": sc.name, "phase": phase.name})
            stats = self.run_phase(phase)
            results.append(stats)
            if on_phase:
                on_phase(stats)
        self.annotate(f"Scenario {sc.name} finished", tags)
        return results


def _describe(f: Fault) -> str:
    what = {"error": f"error {f.code} at {f.rate:.0%}", "latency": f"+{f.seconds:g}s latency",
            "bad_sql": f"broken SQL at {f.rate:.0%}"}[f.type]
    return f"{f.target}{f'[{f.model}]' if f.model else ''} {what}"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _print_phase(s: PhaseStats) -> None:
    outcomes = ", ".join(f"{k} {v}" for k, v in sorted(s.outcomes.items()))
    print(f"  {s.name:<10} {s.turns:>4} turns ({outcomes}); model calls {s.model_calls} "
          f"(failed {s.failed_model_calls}, fallbacks {s.fallbacks}, mean {s.mean_model_latency_s:.2f}s); "
          f"queries {s.queries} (errors {s.query_errors}, repaired {s.repaired_queries})", flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m retail_agent.sim", description="Incident scenarios")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="list scenarios")
    run = sub.add_parser("run", help="run a scenario")
    run.add_argument("scenario", help="scenario name (scenarios/<name>.yaml) or path")
    run.add_argument("--fast", action="store_true", help="skip waiting: run the whole scenario in seconds")
    run.add_argument("--seed", type=int, help="override the scenario's seed")
    args = parser.parse_args(argv)

    if args.cmd == "list":
        for name in list_scenarios():
            sc = load_scenario(name)
            print(f"{name:<22} {sc.description.splitlines()[0] if sc.description else ''}")
        return 0

    from retail_agent.cli import _setup_logging
    from retail_agent.offline import offline_settings

    settings = get_settings()
    _setup_logging(offline_settings(settings))
    exporting = telemetry.setup_telemetry("retail-agent", mode="offline")
    scenario = load_scenario(args.scenario, settings)
    total = sum(p.duration_s for p in scenario.phases)
    print(f"Scenario {scenario.name}: {len(scenario.phases)} phases, {total / 60:.0f} min simulated"
          f"{' (fast)' if args.fast else ''}; telemetry export {'on' if exporting else 'off'}", flush=True)
    sim = Simulator(scenario, settings, fast=args.fast, seed=args.seed, annotate=Annotator.from_env())
    sim.run(on_phase=_print_phase)
    if scenario.expect:
        print(f"Expected alert: {scenario.expect.get('alert')}; "
              f"expected root cause: {scenario.expect.get('root_cause')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
