"""Run Eclipse MAT headlessly on a downloaded hprof and return text reports for Claude."""

import asyncio
import logging
import re
import zipfile
from pathlib import Path

from .config import settings

logger = logging.getLogger(__name__)

_REPORTS = [
    "org.eclipse.mat.api:suspects",
    "org.eclipse.mat.api:overview",
    "org.eclipse.mat.api:top_components",
]

_MAX_REPORT_CHARS = 80_000  # per report, to stay within Claude's context


def is_configured() -> bool:
    return Path(settings.mat_executable).exists()


async def analyze(hprof_path: str) -> str | None:
    """
    Run MAT headlessly on hprof_path, extract text from the generated reports,
    and return a single combined string for Claude. Returns None if MAT is not
    available or analysis fails.
    """
    if not is_configured():
        logger.info("MAT not configured, skipping heap analysis")
        return None

    hprof = Path(hprof_path)
    if not hprof.exists():
        logger.warning("hprof not found: %s", hprof_path)
        return None

    cmd = [
        settings.mat_executable,
        "-consolelog",
        "-application", "org.eclipse.mat.api.parse",
        str(hprof),
        *_REPORTS,
        "-vmargs", f"-Xmx{settings.mat_heap_mb}m",
    ]

    logger.info("Running MAT on %s", hprof.name)
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=1800)  # 30 min max
        log_tail = (stdout or b"").decode("utf-8", errors="replace")[-2000:]
        logger.info("MAT exit %d. Last output:\n%s", proc.returncode, log_tail)
    except asyncio.TimeoutError:
        logger.error("MAT timed out after 30 minutes on %s", hprof.name)
        proc.kill()
        return None
    except Exception as exc:
        logger.error("MAT subprocess error: %s", exc)
        return None

    # MAT writes ZIPs next to the hprof file, e.g. heap_dump_Leak_Suspects.zip
    report_texts: list[str] = []
    for zip_path in sorted(hprof.parent.glob(f"{hprof.stem}_*.zip")):
        text = _extract_zip_text(zip_path)
        if text:
            report_texts.append(text)
            logger.info("Extracted %d chars from %s", len(text), zip_path.name)

    if not report_texts:
        logger.warning("MAT produced no report ZIPs for %s", hprof.name)
        return None

    return "\n\n".join(report_texts)


def _extract_zip_text(zip_path: Path) -> str:
    """Extract and clean text content from a MAT report ZIP."""
    lines: list[str] = []
    try:
        with zipfile.ZipFile(zip_path) as zf:
            for name in sorted(zf.namelist()):
                if not (name.endswith(".txt") or name.endswith(".html")):
                    continue
                raw = zf.read(name).decode("utf-8", errors="replace")
                cleaned = _strip_html(raw) if name.endswith(".html") else raw
                cleaned = cleaned.strip()
                if cleaned:
                    lines.append(f"--- {zip_path.stem} / {Path(name).name} ---")
                    lines.append(cleaned[:_MAX_REPORT_CHARS])
                    if len(cleaned) > _MAX_REPORT_CHARS:
                        lines.append("... [truncated]")
    except Exception as exc:
        logger.warning("Failed to read %s: %s", zip_path.name, exc)

    return "\n".join(lines)


def _strip_html(html: str) -> str:
    """Very simple HTML tag stripper — good enough for MAT reports."""
    text = re.sub(r"<[^>]+>", " ", html)
    text = re.sub(r"&nbsp;", " ", text)
    text = re.sub(r"&lt;", "<", text)
    text = re.sub(r"&gt;", ">", text)
    text = re.sub(r"&amp;", "&", text)
    text = re.sub(r" {2,}", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text
