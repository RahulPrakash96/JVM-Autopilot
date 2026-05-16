"""Fetch Prometheus metrics and Loki logs via Grafana datasource proxy.

Returns both a text summary (for Claude) and structured chart data (for the UI).
"""

import asyncio
import logging
import time
from dataclasses import dataclass, field

import httpx

from .config import settings

logger = logging.getLogger(__name__)

_RANGE_SECONDS = 3 * 60 * 60  # hard cap: 3 hours
_STEP = "120s"                  # 2-min resolution → ~90 points per series

# (promql_template, section)
_METRICS: list[tuple[str, str]] = [
    ('container_memory_working_set_bytes{{pod="{pod}",cluster="{cluster}"}}', "container"),
    ('container_memory_rss{{pod="{pod}",cluster="{cluster}"}}',               "container"),
    ('container_memory_cache{{pod="{pod}",cluster="{cluster}"}}',             "container"),
    ('kube_pod_container_resource_limits{{pod="{pod}",cluster="{cluster}",resource="memory"}}', "container"),
    ('jvm_memory_used_bytes{{pod="{pod}",cluster="{cluster}"}}',              "jvm"),
    ('jvm_memory_committed_bytes{{pod="{pod}",cluster="{cluster}"}}',         "jvm"),
    ('jvm_memory_max_bytes{{pod="{pod}",cluster="{cluster}"}}',               "jvm"),
    ('jvm_buffer_memory_used_bytes{{pod="{pod}",cluster="{cluster}"}}',       "jvm"),
    ('jvm_buffer_count_buffers{{pod="{pod}",cluster="{cluster}"}}',           "jvm"),
]

_BYTE_METRICS = {t.split("{")[0] for t, _ in _METRICS if "bytes" in t}


# ── Output types ──────────────────────────────────────────────────────────────

@dataclass
class ChartDataset:
    label: str
    data: list[dict]          # [{t: unix_s, v: float}]
    dashed: bool = False
    color: str = ""


@dataclass
class Chart:
    title: str
    unit: str                 # "MB" | "count"
    datasets: list[ChartDataset] = field(default_factory=list)


_LOKI_LINES = 500  # last N log lines to fetch


@dataclass
class GrafanaResult:
    text: str                 # formatted block for Claude
    charts: list[Chart]       # ready-to-render chart specs for the UI
    logs: str = ""            # raw log lines for Claude (from Loki)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _fmt_bytes(v: float) -> str:
    if v >= 1e9: return f"{v / 1e9:.2f}GB"
    if v >= 1e6: return f"{v / 1e6:.1f}MB"
    if v >= 1e3: return f"{v / 1e3:.1f}KB"
    return f"{v:.0f}B"


def _to_mb(values: list[float]) -> list[float]:
    return [round(v / 1e6, 2) for v in values]


def _trend(values: list[float]) -> str:
    if not values or len(values) < 2:
        return "→ stable"
    avg = sum(values) / len(values)
    cur = values[-1]
    return "↑ growing" if cur > avg * 1.08 else ("↓ shrinking" if cur < avg * 0.92 else "→ stable")


def _summarize_series(metric_name: str, result: list[dict]) -> str:
    if not result:
        return f"  {metric_name}: no data\n"
    is_bytes = metric_name in _BYTE_METRICS
    lines = [f"  {metric_name}:"]
    for series in result:
        labels = series.get("metric", {})
        sub = {k: labels[k] for k in ("area", "id", "pool", "type", "container") if k in labels}
        tag = ", ".join(f"{k}={v}" for k, v in sub.items()) or "total"
        values = [float(v) for _, v in series.get("values", [])]
        if not values:
            continue
        mn, mx, avg, cur = min(values), max(values), sum(values) / len(values), values[-1]
        fmt = _fmt_bytes if is_bytes else (lambda v: f"{v:.0f}")
        lines.append(f"    [{tag}] min={fmt(mn)} max={fmt(mx)} avg={fmt(avg)} now={fmt(cur)} ({_trend(values)})")
    return "\n".join(lines) + "\n"


# ── Chart builders ────────────────────────────────────────────────────────────

_CONTAINER_COLORS = {
    "container_memory_working_set_bytes": "#7c3aed",
    "container_memory_rss":               "#0891b2",
    "container_memory_cache":             "#059669",
    "kube_pod_container_resource_limits": "#dc2626",
}

