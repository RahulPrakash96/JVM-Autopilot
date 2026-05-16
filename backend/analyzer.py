"""Claude AI analysis of JVM diagnostic files."""

import json
import logging
from pathlib import Path

import anthropic
from pydantic import BaseModel

from .config import settings

logger = logging.getLogger(__name__)

_client: anthropic.AsyncAnthropic | None = None

_MAX_FILE_CHARS = 60_000  # ~15K tokens per file, generous but bounded

_SYSTEM_PROMPT = """\
You are an expert JVM and Kubernetes performance engineer. Analyze the provided JVM \
diagnostic files and return a structured JSON analysis.

Your response MUST be a single valid JSON object matching this schema exactly:
{
  "summary": "<2-3 sentence executive summary of what you found>",
  "root_cause": "<primary root cause of any memory/performance issues detected, or 'No significant issues detected'>",
  "no_action_needed": <true if all metrics are healthy and no intervention is required, false otherwise>,
  "memory_breakdown": [
    {"label": "<region name>", "size_mb": <number>},
    ...
  ],
  "thread_analysis": "<summary of thread state distribution and any blocked/deadlocked threads>",
  "findings": [
    {"severity": "critical|warning|info", "title": "<short title>", "description": "<detailed description>"},
    ...
  ],
  "recommendations": [
    "<specific actionable recommendation>",
    ...
  ]
}

For memory_breakdown, always include these specific entries (use size_mb=0 if data is absent):
- "Heap Used" — current live heap bytes (NOT max or committed — the actual used figure)
- "Heap Max" — -Xmx / MaxHeapSize
- "Non-Heap Used" — total JVM non-heap used (Metaspace + Code Cache + Compressed Class Space combined)
- "Metaspace (non-class)" and "Metaspace (class)" — from metaspace report
- "Code Cache (used)" — from code_cache report
- "Native / NMT" — sum of NMT Internal + Compiler + Other categories if nmt data present
- "Thread Stacks" — NMT Thread category if present
- "Buffer Pools" — NIO direct buffers if present
- "RSS (process total)" — from process_status VmRSS line, ALWAYS include this even if other data is missing

The "heap_dump_analysis" section (if present) contains Eclipse MAT reports: \
Leak Suspects (retained object chains + GC root paths), System Overview, and Top Components. \
Use these to identify the precise root cause of memory leaks including which objects are \
retaining memory and why they are not being garbage collected.

The "jfr_profile_analysis" section (if present) contains a parsed JFR recording summary: \
CPU usage, GC pause times, top allocation sites by class and bytes, thread CPU hotspots, \
lock contention, and exception rates. Use this to identify which code paths are responsible \
for high allocation rates, CPU pressure, or lock contention.

Focus on: heap pressure, memory leaks, GC overhead, thread contention, deadlocks, \
native memory growth, metaspace bloat.

The "Prometheus / Grafana Metrics" section (if present) contains 3-hour time-series \
of container memory, JVM heap/non-heap, buffer pools, and resource limits. Use trends \
to determine if issues are growing or stable.

The "Grafana Pod Logs" section (if present) contains recent application log lines from \
the pod. Look for OOMKilled events, exception stack traces, GC warnings, connection errors, \
or any recurring error patterns that correlate with the JVM metrics.

Return ONLY the JSON object — no markdown fences, no preamble, no trailing text."""


def _get_client() -> anthropic.AsyncAnthropic:
    global _client
    if _client is None:
        _client = anthropic.AsyncAnthropic(api_key=settings.anthropic_api_key)
    return _client


class MemoryRegion(BaseModel):
    label: str
    size_mb: float


class Finding(BaseModel):
    severity: str
    title: str
    description: str


class AIAnalysis(BaseModel):
    summary: str
    root_cause: str
    no_action_needed: bool = False
    memory_breakdown: list[MemoryRegion]
    thread_analysis: str
    findings: list[Finding]
    recommendations: list[str]


