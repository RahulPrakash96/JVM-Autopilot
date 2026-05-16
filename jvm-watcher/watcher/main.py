"""
JVM Watcher — smart tiered monitoring with historical trend analysis.

Every interval_minutes per service:
  Tier 1 — Kubernetes API: memory % + pod age/restart context
            Pre-filter: skip pods in startup_grace_minutes / restart_grace_minutes window
            Record:     append to per-pod rolling history (MAX_HISTORY_ENTRIES snapshots)
  Tier 2 — Prometheus: full 60-min JVM snapshot per pod
  Tier 3 — Claude Haiku: evaluate with trend table + projections + last-trigger context
            · current-state rules (threshold crossings)
            · predictive rules (trigger early if trajectory is clear)
            · skip rules (trending down, transient burst, duplicate)
  Dedup  — if already triggered, only re-trigger if metrics have meaningfully worsened
"""

import asyncio
import json
import logging
import os
import sys
import time
from pathlib import Path

import httpx

from .agent import evaluate, build_trend_table
from .config import WatchTarget, settings
from .metrics_api import PodContext, get_pod_contexts, get_pod_memory_pct
from .prometheus import JvmSnapshot, fetch_jvm_snapshot

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(name)s  %(message)s",
)
logger = logging.getLogger("jvm-watcher")

_TARGETS_FILE = Path(os.environ.get("TARGETS_FILE", Path(__file__).parent.parent / "watch_targets.json"))

# Rolling history of watcher observations per pod (newest last)
# Each entry: {time, heap_pct, threads, gc_rate, nonheap_mb, alloc_mb_s, mem_pct}
_metric_history: dict[str, list[dict]] = {}
MAX_HISTORY_ENTRIES = 20   # ~1 hr at 3-min interval

# Per-pod trigger state: metric values at the time of last trigger (for dedup)
_last_trigger_state: dict[str, dict] = {}


def _record_snapshot(pod: str, snap: "JvmSnapshot", mem_pct: float) -> None:
    """Append current metrics to the per-pod rolling history window."""
    if pod not in _metric_history:
        _metric_history[pod] = []
    _metric_history[pod].append({
        "time":       time.time(),
        "heap_pct":   snap.heap_pct,
        "threads":    snap.threads,
        "gc_rate":    snap.gc_rate,
        "nonheap_mb": snap.nonheap_mb,
        "alloc_mb_s": snap.alloc_mb_s,
        "mem_pct":    mem_pct,
    })
    if len(_metric_history[pod]) > MAX_HISTORY_ENTRIES:
        _metric_history[pod] = _metric_history[pod][-MAX_HISTORY_ENTRIES:]


def _load_targets() -> list[WatchTarget]:
    try:
        raw = json.loads(_TARGETS_FILE.read_text())
        return [WatchTarget(**t) for t in raw.get("targets", [])]
    except Exception as exc:
        logger.error("Failed to load watch_targets.json: %s", exc)
        return []


def _has_worsened(pod: str, snap: JvmSnapshot, target: WatchTarget) -> tuple[bool, str]:
    """
    Return (True, reason) if metrics have worsened meaningfully since the last trigger.
    Called only when pod is already in _last_trigger_state.
    """
    last = _last_trigger_state[pod]
    heap_growth   = snap.heap_pct - last.get("heap_pct", 0.0)
    thread_growth = snap.threads  - last.get("threads",  0.0)
    gc_growth     = snap.gc_rate  - last.get("gc_rate",  0.0)

    if heap_growth >= target.retrigger_heap_growth_pp:
        return True, f"heap grew {heap_growth:+.1f}pp since last trigger (now {snap.heap_pct:.1f}%)"
    if thread_growth >= target.retrigger_thread_growth:
        return True, f"threads grew {thread_growth:+.0f} since last trigger (now {snap.threads:.0f})"
    if gc_growth >= target.retrigger_gc_rate_growth:
        return True, f"GC rate grew {gc_growth:+.3f} s/s since last trigger (now {snap.gc_rate:.3f})"
    return False, ""

    return False


