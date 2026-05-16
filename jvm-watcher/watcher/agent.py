import datetime
import json
import logging
import time as _time

import anthropic

from .config import settings

logger = logging.getLogger(__name__)

# What the watcher can ask JVM Analyser to collect
_AVAILABLE_COMMANDS = """
Available diagnostic commands (request only what you need):

  heap_dump         – full HPROF heap dump       [heavy: 100–800 MB, ~5 min]
  thread_dump       – jstack snapshot             [light: seconds]
  class_histogram   – live objects by class       [light: seconds]
  heap_info         – heap region summary         [light: seconds]
  nmt               – native memory tracking      [light: seconds]
  metaspace_stats   – metaspace detail            [light: seconds]
  code_cache        – JIT code cache stats        [light: seconds]
  smaps_rollup      – OS memory map rollup        [light: seconds]
  native_libs       – loaded native libraries     [light: seconds]
  jvm_flags         – active JVM flags            [light: seconds]
  process_status    – /proc/status snapshot       [light: seconds]
  jfr_profile       – 60s JFR recording           [medium: CPU/allocs/GC/locks]
"""

_SYSTEM = f"""\
You are an SRE triage assistant monitoring a JVM pod via Prometheus metrics.
You receive:
  • Watcher observations — a trend table of metric snapshots collected every ~3 min
    (newest entry = current state). A "Projected" line shows where each metric is
    headed if the current rate continues.
  • 60-min Prometheus aggregated summary (heap growth, GC rate, alloc rate, etc.)
  • Pod lifecycle context: age, restart count
  • Optionally: metric values at the time of the last analysis trigger

Your goal is to decide whether to collect diagnostics NOW — including BEFORE
thresholds are crossed if the trajectory makes the outcome clear.
{_AVAILABLE_COMMANDS}
── TRIGGER diagnostics when ──────────────────────────────────────────────────────
  Current-state rules:
  - heap_%  > 85%  or growing > 20pp in 60 min  → heap_dump + class_histogram + heap_info
  - heap_%  70–85% with sustained growth         → class_histogram + heap_info
  - gc_s/s  > 0.1  or high alloc rate            → jfr_profile
  - threads growing fast or very high            → thread_dump + jfr_profile
  - nonheap growing steadily > 50 MB             → metaspace_stats + class_histogram
  - container memory high but JVM heap OK        → nmt + smaps_rollup + process_status

  Predictive rules (act BEFORE the threshold is crossed):
  - Heap is at 65–85% AND projected to exceed 85% within 2 check intervals (~6 min)
    → trigger now with class_histogram + heap_info (don't wait for the dump threshold)
  - Thread count is rising steadily AND projected to reach saturation in < 15 min
    → trigger now with thread_dump + jfr_profile
  - GC rate is trending up across ≥ 3 consecutive observations
    → trigger now with jfr_profile
  - Any metric showing consistent monotonic growth over ≥ 4 observations (no plateau)
    → likely a real leak/issue, trigger early with appropriate commands

── ALWAYS SKIP (expected / self-resolving) ─────────────────────────────────────
  - Metrics TRENDING DOWN across last 3+ observations — already recovering
  - Spike then plateau (no continued growth) — transient burst, not a leak
  - GC burst that has since subsided to near-zero
  - All metrics stable (< 5pp heap variation, < 10 thread variation) across history
  - Same metric hovering at same level as last trigger state — duplicate

── Duplicate suppression ────────────────────────────────────────────────────────
  If "Last trigger state" is provided, only diagnose if the trajectory/level is
  MEANINGFULLY WORSE (heap +10pp, threads +50, or GC +0.05 s/s) than at trigger time.

Respond with ONLY valid JSON, no markdown:

Trigger: {{"action": "diagnose", "commands": ["cmd1"], "reason": "<one sentence>"}}
Skip:    {{"action": "skip", "reason": "<one sentence>"}}
"""