async def analyze_job(
    job_id: str,
    local_files: dict[str, str],
    grafana_metrics: str | None = None,
    grafana_logs: str | None = None,
) -> AIAnalysis:
    """Send all downloaded diagnostic files to Claude and return structured analysis."""
    client = _get_client()

    # Build one text block per diagnostic file.
    # Only the last block gets cache_control — that single breakpoint caches the
    # entire prefix (system prompt + all file content) without exceeding the 4-block limit.
    file_blocks: list[dict] = []
    for cmd_type in sorted(local_files):
        path = local_files[cmd_type]
        try:
            text = Path(path).read_text(errors="replace")
            if len(text) > _MAX_FILE_CHARS:
                text = text[:_MAX_FILE_CHARS] + "\n... [truncated]"
            file_blocks.append({
                "type": "text",
                "text": f"=== {cmd_type} ===\n{text}\n",
            })
        except Exception as exc:
            logger.warning("Could not read %s for job %s: %s", path, job_id, exc)

    # Mark only the last file block as a cache breakpoint
    if file_blocks:
        file_blocks[-1]["cache_control"] = {"type": "ephemeral"}

    if not file_blocks:
        raise ValueError("No diagnostic files available for analysis")

    # Prepend Grafana metrics block if available (no cache_control — varies per analysis)
    grafana_blocks: list[dict] = []
    if grafana_metrics:
        grafana_blocks.append({"type": "text", "text": f"=== Prometheus / Grafana Metrics (last 3h) ===\n{grafana_metrics}\n"})
        logger.info("Including Grafana metrics block (%d chars) for job %s", len(grafana_metrics), job_id)
    if grafana_logs:
        grafana_blocks.append({"type": "text", "text": f"=== Grafana Pod Logs (last 1h) ===\n{grafana_logs}\n"})
        logger.info("Including Grafana logs block (%d chars) for job %s", len(grafana_logs), job_id)

    logger.info("Sending %d diagnostic files to Claude for job %s", len(file_blocks), job_id)

    response = await client.messages.create(
        model="claude-opus-4-7",
        max_tokens=8000,
        thinking={"type": "adaptive"},
        system=[
            {
                "type": "text",
                "text": _SYSTEM_PROMPT,
                "cache_control": {"type": "ephemeral"},
            }
        ],
        messages=[
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": f"Analyze these JVM diagnostics for pod in job {job_id}:"},
                    *grafana_blocks,
                    *file_blocks,
                    {"type": "text", "text": "Return your analysis as a JSON object."},
                ],
            }
        ],
    )

    # Extract text block (skip thinking blocks)
    raw = ""
    for block in response.content:
        if block.type == "text":
            raw = block.text.strip()
            break

    logger.info(
        "Claude response for job %s: %d input tokens (%d cached), %d output tokens",
        job_id,
        response.usage.input_tokens,
        getattr(response.usage, "cache_read_input_tokens", 0),
        response.usage.output_tokens,
    )

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Claude returned non-JSON response: {raw[:500]}") from exc

    return AIAnalysis(**data)


# ── Interactive chat ──────────────────────────────────────────────────────────

_CHAT_MODEL = "claude-haiku-4-5-20251001"

_CHAT_SYSTEM_PROMPT = """\
You are an expert JVM and Kubernetes performance engineer helping a user investigate a JVM \
issue interactively. You have full access to the original diagnostic files (heap dumps, thread \
dumps, JFR profiles, code cache reports, metaspace stats) and the initial AI analysis. This \
includes detailed code information from bytecode analysis, memory dumps, and runtime traces. \
Answer the user's follow-up questions based on the available evidence.

Available diagnostic commands that can be collected if the current data is insufficient:
- thread_dump: All JVM thread stack traces — useful for deadlocks, lock contention, BLOCKED threads
- heap_dump: Full heap snapshot (Eclipse MAT / histogram) — useful for memory leaks, object retention
- jfr_profile: Java Flight Recorder — CPU hotspots, allocation sites, GC pauses, lock contention
- gc_logs: GC log output — pause times, GC frequency, promotion failures
- metaspace_stats: Metaspace / class-loader details — useful for metaspace leaks
- class_histogram: Top classes by instance count and retained bytes
- nmt_stats: Native Memory Tracking — JVM internal memory breakdown
- process_status: OS-level memory (/proc/status) — RSS, VmPeak, VmSwap
- code_cache: JIT code cache usage — relevant for code cache flush issues

Instructions:
- Respond conversationally but with expert depth.
- Use markdown formatting (bold, bullet lists, code blocks) for clarity.
- If the user asks about something not present in the current data, say so clearly and suggest \
  which commands would provide the missing information.
- Do NOT invent data that is not present in the files.

Your response MUST be a single valid JSON object:
{
  "reply": "<your markdown answer>",
  "suggested_commands": ["command1", "command2"]
}
Set suggested_commands to null (not an empty list) if no additional data is needed."""


