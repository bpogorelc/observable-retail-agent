"""Webhook receiver for Grafana alert notifications.

`POST /alerts` accepts Grafana's webhook payload, answers 202 at once and
investigates each newly firing alert in a background thread (Grafana re-sends
active alerts; each alert start is investigated once). `GET /health` for the
container healthcheck. Standard library only: one endpoint needs no framework.
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

log = logging.getLogger(__name__)

MAX_BODY = 1_000_000


def firing_alerts(payload: dict) -> list[tuple[str, dict[str, str], float]]:
    """(alert name, labels, fired-at unix time) for each firing alert in a
    Grafana (Alertmanager-format) webhook payload."""
    out = []
    for a in payload.get("alerts") or []:
        if a.get("status") != "firing":
            continue
        labels = {str(k): str(v) for k, v in (a.get("labels") or {}).items()}
        name = labels.get("alertname", "unknown")
        try:
            fired = datetime.fromisoformat(str(a.get("startsAt", "")).replace("Z", "+00:00")).timestamp()
        except ValueError:
            continue
        out.append((name, labels, fired))
    return out


class AlertHandler(BaseHTTPRequestHandler):
    handle_alert: Callable[[str, dict[str, str], float], None]
    seen: set[tuple[str, float]]
    lock: threading.Lock

    def log_message(self, fmt: str, *args) -> None:  # route access logs through logging
        log.debug("investigator.http " + fmt, *args)

    def _reply(self, code: int, body: dict) -> None:
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        if self.path == "/health":
            self._reply(200, {"status": "ok"})
        else:
            self._reply(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        if self.path != "/alerts":
            return self._reply(404, {"error": "not found"})
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_BODY:
            return self._reply(413 if length > MAX_BODY else 400, {"error": "bad body size"})
        try:
            payload = json.loads(self.rfile.read(length))
        except ValueError:
            return self._reply(400, {"error": "invalid JSON"})
        started = []
        for name, labels, fired in firing_alerts(payload if isinstance(payload, dict) else {}):
            with self.lock:
                if (name, fired) in self.seen:
                    continue
                self.seen.add((name, fired))
            threading.Thread(target=self._run, args=(name, labels, fired), daemon=True).start()
            started.append(name)
        self._reply(202, {"investigating": started})

    def _run(self, name: str, labels: dict[str, str], fired: float) -> None:
        try:
            self.handle_alert(name, labels, fired)
        except Exception:  # noqa: BLE001 - one bad investigation must not kill the server
            log.exception("investigator.failed alert=%s", name)


def make_server(handle_alert: Callable[[str, dict[str, str], float], None],
                host: str = "0.0.0.0", port: int = 8080) -> ThreadingHTTPServer:  # noqa: S104 - container port
    handler = type("Handler", (AlertHandler,), {
        "handle_alert": staticmethod(handle_alert), "seen": set(), "lock": threading.Lock()})
    return ThreadingHTTPServer((host, port), handler)
