"""Automated incident investigator: when an alert fires, read the metrics, logs
and traces, rank root-cause hypotheses and write a cited report.

    python -m retail_agent.investigator serve                  # Grafana webhook receiver
    python -m retail_agent.investigator run --alert NAME [--since 15m]
    python -m retail_agent.investigator replay FIXTURE.json    # offline, from recorded responses
"""
