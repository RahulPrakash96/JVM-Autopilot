"""
Parse a JFR recording into a text summary for Claude.

Uses the JDK's `jfr print` CLI (JDK 14+) to decode the binary recording,
then extracts and summarises the most diagnostically useful event types.
"""

import asyncio
import logging
import re
from collections import defaultdict
from pathlib import Path

logger = logging.getLogger(__name__)

_JFR_BIN = "/Library/Java/JavaVirtualMachines/zulu-17.jdk/Contents/Home/bin/jfr"

# Events we care about — covers CPU, allocations, GC, locks, exceptions
_EVENTS = ",".join([
    "jdk.CPULoad",
    "jdk.GarbageCollection",
    "jdk.GCHeapSummary",
    "jdk.ObjectAllocationInNewTLAB",
    "jdk.ObjectAllocationOutsideTLAB",
    "jdk.JavaMonitorWait",
    "jdk.ThreadPark",
    "jdk.ExceptionStatistics",
    "jdk.JavaExceptionThrow",
    "jdk.ClassLoaderStatistics",
    "jdk.ThreadCPULoad",
    "jdk.NativeMethodSample",
])

_MAX_OUTPUT_CHARS = 80_000
_TOP_N = 20


async def parse(jfr_path: str) -> str:
    """
    Run `jfr print` on the recording and return a structured text summary.
    Returns empty string if parsing fails.
    """
    path = Path(jfr_path)
    if not path.exists():
        logger.warning("JFR file not found: %s", jfr_path)
        return ""

    jfr_bin = Path(_JFR_BIN)
    if not jfr_bin.exists():
        logger.warning("jfr CLI not found at %s", _JFR_BIN)
        return ""

    logger.info("Parsing JFR recording %s (%s)", path.name, _fmt(path.stat().st_size))

    try:
        proc = await asyncio.create_subprocess_exec(
            str(jfr_bin), "print",
            "--events", _EVENTS,
            "--json",
            str(path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=120)
    except asyncio.TimeoutError:
        logger.error("jfr print timed out for %s", path.name)
        return ""
    except Exception as exc:
        logger.error("jfr print failed: %s", exc)
        return ""

    if proc.returncode != 0:
        logger.warning("jfr print exited %d: %s", proc.returncode, stderr.decode()[:500])
        # Fall back to plain text output (no --json)
        return await _parse_plain(str(jfr_bin), str(path))

    import json
    try:
        data = json.loads(stdout.decode("utf-8", errors="replace"))
        return _summarise_json(data, path.name)
    except Exception as exc:
        logger.warning("JFR JSON parse failed (%s), falling back to plain text", exc)
        return await _parse_plain(str(jfr_bin), str(path))


async def _parse_plain(jfr_bin: str, jfr_path: str) -> str:
    """Fallback: run jfr print without --json and return truncated raw output."""
    try:
        proc = await asyncio.create_subprocess_exec(
            jfr_bin, "print", "--events", _EVENTS, jfr_path,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=120)
        text = stdout.decode("utf-8", errors="replace")
        if len(text) > _MAX_OUTPUT_CHARS:
            text = text[:_MAX_OUTPUT_CHARS] + "\n... [truncated]"
        return f"=== JFR Profile ({Path(jfr_path).name}) ===\n{text}"
    except Exception as exc:
        logger.error("jfr plain print failed: %s", exc)
        return ""


def _summarise_json(data: dict, filename: str) -> str:
    """Extract structured summaries from the jfr --json output."""
    recording = data.get("recording", {})
    events: list[dict] = recording.get("events", [])

    cpu_loads: list[float] = []
    gc_events: list[dict] = []
    heap_summaries: list[dict] = []
    allocations: dict[str, int] = defaultdict(int)   # class → count
    alloc_bytes: dict[str, int] = defaultdict(int)   # class → bytes
    monitor_waits: list[float] = []
    thread_cpu: dict[str, float] = defaultdict(float)
    exceptions: dict[str, int] = defaultdict(int)

    for event in events:
        name = event.get("type", {}).get("name", "")
        values = event.get("values", {})

        if name == "jdk.CPULoad":
            jvm_user = values.get("jvmUser", 0)
            cpu_loads.append(float(jvm_user))

        elif name == "jdk.GarbageCollection":
            gc_events.append({
                "cause": values.get("cause", "?"),
                "duration_ms": _duration_ms(values.get("duration", "0 ms")),
            })

        elif name == "jdk.GCHeapSummary":
            used = values.get("heapUsed", 0)
            committed = values.get("heapSpace", {}).get("committedSize", 0)
            heap_summaries.append({"used": int(used), "committed": int(committed)})

        elif name in ("jdk.ObjectAllocationInNewTLAB", "jdk.ObjectAllocationOutsideTLAB"):
            cls = values.get("objectClass", {}).get("name", "unknown")
            size = int(values.get("allocationSize", 0) or values.get("tlabSize", 0))
            allocations[cls] += 1
            alloc_bytes[cls] += size

        elif name == "jdk.JavaMonitorWait":
            dur = _duration_ms(values.get("duration", "0 ms"))
            monitor_waits.append(dur)

        elif name == "jdk.ThreadCPULoad":
            thread = values.get("eventThread", {}).get("javaName", "unknown")
            user = float(values.get("user", 0))
            thread_cpu[thread] = max(thread_cpu[thread], user)

        elif name in ("jdk.JavaExceptionThrow", "jdk.ExceptionStatistics"):
            exc_cls = values.get("thrownClass", {}).get("name") or values.get("exceptionClass", {}).get("name") or "unknown"
            count = int(values.get("throwables", 1))
            exceptions[exc_cls] += count

    lines = [f"=== JFR Profile ({filename}) ===", ""]

    # CPU
    if cpu_loads:
        avg_cpu = sum(cpu_loads) / len(cpu_loads)
        max_cpu = max(cpu_loads)
        lines += [f"JVM CPU usage: avg={avg_cpu*100:.1f}%  peak={max_cpu*100:.1f}%", ""]

    # GC
    if gc_events:
        total_pause = sum(e["duration_ms"] for e in gc_events)
        causes = defaultdict(int)
        for e in gc_events:
            causes[e["cause"]] += 1
        lines += [
            f"GC events: {len(gc_events)} collections, total pause={total_pause:.0f}ms",
            "  Causes: " + ", ".join(f"{c}×{n}" for c, n in sorted(causes.items(), key=lambda x: -x[1])),
        ]

    # Heap trend
    if heap_summaries:
        first_mb = heap_summaries[0]["used"] / 1e6
        last_mb = heap_summaries[-1]["used"] / 1e6
        lines += [f"Heap used: start={first_mb:.0f}MB → end={last_mb:.0f}MB", ""]

    # Top allocating classes
    if alloc_bytes:
        top = sorted(alloc_bytes.items(), key=lambda x: -x[1])[:_TOP_N]
        total_bytes = sum(alloc_bytes.values())
        lines += [f"Top {min(len(top), _TOP_N)} allocation sites (by bytes):"]
        lines += [f"  {'#':<3} {'Class':<60} {'Count':>8} {'Bytes':>12} {'%':>5}"]
        lines += [f"  {'-'*87}"]
        for i, (cls, sz) in enumerate(top, 1):
            pct = sz / total_bytes * 100 if total_bytes else 0
            lines.append(f"  {i:<3} {cls:<60} {allocations[cls]:>8,} {_fmt(sz):>12} {pct:>4.1f}%")
        lines.append("")

    # Thread CPU hotspots
    if thread_cpu:
        top_threads = sorted(thread_cpu.items(), key=lambda x: -x[1])[:10]
        lines += ["Top threads by peak CPU:"]
        for thread, cpu in top_threads:
            lines.append(f"  {cpu*100:5.1f}%  {thread}")
        lines.append("")

    # Lock contention
    if monitor_waits:
        total_wait = sum(monitor_waits)
        lines += [
            f"Lock contention: {len(monitor_waits)} monitor waits, total={total_wait:.0f}ms, "
            f"avg={total_wait/len(monitor_waits):.1f}ms",
            "",
        ]

    # Exceptions
    if exceptions:
        top_exc = sorted(exceptions.items(), key=lambda x: -x[1])[:10]
        lines += ["Top exception types:"]
        for cls, cnt in top_exc:
            lines.append(f"  {cnt:>6,}×  {cls}")
        lines.append("")

    result = "\n".join(lines)
    if len(result) > _MAX_OUTPUT_CHARS:
        result = result[:_MAX_OUTPUT_CHARS] + "\n... [truncated]"
    return result


def _duration_ms(value: str | int | float) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    match = re.search(r"([\d.]+)\s*ms", str(value))
    if match:
        return float(match.group(1))
    match = re.search(r"([\d.]+)\s*s", str(value))
    if match:
        return float(match.group(1)) * 1000
    return 0.0


def _fmt(n: int) -> str:
    if n >= 1 << 30: return f"{n / (1 << 30):.2f} GB"
    if n >= 1 << 20: return f"{n / (1 << 20):.1f} MB"
    if n >= 1 << 10: return f"{n / (1 << 10):.1f} KB"
    return f"{n} B"
