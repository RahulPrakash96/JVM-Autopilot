"""
Tier-2 JVM metrics fetch from in-cluster Prometheus.

Only called for a specific pod after tier-1 memory check has flagged it.
All queries are scoped to pod_name + namespace — no broad sweeps.
"""

import logging
import time

import httpx

from .config import settings

logger = logging.getLogger(__name__)

_STEP   = "5m"
_WINDOW = 60 * 60   # 60 min → 12 samples


def _range_url() -> str:
    return f"{settings.prometheus_url.rstrip('/')}/api/v1/query_range"


async def fetch_jvm_metrics(pod: str, namespace: str) -> str | None:
    """
    Fetch a 60-min JVM trend for a single pod from Prometheus.
    Returns a compact text block for Claude, or None if no data.

    Label convention in this cluster: pod_name (not pod), namespace.
    """
    end   = int(time.time())
    start = end - _WINDOW
    sel   = f'pod_name="{pod}",namespace="{namespace}"'

    queries: dict[str, str] = {
        "heap_used": f'max(jvm_memory_used_bytes{{{sel},area="heap"}})',
        "heap_max":  f'max(jvm_memory_max_bytes{{{sel},area="heap"}})',
        "nonheap":   f'max(jvm_memory_used_bytes{{{sel},area="nonheap"}})',
        "gc_rate":   f'sum(rate(jvm_gc_pause_seconds_sum{{{sel}}}[5m]))',
        "threads":   f'max(jvm_threads_live_threads{{{sel}}})',
        "gc_alloc":  f'sum(rate(jvm_gc_memory_allocated_bytes_total{{{sel}}}[5m]))',
    }

    raw: dict[str, list[float]] = {}
    logger.info("Fetching JVM metrics  pod=%s  namespace=%s", pod, namespace)
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            for key, q in queries.items():
                logger.debug("  %-12s  %s", key, q)
                resp = await client.get(
                    _range_url(),
                    params={"query": q, "start": start, "end": end, "step": _STEP},
                )
                resp.raise_for_status()
                result = resp.json().get("data", {}).get("result", [])
                raw[key] = [float(v) for _, v in result[0]["values"]] if result else []
                logger.debug("  %-12s  %d samples", key, len(raw[key]))
    except Exception as exc:
        logger.warning("JVM metrics fetch failed for pod %s: %s", pod, exc)
        return None

    if not any(raw.values()):
        logger.warning("All JVM metrics empty for pod %s", pod)
        return None

    def _row(label: str, vals: list[float], *, dec: int = 1, suffix: str = "") -> str:
        if not vals:
            return f"{label}: no data"
        nums  = ", ".join(f"{v:.{dec}f}" for v in vals)
        delta = vals[-1] - vals[0]
        sign  = "+" if delta >= 0 else ""
        return f"{label}: [{nums}]  now={vals[-1]:.{dec}f}{suffix}  Δ={sign}{delta:.{dec}f}{suffix}"

    lines: list[str] = [f"Pod: {pod}  |  60-min JVM trend  |  12 × 5-min samples\n"]

    heap_used = raw.get("heap_used", [])
    heap_max  = raw.get("heap_max",  [])
    if heap_used and heap_max:
        pct = [round(u / m * 100, 1) if m > 0 else 0.0 for u, m in zip(heap_used, heap_max)]
        lines.append(_row("heap_%     ", pct, suffix="%"))
    else:
        lines.append("heap_%     : no data")

    nh = raw.get("nonheap", [])
    lines.append(_row("nonheap_mb ", [round(v / 1e6, 1) for v in nh], suffix=" MB") if nh else "nonheap_mb : no data")

    gc = raw.get("gc_rate", [])
    lines.append(_row("gc_s/s     ", gc, dec=3, suffix=" s/s") if gc else "gc_s/s     : no data")

    alloc = raw.get("gc_alloc", [])
    lines.append(_row("alloc_mb/s ", [round(v / 1e6, 2) for v in alloc], dec=2, suffix=" MB/s") if alloc else "alloc_mb/s : no data")

    threads = raw.get("threads", [])
    lines.append(_row("threads    ", threads, dec=0) if threads else "threads    : no data")

    return "\n".join(lines)