_JVM_AREA_COLORS = {
    ("used",      "heap"):    "#7c3aed",
    ("committed", "heap"):    "#a855f7",
    ("max",       "heap"):    "#d8b4fe",
    ("used",      "nonheap"): "#0891b2",
    ("committed", "nonheap"): "#67e8f9",
}

_BUFFER_COLORS = ["#f59e0b", "#fbbf24"]


def _build_container_chart(raw_by_metric: dict[str, list[dict]]) -> Chart:
    chart = Chart(title="Container Memory — last 3h", unit="MB")
    for metric_name, color in _CONTAINER_COLORS.items():
        result = raw_by_metric.get(metric_name, [])
        for series in result:
            labels = series.get("metric", {})
            container_label = labels.get("container", "")
            tag = f"{metric_name.replace('container_memory_', '').replace('kube_pod_container_resource_limits', 'limit')}"
            if container_label:
                tag += f" ({container_label})"
            timestamps = [int(t) for t, _ in series.get("values", [])]
            values_mb = _to_mb([float(v) for _, v in series.get("values", [])])
            if timestamps:
                chart.datasets.append(ChartDataset(
                    label=tag,
                    data=[{"t": t, "v": v} for t, v in zip(timestamps, values_mb)],
                    dashed=(metric_name == "kube_pod_container_resource_limits"),
                    color=color,
                ))
    return chart


def _build_jvm_chart(raw_by_metric: dict[str, list[dict]]) -> Chart:
    """Aggregate JVM memory by (stat, area) and sum across pools."""
    chart = Chart(title="JVM Memory — last 3h", unit="MB")

    stats = ["used", "committed", "max"]
    areas = ["heap", "nonheap"]

    for stat in stats:
        metric_name = f"jvm_memory_{stat}_bytes"
        result = raw_by_metric.get(metric_name, [])

        # Bucket series by area label
        area_buckets: dict[str, dict[int, float]] = {}
        for series in result:
            area = series.get("metric", {}).get("area", "").lower()
            if area not in areas:
                continue
            if area not in area_buckets:
                area_buckets[area] = {}
            for t_str, v_str in series.get("values", []):
                t = int(float(t_str))
                area_buckets[area][t] = area_buckets[area].get(t, 0) + float(v_str)

        for area, bucket in area_buckets.items():
            if not bucket:
                continue
            sorted_t = sorted(bucket)
            values_mb = _to_mb([bucket[t] for t in sorted_t])
            color_key = (stat, area)
            color = _JVM_AREA_COLORS.get(color_key, "#9ca3af")
            chart.datasets.append(ChartDataset(
                label=f"{area} {stat}",
                data=[{"t": t, "v": v} for t, v in zip(sorted_t, values_mb)],
                dashed=(stat == "max"),
                color=color,
            ))

    return chart


def _build_buffer_chart(raw_by_metric: dict[str, list[dict]]) -> Chart | None:
    chart = Chart(title="NIO Buffer Pools — last 3h", unit="MB")
    result = raw_by_metric.get("jvm_buffer_memory_used_bytes", [])
    for i, series in enumerate(result):
        pool = series.get("metric", {}).get("id", f"pool-{i}")
        timestamps = [int(t) for t, _ in series.get("values", [])]
        values_mb = _to_mb([float(v) for _, v in series.get("values", [])])
        if timestamps:
            chart.datasets.append(ChartDataset(
                label=pool,
                data=[{"t": t, "v": v} for t, v in zip(timestamps, values_mb)],
                color=_BUFFER_COLORS[i % len(_BUFFER_COLORS)],
            ))
    return chart if chart.datasets else None


# ── Fetch ─────────────────────────────────────────────────────────────────────

async def _query_range(client: httpx.AsyncClient, query: str, start: int, end: int) -> list[dict]:
    url = (
        f"{settings.grafana_url.rstrip('/')}"
        f"/api/datasources/proxy/uid/{settings.grafana_datasource_uid}"
        f"/api/v1/query_range"
    )
    resp = await client.get(url, params={"query": query, "start": start, "end": end, "step": _STEP})
    resp.raise_for_status()
    return resp.json().get("data", {}).get("result", [])


def is_configured() -> bool:
    return bool(settings.grafana_url and settings.grafana_api_key and settings.grafana_datasource_uid)


def loki_configured() -> bool:
    return bool(settings.grafana_loki_uid and is_configured())