# ── Trend table builder ───────────────────────────────────────────────────────

def _build_trend_table(history: list[dict]) -> tuple[str, dict]:
    """
    Build a human-readable trend table from watcher history entries.

    Returns (table_text, projection) where projection has keys:
      heap_pp_per_hr, threads_per_hr, gc_per_hr,
      eta_heap_90_min, eta_threads_saturation_min
    """
    if not history:
        return "", {}

    now = _time.time()
    rows = []
    for entry in history:
        min_ago = (now - entry["time"]) / 60
        rows.append({
            "min_ago":    min_ago,
            "heap_pct":   entry.get("heap_pct", 0),
            "threads":    entry.get("threads", 0),
            "gc_rate":    entry.get("gc_rate", 0),
            "nonheap_mb": entry.get("nonheap_mb", 0),
        })

    lines = [
        "=== Watcher observations (newest = current) ===",
        f"{'Min ago':>8} | {'Heap%':>6} | {'Threads':>7} | {'GC s/s':>7} | {'NonHeap MB':>10}",
        "-" * 52,
    ]
    for r in rows:
        lines.append(
            f"{r['min_ago']:8.1f} | {r['heap_pct']:5.1f}% | {r['threads']:7.0f} | "
            f"{r['gc_rate']:7.3f} | {r['nonheap_mb']:10.1f}"
        )

    projection: dict = {}

    if len(rows) >= 2:
        oldest = rows[0]
        latest = rows[-1]
        span_hr = (oldest["min_ago"] - latest["min_ago"]) / 60  # latest min_ago is ~0

        if span_hr > 0:
            heap_rate   = (latest["heap_pct"]   - oldest["heap_pct"])   / span_hr
            thread_rate = (latest["threads"]     - oldest["threads"])    / span_hr
            gc_rate     = (latest["gc_rate"]     - oldest["gc_rate"])    / span_hr

            projection["heap_pp_per_hr"]    = round(heap_rate, 1)
            projection["threads_per_hr"]    = round(thread_rate, 1)
            projection["gc_per_hr"]         = round(gc_rate, 4)

            # ETA to heap 90%
            if heap_rate > 0:
                eta_heap = (90 - latest["heap_pct"]) / heap_rate * 60
                projection["eta_heap_90_min"] = round(eta_heap, 1)

            # ETA to 300 threads (typical saturation)
            if thread_rate > 0:
                eta_threads = (300 - latest["threads"]) / thread_rate * 60
                projection["eta_threads_sat_min"] = round(eta_threads, 1)

        lines.append("")
        lines.append(
            f"Projected rate: heap {projection.get('heap_pp_per_hr', 0):+.1f}pp/hr  "
            f"threads {projection.get('threads_per_hr', 0):+.1f}/hr  "
            f"gc {projection.get('gc_per_hr', 0):+.4f}/hr"
        )
        if "eta_heap_90_min" in projection:
            lines.append(f"ETA heap 90%: {projection['eta_heap_90_min']:.0f} min")
        if "eta_threads_sat_min" in projection:
            lines.append(f"ETA threads 300: {projection['eta_threads_sat_min']:.0f} min")

        # Monotonic growth detection (≥4 consecutive points)
        if len(rows) >= 4:
            last4_heap    = [r["heap_pct"] for r in rows[-4:]]
            last4_threads = [r["threads"]  for r in rows[-4:]]
            last4_gc      = [r["gc_rate"]  for r in rows[-4:]]
            if all(b > a for a, b in zip(last4_heap,    last4_heap[1:])):
                lines.append("⚠ Heap: 4 consecutive increases (monotonic growth pattern)")
            if all(b > a for a, b in zip(last4_threads, last4_threads[1:])):
                lines.append("⚠ Threads: 4 consecutive increases (monotonic growth pattern)")
            if all(b > a for a, b in zip(last4_gc,      last4_gc[1:])):
                lines.append("⚠ GC rate: 4 consecutive increases")

    return "\n".join(lines), projection


