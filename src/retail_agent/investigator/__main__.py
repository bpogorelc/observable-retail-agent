"""CLI: serve the Grafana webhook, investigate on demand, or replay a recording."""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

from retail_agent.investigator import core
from retail_agent.investigator.backends import (
    Backends,
    Recorder,
    http_getter,
    load_fixture,
    replay_getter,
    urls_from_env,
)
from retail_agent.investigator.evidence import Window

log = logging.getLogger("retail_agent.investigator")


def _duration(text: str) -> int:
    m = re.fullmatch(r"(\d+)([smh])", text.strip())
    if not m:
        raise argparse.ArgumentTypeError("use e.g. 90s, 15m or 2h")
    seconds = int(m[1]) * {"s": 1, "m": 60, "h": 3600}[m[2]]
    if not 60 <= seconds <= core.MAX_WINDOW_S:
        raise argparse.ArgumentTypeError("between 1m and 6h")
    return seconds


def _timestamp(text: str) -> float:
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise argparse.ArgumentTypeError("use an ISO 8601 time, e.g. 2026-01-01T12:00:00Z") from exc
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()


def _grafana() -> tuple[str | None, str | None, str | None]:
    return os.getenv("GRAFANA_URL"), os.getenv("GRAFANA_USER"), os.getenv("GRAFANA_PASSWORD")


def _run_live(alert: str, labels: dict[str, str], incident: Window, baseline: Window, *, out_dir: Path,
              record_dir: Path | None, annotate: bool) -> core.Investigation:
    recorder = Recorder(http_getter(urls_from_env()))
    inv = core.investigate(Backends(recorder), alert, incident, baseline, labels=labels,
                           generate=core.gemini_generate())
    grafana_url, user, password = _grafana()
    path = core.save(inv, out_dir, os.getenv("GRAFANA_PUBLIC_URL", "http://localhost:3000"))
    posted = annotate and core.annotate(inv, grafana_url, user, password)
    if record_dir:
        record_dir.mkdir(parents=True, exist_ok=True)
        fixture = {"alert": alert, "labels": labels, "incident": [incident.start, incident.end],
                   "baseline": [baseline.start, baseline.end], "responses": recorder.responses}
        (record_dir / f"{inv.id}.json").write_text(json.dumps(fixture, indent=1), encoding="utf-8")
    log.info("investigator.done alert=%s verdict=%s confidence=%.2f report=%s annotated=%s",
             alert, inv.verdict.cause.id, inv.verdict.confidence, path, posted)
    return inv


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    p = argparse.ArgumentParser(prog="python -m retail_agent.investigator", description=__doc__)
    p.add_argument("--out", type=Path, default=Path(os.getenv("INVESTIGATIONS_DIR", "var/investigations")))
    p.add_argument("--record-dir", type=Path, default=os.getenv("INVESTIGATOR_RECORD_DIR") or None,
                   help="also save the raw backend responses as a replayable fixture")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="receive Grafana alert webhooks on POST /alerts")
    s.add_argument("--port", type=int, default=8080)
    r = sub.add_parser("run", help="investigate now, over the last --since")
    r.add_argument("--alert", default="manual")
    r.add_argument("--since", type=_duration, default=15 * 60)
    r.add_argument("--at", type=_timestamp, help="investigate as of this UTC time (ISO 8601), default now")
    r.add_argument("--no-annotate", action="store_true")
    rp = sub.add_parser("replay", help="investigate from a recorded fixture, offline")
    rp.add_argument("fixture", type=Path)
    a = p.parse_args(argv)

    if a.cmd == "serve":
        from retail_agent.investigator.server import make_server

        def handle(alert: str, labels: dict[str, str], fired: float) -> None:
            incident, baseline = core.windows(fired, core.now())
            _run_live(alert, labels, incident, baseline, out_dir=a.out, record_dir=a.record_dir, annotate=True)

        server = make_server(handle, port=a.port)
        log.info("investigator.listening port=%d", a.port)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        return 0

    if a.cmd == "run":
        at = a.at or core.now()
        incident, baseline = core.windows(at, at, lookback_s=a.since)
        inv = _run_live(a.alert, {}, incident, baseline, out_dir=a.out, record_dir=a.record_dir,
                        annotate=not a.no_annotate)
    else:
        fx = load_fixture(a.fixture)
        inv = core.investigate(Backends(replay_getter(fx["responses"])), fx["alert"],
                               Window(*fx["incident"]), Window(*fx["baseline"]), labels=fx.get("labels"))
    sys.stdout.buffer.write(core.render(inv).encode("utf-8"))  # UTF-8 on any console
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