def _log_pod_snapshot(
    pod: str,
    snap: "JvmSnapshot",
    mem_pct: float,
    ctx: "PodContext | None",
    history: list[dict],
) -> None:
    """Print a demo-friendly formatted block: current snapshot + trend table."""
    import datetime as _dt
    now_str = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    W = 70  # box width

    def _box_line(text: str = "") -> str:
        return f"║  {text:<{W - 4}}║"

    def _divider() -> str:
        return "╠" + "═" * (W - 2) + "╣"

    lines: list[str] = []
    lines.append("╔" + "═" * (W - 2) + "╗")

    # Header
    header = f"  JVM AUTOPILOT — POD SNAPSHOT  {now_str}"
    lines.append(f"║{header:<{W - 2}}║")
    lines.append(_divider())

    # Pod name
    lines.append(_box_line(f"Pod:  {pod}"))
    lines.append(_box_line())

    # Current metrics row
    age_str     = f"{ctx.age_minutes:.1f} min"      if ctx else "n/a"
    restarts    = str(ctx.restart_count)             if ctx else "n/a"
    last_rst    = (f"{ctx.last_restart_minutes:.0f} min ago" if ctx and ctx.last_restart_minutes is not None else "never")
    lines.append(_box_line(f"{'Container mem':>14}: {mem_pct:5.1f}%     {'Heap':>8}: {snap.heap_pct:5.1f}%     {'Age':>4}: {age_str}"))
    lines.append(_box_line(f"{'Threads':>14}: {snap.threads:5.0f}      {'GC rate':>8}: {snap.gc_rate:5.3f} s/s  {'Restarts':>4}: {restarts} (last {last_rst})"))
    lines.append(_box_line(f"{'NonHeap':>14}: {snap.nonheap_mb:5.1f} MB  {'Alloc':>8}: {snap.alloc_mb_s:5.2f} MB/s"))
    lines.append(_divider())

    # Trend table
    if len(history) >= 2:
        trend_text, projection = build_trend_table(history)
        lines.append(_box_line("TREND TABLE (newest entry = current state)"))
        lines.append(_box_line())
        for row in trend_text.splitlines():
            lines.append(_box_line(row))
        lines.append(_box_line())

        # Projections
        heap_rate = projection.get("heap_pp_per_hr", 0)
        thr_rate  = projection.get("threads_per_hr", 0)
        gc_rate   = projection.get("gc_per_hr", 0)
        lines.append(_box_line(f"Projected rate:  heap {heap_rate:+.1f} pp/hr   threads {thr_rate:+.1f}/hr   gc {gc_rate:+.4f}/hr"))
        if "eta_heap_90_min" in projection:
            lines.append(_box_line(f"ETA heap 90%:  {projection['eta_heap_90_min']:.0f} min"))
        if "eta_threads_sat_min" in projection:
            lines.append(_box_line(f"ETA threads saturation:  {projection['eta_threads_sat_min']:.0f} min"))
    else:
        lines.append(_box_line("TREND:  (first observation — no history yet)"))

    lines.append("╚" + "═" * (W - 2) + "╝")
    logger.info("\n%s", "\n".join(lines))


async def _trigger(pod: str, target: WatchTarget, commands: list[str], reason: str, snap: "JvmSnapshot", mem_pct: float = 0.0, ctx: "PodContext | None" = None) -> None:
    # Print formatted snapshot + trend box whenever we actually fire the analyser
    _log_pod_snapshot(pod, snap, mem_pct, ctx, _metric_history.get(pod, []))
    csp, _, cluster_name = target.cluster.partition("/")
    payload = {
        "env":           target.env,
        "csp":           csp or "gcp",
        "cluster":       cluster_name or target.cluster,
        "pod":           pod,
        "service_name":  target.service,
        "commands":      commands,
        "auto_analyze":  True,
        "fetch_grafana": True,
        "fetch_logs":    True,
        "triggered_by":  "watcher",
    }
    url = f"{settings.jvm_analyser_url.rstrip('/')}/api/analyze"

    logger.info("-" * 60)
    logger.info("API CALL  POST %s", url)
    logger.info("  pod      : %s", pod)
    logger.info("  service  : %s", target.service)
    logger.info("  env      : %s / %s", target.env, target.cluster)
    logger.info("  commands : %s", commands)
    logger.info("  reason   : %s", reason)
    logger.info("-" * 60)

    if settings.dry_run:
        logger.info("DRY RUN — skipping actual HTTP request")
    else:
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await client.post(url, json=payload)
                resp.raise_for_status()
                data = resp.json()
            logger.info("Job started: id=%s  url=%s", data.get("job_id"), data.get("url"))
        except Exception as exc:
            logger.error("Failed to trigger JVM Analyser for pod %s: %s", pod, exc)
            return

    # Record metric state at trigger time so we can detect future worsening
    _last_trigger_state[pod] = {
        "heap_pct": snap.heap_pct,
        "threads":  snap.threads,
        "gc_rate":  snap.gc_rate,
        "time":     time.time(),
    }


