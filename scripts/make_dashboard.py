"""Write monitoring/grafana/dashboards/ocr.json. Run again after changing the panels below."""
import json
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "monitoring" / "grafana" / "dashboards" / "ocr.json"
SOURCE = {"type": "prometheus", "uid": "prometheus"}
panels, y = [], 0
next_id = iter(range(1, 1000))


def row(title):
    global y
    panels.append({"type": "row", "title": title, "id": next(next_id), "collapsed": False,
                   "gridPos": {"h": 1, "w": 24, "x": 0, "y": y}, "panels": []})
    y += 1


def panel(kind, title, targets, x, w, h=8, unit=None, description="", **options):
    item = {
        "type": kind, "title": title, "id": next(next_id), "datasource": SOURCE, "description": description,
        "gridPos": {"h": h, "w": w, "x": x, "y": y},
        "targets": [{"refId": chr(65 + i), "expr": expr, "legendFormat": legend, "datasource": SOURCE,
                     **({"instant": True, "range": False} if kind in ("stat", "table") else {}),
                     **({"format": "table"} if kind == "table" else {})}
                    for i, (expr, legend) in enumerate(targets)],
        "fieldConfig": {"defaults": {"unit": unit} if unit else {}, "overrides": []},
        "options": {},
    }
    if kind == "timeseries":
        item["interval"] = "1m"  # enough detail on a fresh Prometheus and on short time ranges
        item["fieldConfig"]["defaults"]["custom"] = {"lineWidth": 2, "fillOpacity": 8, "showPoints": "never"}
        item["options"] = {"legend": {"displayMode": "list", "placement": "bottom"},
                           "tooltip": {"mode": "multi", "sort": "desc"}}
    if kind == "stat":
        item["options"] = {"reduceOptions": {"calcs": ["lastNotNull"]}, "colorMode": "value",
                           "graphMode": "none", "textMode": "value"}
        item["fieldConfig"]["defaults"]["thresholds"] = options.pop("thresholds", {
            "mode": "absolute", "steps": [{"color": "text", "value": None}]})
        if "mappings" in options:
            item["fieldConfig"]["defaults"]["mappings"] = options.pop("mappings")
    if "decimals" in options:
        item["fieldConfig"]["defaults"]["decimals"] = options.pop("decimals")
    item.update(options)
    panels.append(item)


def steps(*pairs):
    return {"mode": "absolute", "steps": [{"color": color, "value": value} for value, color in pairs]}


UP_DOWN = [{"type": "value", "options": {"0": {"text": "Down", "color": "red"}, "1": {"text": "Up", "color": "green"}}}]

# --- Overview ---------------------------------------------------------------------------
row("Overview")
panel("stat", "App", [('up{job="ocr"}', "")], 0, 3, 4, mappings=UP_DOWN,
      thresholds=steps((None, "red"), (1, "green")))
panel("stat", "Model server", [("ocr_model_server_up", "")], 3, 3, 4, mappings=UP_DOWN,
      thresholds=steps((None, "red"), (1, "green")))
panel("stat", "Waiting tasks", [('sum(ocr_queue_tasks{status="queued"})', "")], 6, 3, 4)
panel("stat", "Running", [('sum(ocr_queue_tasks{status="running"})', "")], 9, 3, 4)
panel("stat", "Oldest wait", [("max(ocr_queue_oldest_wait_seconds)", "")], 12, 3, 4, unit="s",
      thresholds=steps((None, "text"), (1800, "orange"), (3600, "red")))
panel("stat", "Documents, 24 h", [('sum(increase(ocr_uploads_total{outcome="accepted"}[24h]))', "")], 15, 3, 4,
      decimals=0)
panel("stat", "Extractions failed, 24 h", [('sum(increase(ocr_tasks_total{kind="extract",status="failed"}[24h]))', "")],
      18, 3, 4, decimals=0, thresholds=steps((None, "text"), (1, "orange")))
panel("stat", "Alerts firing", [('count(ALERTS{alertstate="firing"}) or vector(0)', "")], 21, 3, 4,
      thresholds=steps((None, "green"), (1, "red")))
y += 4
panel("table", "Alerts firing now", [('ALERTS{alertstate="firing"}', "")], 0, 24, 5,
      fieldConfig={"defaults": {"noValue": "No alert firing"}, "overrides": []},
      description="Rules are in monitoring/alerts.yml.",
      transformations=[{"id": "organize", "options": {"excludeByName": {"Time": True, "Value": True, "__name__": True}}}])
