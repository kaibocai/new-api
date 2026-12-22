"""Writes grafana/dashboards/cosmocai.json (run after editing the panels)."""

import json
import os

M = 'envoy_http_conn_manager_prefix="cosmocai"'
NET = 'device!~"lo|veth.*|docker.*|br-.*"'
PANELS = [
    ("CPU busy %", "percent", [("CPU", '100*(1-avg(rate(node_cpu_seconds_total{mode="idle"}[1m])))')]),
    ("Memory used %", "percent", [("memory", "100*(1-node_memory_MemAvailable_bytes/node_memory_MemTotal_bytes)")]),
    ("Network (host NICs)", "Bps", [("in", f"sum(rate(node_network_receive_bytes_total{{{NET}}}[1m]))"),
                                    ("out", f"sum(rate(node_network_transmit_bytes_total{{{NET}}}[1m]))")]),
    ("Open requests / SSE streams at Envoy", "short",
     [("client requests open", f"sum(envoy_http_downstream_rq_active{{{M}}})"),
      ("requests open to New API", 'sum(envoy_cluster_upstream_rq_active{envoy_cluster_name="newapi"})')]),
    ("Responses per second by class", "reqps",
     [("{{envoy_response_code_class}}xx", f"sum by (envoy_response_code_class)(rate(envoy_http_downstream_rq_xx{{{M}}}[1m]))")]),
    ("Errors in the last 5 minutes", "short",
     [("4xx", f'sum(increase(envoy_http_downstream_rq_xx{{{M},envoy_response_code_class="4"}}[5m]))'),
      ("5xx", f'sum(increase(envoy_http_downstream_rq_xx{{{M},envoy_response_code_class="5"}}[5m]))'),
      ("upstream resets", 'sum(increase(envoy_cluster_upstream_rq_rx_reset{envoy_cluster_name="newapi"}[5m]))')]),
    ("Whole request / stream time at Envoy (ms)", "ms",
     [(f"p{q}", f"histogram_quantile(0.{q},sum(rate(envoy_http_downstream_rq_time_bucket{{{M}}}[5m])) by (le))")
      for q in (50, 95, 99)]),
    ("New API replicas healthy (Envoy health check)", "short",
     [("healthy", 'sum(envoy_cluster_membership_healthy{envoy_cluster_name="newapi"})'),
      ("total", 'sum(envoy_cluster_membership_total{envoy_cluster_name="newapi"})')]),
]
NOTE = """**What this board shows and what it does not**

- Sources: Envoy admin stats and node-exporter on this VM, scraped every 15 s, kept 7 days. Nothing from requests or
  replies is collected: no prompts, outputs, keys or user identities.
- Not here: time to first content (TTFT), gaps between stream events and billing checks. New API exports no metrics
  and Envoy does not time the first body byte; these come from the benchmark results (`e2e/sse-bench`).
- B-series CPU credits are an Azure platform metric: `./stage.sh azure-metrics` or the portal (VM > Metrics).
- Envoy times whole requests, so for SSE the duration is the stream length, not latency."""


def panel(i, title, unit, targets):
    return {"id": i, "type": "timeseries", "title": title, "datasource": {"type": "prometheus", "uid": "prom"},
            "gridPos": {"h": 8, "w": 12, "x": (i - 1) % 2 * 12, "y": (i - 1) // 2 * 8 + 6},
            "fieldConfig": {"defaults": {"unit": unit, "min": 0}, "overrides": []},
            "options": {"legend": {"displayMode": "list", "placement": "bottom"}, "tooltip": {"mode": "multi"}},
            "targets": [{"refId": chr(65 + n), "expr": expr, "legendFormat": legend}
                        for n, (legend, expr) in enumerate(targets)]}


board = {"uid": "cosmocai-staging", "title": "cosmocai staging", "schemaVersion": 39, "version": 1,
         "time": {"from": "now-1h", "to": "now"}, "refresh": "15s", "tags": ["cosmocai"],
         "panels": [{"id": 100, "type": "text", "title": "Scope", "gridPos": {"h": 6, "w": 24, "x": 0, "y": 0},
                     "options": {"mode": "markdown", "content": NOTE}}]
         + [panel(i + 1, *p) for i, p in enumerate(PANELS)]}
out = os.path.join(os.path.dirname(os.path.abspath(__file__)), "grafana", "dashboards", "cosmocai.json")
with open(out, "w") as f:
    json.dump(board, f, indent=1)
    f.write("\n")
print(out)