async def list_datasources() -> list[dict]:
    """List all available datasources in Grafana for debugging."""
    if not settings.grafana_url or not settings.grafana_api_key:
        return []

    url = f"{settings.grafana_url.rstrip('/')}/api/datasources"
    headers = {"Authorization": f"Bearer {settings.grafana_api_key}"}

    try:
        async with httpx.AsyncClient(headers=headers, timeout=10) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            datasources = resp.json()
            logger.info("Available Grafana datasources: %s",
                       [(ds.get('name'), ds.get('uid'), ds.get('type')) for ds in datasources])
            return datasources
    except Exception as e:
        logger.warning("Failed to list Grafana datasources: %s", e)
        return []


async def fetch_logs(
    client: httpx.AsyncClient,
    pod: str,
    cluster: str,
    log_service_name: str,
    start: int,
    end: int,
) -> str:
    """
    Fetch the last N log lines for a pod from Loki.
    Query: {service_name="<log_service_name>", cluster="<cluster>"} | pod=`<pod>`
    """
    if not loki_configured():
        return ""

    # Query logs by service_name and cluster, parse JSON, filter by pod
    logql = f'{{service_name="{log_service_name}",cluster="{cluster}"}} | json | pod=`{pod}`'
    logger.info("Loki query for pod %s: %s", pod, logql)
    url = (
        f"{settings.grafana_url.rstrip('/')}"
        f"/api/datasources/proxy/uid/{settings.grafana_loki_uid}"
        f"/loki/api/v1/query_range"
    )
    try:
        resp = await client.get(url, params={
            "query": logql,
            "start": start,
            "end": end,
            "limit": _LOKI_LINES,
            "direction": "backward",
        })
        resp.raise_for_status()
        data = resp.json()
        streams = data.get("data", {}).get("result", [])
        lines: list[tuple[int, str]] = []
        for stream in streams:
            for ts_ns, msg in stream.get("values", []):
                lines.append((int(ts_ns), msg))
        # Sort oldest-first
        lines.sort(key=lambda x: x[0])
        log_text = "\n".join(msg for _, msg in lines)
        logger.info("Fetched %d log lines for pod %s", len(lines), pod)
        return log_text
    except Exception as exc:
        logger.warning("Loki fetch failed for pod %s: %s", pod, exc)
        return ""



async def fetch_all(pod: str, cluster: str, log_service_name: str = "") -> GrafanaResult:
    """Fetch all metrics. Returns text (for Claude) + charts (for UI). Never raises."""
    logger.info("fetch_all called: pod=%s, log_service_name=%s, loki_configured=%s", pod, log_service_name, loki_configured())
    if not is_configured():
        logger.warning("Grafana not configured — skipping metrics fetch")
        return GrafanaResult(text="", charts=[])

    # List available datasources for debugging
    await list_datasources()

    end = int(time.time())
    start = end - _RANGE_SECONDS

    headers = {"Authorization": f"Bearer {settings.grafana_api_key}", "Accept": "application/json"}
    specs = [
        (tpl.split("{")[0], tpl.format(pod=pod, cluster=cluster), section)
        for tpl, section in _METRICS
    ]

    async with httpx.AsyncClient(headers=headers, timeout=30) as client:
        metric_coros = [_query_range(client, q, start, end) for _, q, _ in specs]
        log_coro = (
            fetch_logs(client, pod, cluster, log_service_name, start, end)
            if log_service_name and loki_configured()
            else asyncio.sleep(0, result="")
        )
        *raw_results, logs = await asyncio.gather(*metric_coros, log_coro, return_exceptions=True)
        if isinstance(logs, Exception):
            logger.warning("Log fetch error: %s", logs)
            logs = ""

    raw_by_metric: dict[str, list[dict]] = {}
    container_text_parts: list[str] = []
    jvm_text_parts: list[str] = []

    for (metric_name, _, section), result in zip(specs, raw_results):
        if isinstance(result, Exception):
            logger.warning("Grafana metric %s failed: %s", metric_name, result)
            result = []
        raw_by_metric[metric_name] = result
        entry = _summarize_series(metric_name, result)
        (container_text_parts if section == "container" else jvm_text_parts).append(entry)

    text = (
        f"=== Prometheus Metrics (last 3h, step=2m, pod={pod}, cluster={cluster}) ===\n\n"
        "Container / OS memory:\n" + "".join(container_text_parts) + "\n"
        "JVM memory:\n" + "".join(jvm_text_parts)
    )

    charts: list[Chart] = []
    charts.append(_build_container_chart(raw_by_metric))
    charts.append(_build_jvm_chart(raw_by_metric))
    buf = _build_buffer_chart(raw_by_metric)
    if buf:
        charts.append(buf)

    return GrafanaResult(text=text, charts=charts, logs=logs or "")