# Public alias so main.py can call it for display without duplicating logic
build_trend_table = _build_trend_table


# ── Decision class ────────────────────────────────────────────────────────────

class Decision:
    def __init__(self, action: str, commands: list[str], reason: str) -> None:
        self.action   = action    # "skip" | "diagnose"
        self.commands = commands
        self.reason   = reason

    def should_diagnose(self) -> bool:
        return self.action == "diagnose" and bool(self.commands)


# ── Main evaluation function ──────────────────────────────────────────────────

async def evaluate(
    pod: str,
    mem_pct: float,
    snap: object,          # JvmSnapshot
    metric_history: list[dict] | None = None,
    last_trigger_state: dict | None = None,
    pod_ctx: object | None = None,  # PodContext
) -> "Decision":
    """Ask Claude Haiku what diagnostics (if any) are needed for this pod."""
    if not settings.anthropic_api_key:
        logger.warning("No Anthropic API key — skipping AI evaluation for %s", pod)
        return Decision("skip", [], "no API key configured")

    lines: list[str] = []

    # 1. Pod lifecycle
    if pod_ctx:
        restart_info = (
            f"Last restarted: {pod_ctx.last_restart_minutes:.0f} min ago"
            if pod_ctx.last_restart_minutes is not None else "Never restarted"
        )
        lines.append(
            f"Pod age: {pod_ctx.age_minutes:.0f} min  |  "
            f"Total restarts: {pod_ctx.restart_count}  |  {restart_info}"
        )
        lines.append("")

    lines.append(f"Container memory: {mem_pct:.1f}% of limit")
    lines.append("")

    # 2. Watcher trend table (history collected every ~3 min)
    if metric_history and len(metric_history) >= 2:
        trend_table, projection = _build_trend_table(metric_history)
        lines.append(trend_table)
        lines.append("")
    else:
        projection = {}
        lines.append("(Insufficient history — first observation for this pod)")
        lines.append("")

    # 3. Prometheus 60-min aggregated summary
    lines.append("=== Prometheus 60-min aggregated summary ===")
    lines.append(snap.summary_text)

    # 4. Last trigger context for dedup
    if last_trigger_state:
        triggered_at = datetime.datetime.fromtimestamp(
            last_trigger_state["time"], tz=datetime.timezone.utc
        ).strftime("%Y-%m-%d %H:%M UTC")
        lines += [
            "",
            f"Last trigger state (at {triggered_at}):",
            f"  heap_pct : {last_trigger_state.get('heap_pct', 0):.1f}%",
            f"  threads  : {last_trigger_state.get('threads', 0):.0f}",
            f"  gc_rate  : {last_trigger_state.get('gc_rate', 0):.3f} s/s",
        ]

    metrics_summary = "\n".join(lines)

    client = anthropic.AsyncAnthropic(api_key=settings.anthropic_api_key)
    try:
        response = await client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=256,
            system=_SYSTEM,
            messages=[{"role": "user", "content": metrics_summary}],
        )
        raw = response.content[0].text.strip()
        # Strip markdown code fences if present
        if raw.startswith("```"):
            raw = raw[raw.index("\n") + 1:] if "\n" in raw else raw[3:]
            if raw.endswith("```"):
                raw = raw[: raw.rfind("```")]
            raw = raw.strip()
        data = json.loads(raw)
        return Decision(
            action=data.get("action", "skip"),
            commands=data.get("commands", []),
            reason=data.get("reason", ""),
        )
    except json.JSONDecodeError:
        logger.warning("Haiku returned non-JSON for pod %s: %s", pod, raw)
        return Decision("skip", [], "parse error")
    except Exception as exc:
        logger.warning("Haiku call failed for pod %s: %s", pod, exc)
        return Decision("skip", [], str(exc))
