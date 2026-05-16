from __future__ import annotations

from datetime import datetime, timezone
from enum import StrEnum

from pydantic import BaseModel, Field


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class JobStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class AnalyzeRequest(BaseModel):
    env: str          # staging | prod | dev
    csp: str          # gcp | aws | azure
    cluster: str
    pod: str
    container: str | None = None
    fetch_grafana: bool = False
    fetch_logs: bool = False            # fetch logs from Grafana for last 1h
    service_name: str | None = None
    commands: list[str] | None = None  # None or empty = none; list = specific commands e.g. ["heap_dump","jfr_profile"]
    auto_analyze: bool = False          # automatically run AI analysis after download completes
    callback_url: str | None = None    # POST full result here when analysis is done
    triggered_by: str = "ui"           # "ui" | "watcher" | any custom source


class DownloadStatus(StrEnum):
    PENDING = "pending"
    DOWNLOADING = "downloading"
    READY = "ready"
    FAILED = "failed"


class AIAnalysisStatus(StrEnum):
    IDLE = "idle"
    PARSING_HEAP = "parsing_heap"
    RUNNING = "running"
    READY = "ready"
    FAILED = "failed"


class CodeFixStatus(StrEnum):
    IDLE = "idle"
    RUNNING = "running"
    DONE = "done"
    NO_FIX = "no_fix"
    FAILED = "failed"


class JobState(BaseModel):
    job_id: str
    pod: str
    cluster: str
    env: str
    container: str | None = None
    status: JobStatus = JobStatus.PENDING
    started_at: datetime = Field(default_factory=_utcnow)
    completed_at: datetime | None = None
    gcs_paths: dict[str, str] = Field(default_factory=dict)
    local_files: dict[str, str] = Field(default_factory=dict)
    download_status: DownloadStatus = DownloadStatus.PENDING
    error: str | None = None
    fetch_grafana: bool = False
    grafana_metrics: str | None = None
    grafana_charts: list | None = None
    fetch_logs: bool = False
    grafana_logs: str | None = None
    commands: list[str] | None = None
    auto_analyze: bool = False
    callback_url: str | None = None
    ai_analysis_status: AIAnalysisStatus = AIAnalysisStatus.IDLE
    ai_analysis: dict | None = None
    ai_analysis_error: str | None = None
    service_name: str | None = None
    code_fix_status: CodeFixStatus = CodeFixStatus.IDLE
    code_fix_pr_url: str | None = None
    code_fix_error: str | None = None
    chat_history: list[dict] = Field(default_factory=list)
    triggered_by: str = "ui"           # "ui" | "watcher"


class StatusResponse(BaseModel):
    job_id: str
    pod: str
    cluster: str
    status: JobStatus
    started_at: datetime
    completed_at: datetime | None
    gcs_paths: dict[str, str]
    local_files: dict[str, str]
    download_status: DownloadStatus
    error: str | None
    grafana_ready: bool
    grafana_fetching: bool
    grafana_logs: str | None
    logs_fetching: bool
    ai_analysis_status: AIAnalysisStatus
    ai_analysis: dict | None
    ai_analysis_error: str | None
    # Code fix state included here so callers don't need a second poll endpoint
    code_fix_status: CodeFixStatus
    code_fix_pr_url: str | None
    code_fix_error: str | None
    chat_history: list[dict] = Field(default_factory=list)