async def _check_service(target: WatchTarget) -> None:
    """
    Run one full evaluation pass for a single service.

    Flow:
      Tier 1 — K8s: pod discovery + memory % + pod age/restart context
      Pre-filter — skip pods in startup/restart grace window (known-noisy)
      Tier 2 — Prometheus snapshot: heap, threads, GC, nonheap (60-min trend)
      Tier 3 — Claude Haiku: diagnose/skip given full metrics + pod context
      Dedup  — only trigger if first time OR genuinely worsened since last trigger
    """
    # ── Tier 1: pod discovery, memory %, and pod context ─────────────────────
    pod_memory, pod_contexts = await asyncio.gather(
        get_pod_memory_pct(target.namespace, target.pod_prefix),
        get_pod_contexts(target.namespace, target.pod_prefix),
    )
    if not pod_memory:
        logger.debug("No pods or no memory data for service %s", target.service)
        return

    for pod, mem_pct in pod_memory.items():
        ctx: PodContext | None = pod_contexts.get(pod)

        # ── Pre-filter: skip pods in grace window (startup / recent restart) ──
        if ctx:
            if ctx.age_minutes < target.startup_grace_minutes:
                logger.info(
                    "Pod %s  age=%.1f min < grace %d min (startup warmup) — skipping",
                    pod, ctx.age_minutes, target.startup_grace_minutes,
                )
                continue
            if ctx.last_restart_minutes is not None and ctx.last_restart_minutes < target.restart_grace_minutes:
                logger.info(
                    "Pod %s  restarted %.1f min ago < grace %d min — skipping",
                    pod, ctx.last_restart_minutes, target.restart_grace_minutes,
                )
                continue

        # ── Tier 2: full JVM snapshot from Prometheus ─────────────────────────
        snap = await fetch_jvm_snapshot(pod, target.namespace)
        if not snap:
            logger.warning("No Prometheus data for pod %s — cannot evaluate", pod)
            continue

        logger.info(
            "Pod %-50s  container=%.1f%%  heap=%.1f%%  threads=%.0f  gc=%.3fs/s  age=%.1fmin  restarts=%d",
            pod, mem_pct, snap.heap_pct, snap.threads, snap.gc_rate,
            ctx.age_minutes if ctx else -1,
            ctx.restart_count if ctx else -1,
        )

        # Record this observation in rolling history (before evaluation so it's included)
        _record_snapshot(pod, snap, mem_pct)

        # ── Tier 3: Haiku decides diagnose/skip given full metric picture ──────
        last_state = _last_trigger_state.get(pod)
        history    = _metric_history.get(pod, [])
        decision = await evaluate(pod, mem_pct, snap, history, last_state, ctx)
        logger.info(
            "Pod %-50s  action=%-8s  reason=%s",
            pod, decision.action, decision.reason,
        )

        if not decision.should_diagnose():
            continue

        # ── Dedup: skip if already triggered and nothing meaningfully worsened ─
        if last_state is not None:
            worsened, worsen_reason = _has_worsened(pod, snap, target)
            if not worsened:
                logger.info(
                    "Pod %s — Haiku wants to diagnose but metrics not worse than last trigger "
                    "(heap Δ%.1fpp / threads Δ%.0f / gc Δ%.3f) — skipping duplicate",
                    pod,
                    snap.heap_pct - last_state.get("heap_pct", 0),
                    snap.threads  - last_state.get("threads",  0),
                    snap.gc_rate  - last_state.get("gc_rate",  0),
                )
                continue
            trigger_reason = f"{decision.reason} | worsened: {worsen_reason}"
        else:
            trigger_reason = decision.reason

        await _trigger(pod, target, decision.commands, trigger_reason, snap, mem_pct=mem_pct, ctx=ctx)


async def run() -> None:
    """Main watcher loop — runs forever."""
    logger.info("JVM Watcher starting")
    logger.info("  Prometheus   : %s", settings.prometheus_url)
    logger.info("  JVM Analyser : %s", settings.jvm_analyser_url)
    logger.info("  Dry run      : %s", settings.dry_run)

    last_checked: dict[str, float] = {}

    while True:
        targets = _load_targets()
        now     = time.time()

        for target in targets:
            interval_s = target.interval_minutes * 60
            if now - last_checked.get(target.service, 0) < interval_s:
                continue

            last_checked[target.service] = now
            try:
                await _check_service(target)
            except Exception as exc:
                logger.error("Unhandled error checking %s: %s", target.service, exc)

        await asyncio.sleep(settings.loop_tick_seconds)


def main() -> None:
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        logger.info("Watcher stopped")
        sys.exit(0)