async def chat_with_context(
    job_id: str,
    user_message: str,
    local_files: dict[str, str],
    initial_analysis: dict | None,
    chat_history: list[dict],
    grafana_metrics: str | None = None,
) -> dict:
    """Answer a follow-up question about a job's diagnostic data using Claude."""
    client = _get_client()

    # Build diagnostic file blocks (same as analyze_job, reuse cache when possible)
    file_blocks: list[dict] = []
    for cmd_type in sorted(local_files):
        path = local_files[cmd_type]
        try:
            text = Path(path).read_text(errors="replace")
            if len(text) > _MAX_FILE_CHARS:
                text = text[:_MAX_FILE_CHARS] + "\n... [truncated]"
            file_blocks.append({"type": "text", "text": f"=== {cmd_type} ===\n{text}\n"})
        except Exception as exc:
            logger.warning("Chat: could not read %s for job %s: %s", path, job_id, exc)

    if file_blocks:
        file_blocks[-1]["cache_control"] = {"type": "ephemeral"}

    grafana_blocks: list[dict] = []
    if grafana_metrics:
        grafana_blocks = [{"type": "text", "text": grafana_metrics}]

    analysis_block = {
        "type": "text",
        "text": "=== INITIAL AI ANALYSIS ===\n" + json.dumps(initial_analysis, indent=2) + "\n",
        "cache_control": {"type": "ephemeral"},
    } if initial_analysis else None

    # Build multi-turn messages
    # First user turn = full context (will be cache-hit on subsequent turns)
    context_content: list[dict] = [
        {"type": "text", "text": f"Diagnostic context for job {job_id}:"},
        *grafana_blocks,
        *file_blocks,
    ]
    if analysis_block:
        context_content.append(analysis_block)
    context_content.append({
        "type": "text",
        "text": "I have loaded all the diagnostic data. Ask me your follow-up questions.",
    })

    messages: list[dict] = [
        {"role": "user", "content": context_content},
        {"role": "assistant", "content": "Understood. I have reviewed all the diagnostic files and the initial analysis. I'm ready to answer your follow-up questions about this JVM issue."},
    ]

    # Append previous conversation turns
    for turn in chat_history:
        messages.append({"role": turn["role"], "content": turn["content"]})

    # Append the current user question
    messages.append({
        "role": "user",
        "content": user_message + "\n\nRemember: respond ONLY as a JSON object with keys \"reply\" and \"suggested_commands\".",
    })

    logger.info("Chat request for job %s: %d history turns, %d files", job_id, len(chat_history) // 2, len(file_blocks))

    response = await client.messages.create(
        model=_CHAT_MODEL,
        max_tokens=4096,
        system=[{
            "type": "text",
            "text": _CHAT_SYSTEM_PROMPT,
            "cache_control": {"type": "ephemeral"},
        }],
        messages=messages,
    )

    raw = ""
    for block in response.content:
        if block.type == "text":
            raw = block.text.strip()
            break

    logger.info(
        "Chat response for job %s: %d input tokens (%d cached), %d output tokens",
        job_id,
        response.usage.input_tokens,
        getattr(response.usage, "cache_read_input_tokens", 0),
        response.usage.output_tokens,
    )

    # Strip markdown fences if model wraps the response
    if raw.startswith("```"):
        raw = raw[raw.index("\n") + 1:] if "\n" in raw else raw[3:]
        if raw.endswith("```"):
            raw = raw[:raw.rfind("```")]
        raw = raw.strip()

    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        # Fallback: treat the whole response as a plain reply
        data = {"reply": raw, "suggested_commands": None}

    return {
        "reply": data.get("reply", raw),
        "suggested_commands": data.get("suggested_commands") or None,
    }