class JvmSnapshot:
    """Current metric values + formatted text for Claude."""
    def __init__(self, raw: dict[str, list[float]], pod: str) -> None:
        heap_used = raw.get("heap_used", [])
        heap_max  = raw.get("heap_max",  [])
        nh        = raw.get("nonheap", [])
        gc        = raw.get("gc_rate", [])
        threads   = raw.get("threads", [])
        alloc     = raw.get("gc_alloc", [])

        pct = (
            [round(u / m * 100, 1) if m > 0 else 0.0 for u, m in zip(heap_used, heap_max)]
            if heap_used and heap_max else []
        )

        # Current values (last sample)
        self.heap_pct: float         = pct[-1]       if pct     else 0.0
        self.threads: float          = threads[-1]   if threads else 0.0
        self.gc_rate: float          = gc[-1]        if gc      else 0.0
        self.nonheap_mb: float       = nh[-1] / 1e6  if nh      else 0.0
        self.alloc_mb_s: float       = alloc[-1] / 1e6 if alloc else 0.0

        # Growth over the 60-min window
        self.heap_growth_pp: float   = (pct[-1] - pct[0])         if len(pct)     >= 2 else 0.0
        self.nonheap_growth_mb: float = ((nh[-1] - nh[0]) / 1e6)  if len(nh)      >= 2 else 0.0
        self.thread_growth: float    = (threads[-1] - threads[0]) if len(threads) >= 2 else 0.0

        # Formatted text for Claude
        def _row(label: str, vals: list[float], *, dec: int = 1, suffix: str = "") -> str:
            if not vals:
                return f"{label}: no data"
            nums  = ", ".join(f"{v:.{dec}f}" for v in vals)
            delta = vals[-1] - vals[0]
            sign  = "+" if delta >= 0 else ""
            return f"{label}: [{nums}]  now={vals[-1]:.{dec}f}{suffix}  Δ={sign}{delta:.{dec}f}{suffix}"

        lines = [f"Pod: {pod}  |  60-min JVM trend  |  12 × 5-min samples\n"]
        lines.append(_row("heap_%     ", pct, suffix="%") if pct else "heap_%     : no data")
        lines.append(_row("nonheap_mb ", [round(v / 1e6, 1) for v in nh], suffix=" MB") if nh else "nonheap_mb : no data")
        lines.append(_row("gc_s/s     ", gc, dec=3, suffix=" s/s") if gc else "gc_s/s     : no data")
        lines.append(_row("alloc_mb/s ", [round(v / 1e6, 2) for v in alloc], dec=2, suffix=" MB/s") if alloc else "alloc_mb/s : no data")
        lines.append(_row("threads    ", threads, dec=0) if threads else "threads    : no data")
        self.summary_text = "\n".join(lines)


async def fetch_jvm_snapshot(pod: str, namespace: str) -> "JvmSnapshot | None":
    """
    Fetch a 60-min JVM trend and return a JvmSnapshot with both
    raw metric values (for threshold checks) and formatted text (for Claude).
    """
    end   = int(time.time())
    start = end - _WINDOW
    sel   = f'pod_name="{pod}",namespace="{namespace}"'

    queries: dict[str, str] = {
        "heap_used": f'max(jvm_memory_used_bytes{{{sel},area="heap"}})',
        "heap_max":  f'max(jvm_memory_max_bytes{{{sel},area="heap"}})',
        "nonheap":   f'max(jvm_memory_used_bytes{{{sel},area="nonheap"}})',
        "gc_rate":   f'sum(rate(jvm_gc_pause_seconds_sum{{{sel}}}[5m]))',
        "threads":   f'max(jvm_threads_live_threads{{{sel}}})',
        "gc_alloc":  f'sum(rate(jvm_gc_memory_allocated_bytes_total{{{sel}}}[5m]))',
    }

    raw: dict[str, list[float]] = {}
    logger.info("Fetching JVM snapshot  pod=%s  namespace=%s", pod, namespace)
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            for key, q in queries.items():
                resp = await client.get(
                    _range_url(),
                    params={"query": q, "start": start, "end": end, "step": _STEP},
                )
                resp.raise_for_status()
                result = resp.json().get("data", {}).get("result", [])
                raw[key] = [float(v) for _, v in result[0]["values"]] if result else []
    except Exception as exc:
        logger.warning("JVM snapshot fetch failed for pod %s: %s", pod, exc)
        return None

    if not any(raw.values()):
        logger.warning("All JVM metrics empty for pod %s", pod)
        return None

    return JvmSnapshot(raw, pod)