y += 5

# --- Queue ------------------------------------------------------------------------------
row("Queue")
panel("timeseries", "Tasks in the queue", [("sum by (kind, status) (ocr_queue_tasks)", "{{kind}} {{status}}")], 0, 8)
panel("timeseries", "Oldest waiting task", [("ocr_queue_oldest_wait_seconds", "{{kind}}")], 8, 8, unit="s")
panel("timeseries", "Time spent waiting (90% under)",
      [("histogram_quantile(0.9, sum by (le, kind) (rate(ocr_queue_wait_seconds_bucket[30m])))", "{{kind}}")],
      16, 8, unit="s")
y += 8

# --- Extraction -------------------------------------------------------------------------
row("Extraction (language models)")
panel("timeseries", "Extractions per hour",
      [('sum by (model, fields, status) (increase(ocr_tasks_total{kind="extract"}[1h]))', "{{model}} {{fields}} {{status}}")],
      0, 8, decimals=0)
panel("timeseries", "Extraction time (median and 90%)",
      [("histogram_quantile(0.5, sum by (le, model, fields) (rate(ocr_extraction_seconds_bucket[1h])))", "median {{model}} {{fields}}"),
       ("histogram_quantile(0.9, sum by (le, model, fields) (rate(ocr_extraction_seconds_bucket[1h])))", "90% {{model}} {{fields}}")],
      8, 8, unit="s")
panel("timeseries", "Tokens written per second",
      [('sum by (model) (rate(ocr_llm_tokens_total{direction="output"}[10m]))', "{{model}}")], 16, 8)
y += 8
panel("timeseries", "Warnings per extraction",
      [("sum by (model, fields) (rate(ocr_extraction_warnings_sum[6h])) / sum by (model, fields) (rate(ocr_extraction_warnings_count[6h]))",
        "{{model}} {{fields}}")], 0, 8)
panel("timeseries", "Retries per hour", [("sum by (kind) (increase(ocr_task_retries_total[1h]))", "{{kind}}")], 8, 8)
panel("timeseries", "Model download progress", [("ocr_model_download_progress", "{{model}}")], 16, 8,
      unit="percentunit")
y += 8

# --- Reading ----------------------------------------------------------------------------
row("Reading (OCRia-nano-1)")
panel("timeseries", "Uploads per hour", [("sum by (outcome) (increase(ocr_uploads_total[1h]))", "{{outcome}}")],
      0, 6, decimals=0)
panel("timeseries", "Pages read per hour", [("sum(increase(ocr_pages_total[1h]))", "pages")], 6, 6, decimals=0)
panel("timeseries", "Reading time per document",
      [("histogram_quantile(0.5, sum by (le) (rate(ocr_read_seconds_bucket[1h])))", "median"),
       ("histogram_quantile(0.9, sum by (le) (rate(ocr_read_seconds_bucket[1h])))", "90%")], 12, 6, unit="s")
panel("timeseries", "OCR confidence (median)",
      [("histogram_quantile(0.5, sum by (le) (rate(ocr_confidence_bucket[6h])))", "median")], 18, 6,
      unit="percentunit")
y += 8

# --- Server -----------------------------------------------------------------------------
row("Server (shared with other services)")
panel("timeseries", "CPU used", [('1 - avg(rate(node_cpu_seconds_total{mode="idle"}[5m]))', "all cores")], 0, 6,
      unit="percentunit")
panel("timeseries", "Memory", [("node_memory_MemTotal_bytes - node_memory_MemAvailable_bytes", "used"),
                               ("node_memory_MemAvailable_bytes", "available")], 6, 6, unit="bytes")
panel("timeseries", "Load average", [("node_load1", "1 min"), ("node_load5", "5 min"), ("node_load15", "15 min")],
      12, 6)
panel("timeseries", "Disk free",
      [('node_filesystem_avail_bytes{mountpoint="/",fstype!~"tmpfs|overlay"}', "server disk"),
       ("ocr_disk_free_bytes", "app data")], 18, 6, unit="bytes")
y += 8

dashboard = {
    "title": "Invoice OCR", "uid": "invoice-ocr", "editable": False, "schemaVersion": 39,
    "time": {"from": "now-24h", "to": "now"}, "refresh": "30s", "tags": ["ocr"],
    "timezone": "browser", "panels": panels,
}
OUT.write_text(json.dumps(dashboard, indent=1) + "\n")
print(f"Wrote {OUT} with {sum(p['type'] != 'row' for p in panels)} panels")
