"""One investigation: windows → evidence → ranked hypotheses → optional
narrative → Markdown report and a Grafana annotation. Read-only: it recommends
next steps and never changes anything."""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from retail_agent.investigator.analysis import Generate, Hypothesis, Narrative, narrate, rank
from retail_agent.investigator.backends import Backends
from retail_agent.investigator.evidence import Evidence, Window, collect, explore_url

log = logging.getLogger(__name__)

LOOKBACK_S = 5 * 60   # incident window starts this long before the alert fired
BASELINE_S = 10 * 60  # baseline window: just before the incident window
MAX_WINDOW_S = 6 * 3600


@dataclass
class Investigation:
    id: str
    alert: str
    labels: dict[str, str]
    incident: Window
    baseline: Window
    evidence: list[Evidence]
    verdict: Hypothesis
    ranked: list[Hypothesis]
    narrative: Narrative | None = None
    notes: list[str] = field(default_factory=list)  # backend errors, rejected narrative


def windows(fired_at: float, now: float, lookback_s: int = LOOKBACK_S) -> tuple[Window, Window]:
    start = max(fired_at - lookback_s, now - MAX_WINDOW_S)
    incident = Window(start, now)
    return incident, Window(start - BASELINE_S, start)


def investigate(backends: Backends, alert: str, incident: Window, baseline: Window, *,
                labels: dict[str, str] | None = None, generate: Generate | None = None) -> Investigation:
    evidence, errors = collect(backends, incident, baseline)
    verdict, ranked = rank(evidence)
    narrative, problems = narrate(generate, alert, verdict, ranked, evidence)
    stamp = datetime.fromtimestamp(incident.end, timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    slug = re.sub(r"[^A-Za-z0-9]+", "-", alert).strip("-").lower() or "manual"
    return Investigation(f"{stamp}-{slug}", alert, labels or {}, incident, baseline, evidence,
                         verdict, ranked, narrative, errors + problems)


# ---------------------------------------------------------------------------
# output
# ---------------------------------------------------------------------------


def _ts(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def render(inv: Investigation, grafana_url: str = "http://localhost:3000") -> str:
    v = inv.verdict
    by_id = {e.id: e for e in inv.evidence}
    out = [f"# Investigation: {inv.alert}", "",
           f"- **Incident window:** {_ts(inv.incident.start)} to {_ts(inv.incident.end)}",
           f"- **Baseline window:** {_ts(inv.baseline.start)} to {_ts(inv.baseline.end)}",
           f"- **Investigation id:** `{inv.id}`"]
    if inv.labels:
        out.append("- **Alert labels:** " + ", ".join(f"`{k}={v}`" for k, v in sorted(inv.labels.items())))
    out += ["", "## Verdict", "",
            f"**{v.cause.title}** (`{v.cause.id}`), confidence {v.confidence:.0%}.", ""]
    for reason, eid in zip(v.reasons, v.evidence + [""] * len(v.reasons)):
        e = by_id.get(eid)
        out.append(f"- {reason[0].upper()}{reason[1:]}" + (f": {e.show(e.value)} [{eid}]" if e else "."))
    if inv.narrative:
        n = inv.narrative
        out += ["", "### Summary", "", n.summary, ""]
        out += [f"- {f.claim} [{', '.join(f.evidence)}]" for f in n.findings]
        out += ["", f"**Next step:** {n.next_step}"]
    out += ["", "## Hypotheses", "", "| Root cause | Confidence | Supporting evidence |", "|---|---|---|"]
    for h in inv.ranked:
        out.append(f"| `{h.cause.id}` | {h.confidence:.0%} | {', '.join(h.evidence) or '—'} |")
    out += ["", "## Evidence", "", "| Id | Signal | Incident | Baseline | Query |", "|---|---|---|---|---|"]
    for e in inv.evidence:
        base = e.show(e.baseline) if e.datasource == "prometheus" else "—"
        link = f"[Explore]({explore_url(grafana_url, e.datasource, e.query, inv.incident)})" if e.query else ""
        out.append(f"| {e.id} | {e.title} | {e.show(e.value)} | {base} | {link} |")
    for e in inv.evidence:
        if e.details:
            out += ["", f"**{e.id} {e.title}**", ""] + [f"- {d}" for d in e.details]
    out += ["", "## Recommended next steps", "",
            "The investigator is read-only: nothing was changed.", ""]
    out += [f"{i}. {s}" for i, s in enumerate(v.cause.next_steps, 1)]
    if inv.notes:
        out += ["", "## Notes", ""] + [f"- {n}" for n in inv.notes]
    return "\n".join(out) + "\n"


def summary(inv: Investigation) -> str:
    """One paragraph for the Grafana annotation."""
    v = inv.verdict
    by_id = {e.id: e for e in inv.evidence}
    top = "; ".join(f"{eid} {by_id[eid].title.lower()} {by_id[eid].show(by_id[eid].value)}"
                    for eid in v.evidence[:3] if eid in by_id)
    return (f"RCA for {inv.alert}: {v.cause.title} ({v.cause.id}), confidence {v.confidence:.0%}."
            + (f" Evidence: {top}." if top else "") + f" Report: var/investigations/{inv.id}.md")


def save(inv: Investigation, out_dir: Path, grafana_url: str = "http://localhost:3000") -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{inv.id}.md"
    path.write_text(render(inv, grafana_url), encoding="utf-8")
    return path


def annotate(inv: Investigation, grafana_url: str | None, user: str | None, password: str | None,
             attempts: int = 3, backoff_s: float = 2.0) -> bool:
    """Post the verdict as a Grafana annotation tagged `rca`. Best effort, a few tries:
    Grafana can be slow to answer while it is evaluating and notifying alerts."""
    if not grafana_url:
        return False
    body = json.dumps({"time": int(inv.incident.end * 1000), "tags": ["rca", inv.alert, inv.verdict.cause.id],
                       "text": summary(inv)}).encode()
    req = urllib.request.Request(f"{grafana_url.rstrip('/')}/api/annotations", data=body, method="POST",
                                 headers={"Content-Type": "application/json"})
    if user:
        req.add_header("Authorization", "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode())
    for attempt in range(1, attempts + 1):
        try:
            urllib.request.urlopen(req, timeout=10).close()  # noqa: S310 - operator-configured URL
            return True
        except urllib.error.HTTPError as exc:  # Grafana answered: retrying will not help
            log.warning("investigator.annotation_failed status=%s", exc.code)
            return False
        except Exception as exc:  # noqa: BLE001
            log.warning("investigator.annotation_failed attempt=%d error=%s", attempt, exc)
            if attempt < attempts:
                time.sleep(backoff_s * attempt)
    return False


def gemini_generate() -> Generate | None:
    """A narrative writer when a Gemini key is configured (and not disabled)."""
    if not os.getenv("GOOGLE_API_KEY") or os.getenv("INVESTIGATOR_NARRATIVE", "on").lower() in {"0", "off", "false"}:
        return None
    from retail_agent.config import get_settings
    from retail_agent.llm import GeminiClient

    client = GeminiClient(get_settings())

    def generate(prompt: str, system: str) -> Narrative | None:
        return client.generate(prompt, system=system, schema=Narrative).parsed
    return generate


def now() -> float:
    return time.time()
