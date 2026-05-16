import asyncio
import json as _json
import logging
import re as _re
import shlex
import subprocess
import uuid
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

import httpx
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from .analyzer import analyze_job, chat_with_context
from .gcs_client import download_single, download_text_files, local_dir
from . import hprof_parser, mat_client, code_fixer, jfr_parser
from . import grafana_client
from .config import settings
from .models import (
    AIAnalysisStatus, AnalyzeRequest, CodeFixStatus, DownloadStatus,
    JobState, JobStatus, StatusResponse,
)
from .service_registry import delete_service, get_service, list_services, upsert_service, ServiceConfig
from .slack_client import trigger_collection

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = FastAPI(
    title="JVM Analyser",
    description=(
        "AI-powered JVM diagnostics. POST /api/analyze to start a job, "
        "GET /api/jobs/{job_id} to poll for the full result."
    ),
)

_BASE = Path(__file__).parent.parent / "frontend"
app.mount("/static", StaticFiles(directory=_BASE / "static"), name="static")
templates = Jinja2Templates(directory=_BASE / "templates")

# In-memory job store (cleared on restart — intentional for a local tool)
_jobs: dict[str, JobState] = {}


# ── HTML pages ────────────────────────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse)
async def index(request: Request) -> HTMLResponse:
    return templates.TemplateResponse("index.html", {"request": request})


@app.get("/job/{job_id}", response_class=HTMLResponse)
async def job_page(request: Request, job_id: str) -> HTMLResponse:
    if job_id not in _jobs:
        raise HTTPException(status_code=404, detail="Job not found")
    return templates.TemplateResponse("job.html", {"request": request, "job": _jobs[job_id]})


@app.get("/services", response_class=HTMLResponse)
async def services_page(request: Request) -> HTMLResponse:
    return templates.TemplateResponse("services.html", {"request": request})


# ── Core job API ──────────────────────────────────────────────────────────────

@app.post("/api/analyze")
async def analyze(req: AnalyzeRequest, background_tasks: BackgroundTasks, request: Request) -> dict:
    """
    Start a diagnostics collection job.

    Returns `{"job_id": "..."}` immediately. Poll `GET /api/jobs/{job_id}` for status.

    Set `auto_analyze=true` to automatically run AI analysis after files are downloaded —
    no need to call `POST /api/ai-analyze/{job_id}` separately.

    Set `callback_url` to receive a POST with the full result when AI analysis completes.
    """
    job_id = str(uuid.uuid4())[:8]
    job = JobState(
        job_id=job_id,
        pod=req.pod,
        cluster=f"{req.csp}/{req.cluster}",
        env=req.env,
        container=req.container,
        status=JobStatus.RUNNING,
        fetch_grafana=req.fetch_grafana,
        fetch_logs=req.fetch_logs,
        service_name=req.service_name or None,
        commands=req.commands,
        auto_analyze=True,  # always auto-analyze after collection
        callback_url=req.callback_url,
        triggered_by=req.triggered_by,
    )
    _jobs[job_id] = job
    background_tasks.add_task(_run_collection, job_id, req)
    base = str(request.base_url).rstrip("/")
    return {"job_id": job_id, "url": f"{base}/job/{job_id}"}


@app.get("/api/jobs")
async def list_jobs() -> dict:
    """Return all in-memory jobs, most recent first."""
    jobs = sorted(_jobs.values(), key=lambda j: j.started_at or "", reverse=True)
    return {
        "jobs": [
            {
                "job_id": j.job_id,
                "pod": j.pod,
                "cluster": j.cluster,
                "env": j.env,
                "status": j.status,
                "started_at": j.started_at,
                "triggered_by": j.triggered_by,
            }
            for j in jobs
        ]
    }


@app.get("/api/jobs/{job_id}")
async def get_job(job_id: str) -> dict:
    """
    Unified polling endpoint — returns the complete job state including AI analysis result
    and code fix status. Replaces the need to call /api/status, /api/ai-result, and
    /api/fix-status separately.
    """
    job = _require_job(job_id)
    return _job_to_dict(job)


@app.get("/api/status/{job_id}", response_model=StatusResponse)
async def status(job_id: str) -> StatusResponse:
    job = _require_job(job_id)
    return StatusResponse(
        job_id=job.job_id,
        pod=job.pod,
        cluster=job.cluster,
        status=job.status,
        started_at=job.started_at,
        completed_at=job.completed_at,
        gcs_paths=job.gcs_paths,
        local_files=job.local_files,
        download_status=job.download_status,
        error=job.error,
        grafana_ready=job.grafana_charts is not None,
        grafana_fetching=job.fetch_grafana and job.grafana_charts is None and job.grafana_metrics is None and job.status != JobStatus.FAILED,
        grafana_logs=job.grafana_logs,
        logs_fetching=job.fetch_logs and job.grafana_logs is None and job.status != JobStatus.FAILED,
        ai_analysis_status=job.ai_analysis_status,
        ai_analysis=job.ai_analysis,
        ai_analysis_error=job.ai_analysis_error,
        code_fix_status=job.code_fix_status,
        code_fix_pr_url=job.code_fix_pr_url,
        code_fix_error=job.code_fix_error,
        chat_history=job.chat_history,
    )


@app.get("/api/view/{job_id}/{command_type}", response_class=PlainTextResponse)
async def view_file(job_id: str, command_type: str) -> PlainTextResponse:
    job = _require_job(job_id)
    local_path = job.local_files.get(command_type)
    if not local_path:
        raise HTTPException(status_code=404, detail=f"{command_type} not downloaded yet")
    return PlainTextResponse(Path(local_path).read_text(errors="replace"))


@app.get("/api/download/{job_id}/{command_type}")
async def download_file_endpoint(job_id: str, command_type: str) -> FileResponse:
    job = _require_job(job_id)
    local_path = job.local_files.get(command_type)
    if not local_path:
        gcs_path = job.gcs_paths.get(command_type)
        if not gcs_path:
            raise HTTPException(status_code=404, detail=f"No GCS path for {command_type}")
        try:
            local_path = await download_single(job_id, command_type, gcs_path)
            job.local_files[command_type] = local_path
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"GCS download failed: {e}") from e
    return FileResponse(local_path, filename=Path(local_path).name,
                        media_type="application/octet-stream")


@app.get("/api/grafana-data/{job_id}")
async def grafana_data(job_id: str) -> dict:
    job = _require_job(job_id)
    if job.grafana_charts is None:
        raise HTTPException(status_code=404, detail="Grafana metrics not available")
    return {"charts": job.grafana_charts}


# ── AI analysis API ───────────────────────────────────────────────────────────

@app.post("/api/ai-analyze/{job_id}")
async def ai_analyze(job_id: str, background_tasks: BackgroundTasks) -> dict:
    """Kick off AI analysis manually. Use auto_analyze=true on /api/analyze to skip this."""
    job = _require_job(job_id)
    if job.download_status != DownloadStatus.READY:
        raise HTTPException(status_code=400, detail="Files not ready for analysis yet")
    if not job.local_files and not job.gcs_paths:
        raise HTTPException(status_code=400, detail="No files available to analyze")
    if job.ai_analysis_status == AIAnalysisStatus.RUNNING:
        return {"status": "already_running"}
    _start_ai_analysis(job, background_tasks)
    return {"status": "started"}


@app.get("/api/ai-result/{job_id}")
async def ai_result(job_id: str) -> dict:
    job = _require_job(job_id)
    return {
        "status": job.ai_analysis_status,
        "result": job.ai_analysis,
        "error": job.ai_analysis_error,
    }


# ── Capture API ───────────────────────────────────────────────────────────────

# Maps natural language terms → command type key
_DIAGNOSTIC_TERMS: dict[str, list[str]] = {
    "thread_dump":      ["thread dump", "thread-dump", "thread_dump", "jstack", "threads", "deadlock", "thread stack", "blocked thread"],
    "heap_dump":        ["heap dump", "heap-dump", "hprof", "memory dump", "oom dump"],
    "native_memory":    ["native memory", "nmt", "native memory tracking"],
    "metaspace":        ["metaspace", "class metadata", "permgen"],
    "class_histogram":  ["class histogram", "histogram", "object histogram"],
    "heap_info":        ["heap info", "heap usage", "heap size", "gc info", "gc log"],
    "code_cache":       ["code cache", "jit code", "compiled code"],
    "smaps_rollup":     ["smaps", "smaps rollup", "memory map", "virtual memory"],
    "native_libraries": ["native libraries", "shared libraries", "loaded libraries"],
    "jvm_flags":        ["jvm flags", "jvm options", "vm flags", "java flags", "jvm args"],
    "process_status":   ["process status", "ps aux", "process info"],
    "jfr_profile":      ["jfr", "flight recorder", "cpu profile", "profiling", "flame graph"],
}
_CAPTURE_VERBS = {
    "capture", "collect", "take", "get", "run", "gather", "generate",
    "produce", "fresh", "new", "retake", "re-capture", "recapture", "redo", "again",
}


def _detect_capture_intent(message: str, local_files: dict[str, str]) -> list[str]:
    """Return command types the user wants to capture (missing OR explicitly re-requested)."""
    msg_lower = message.lower()
    has_capture_verb = any(v in msg_lower for v in _CAPTURE_VERBS)
    needed: list[str] = []
    for cmd_type, terms in _DIAGNOSTIC_TERMS.items():
        if any(t in msg_lower for t in terms):
            if cmd_type not in local_files or has_capture_verb:
                needed.append(cmd_type)
    return needed


class CaptureRequest(BaseModel):
    commands: list[str]


@app.post("/api/capture/{job_id}")
async def capture_diagnostic(job_id: str, req: CaptureRequest) -> dict:
    """Re-capture specific diagnostics for an existing job's pod, merging results into the job."""
    job = _require_job(job_id)
    # Cluster is stored as "csp/cluster-name"
    parts = job.cluster.split("/", 1)
    csp = parts[0] if len(parts) == 2 else "gcp"
    cluster_name = parts[1] if len(parts) == 2 else job.cluster
    try:
        new_gcs_paths = await trigger_collection(
            env=job.env,
            csp=csp,
            cluster=cluster_name,
            pod=job.pod,
            container=job.container,
            commands=req.commands,
        )
        new_local_files = await download_text_files(job_id, new_gcs_paths)
        job.gcs_paths.update(new_gcs_paths)
        job.local_files.update(new_local_files)
        return {"ok": True, "captured": list(new_gcs_paths.keys())}
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Capture failed: {e}") from e


# ── Chat API ──────────────────────────────────────────────────────────────────

class ChatRequest(BaseModel):
    message: str


@app.post("/api/chat/{job_id}")
async def chat(job_id: str, req: ChatRequest) -> dict:
    """Send a follow-up message about a job's diagnostics. AI analysis must be complete."""
    job = _require_job(job_id)
    if job.ai_analysis_status != AIAnalysisStatus.READY:
        raise HTTPException(
            status_code=400,
            detail="AI analysis must be complete before starting a chat.",
        )

    # Detect if user wants to capture a missing or re-requested diagnostic.
    # If so, return early so the frontend can call /api/capture first, then resend.
    needs_capture = _detect_capture_intent(req.message, job.local_files)
    if needs_capture:
        names = ", ".join(c.replace("_", " ") for c in needs_capture)
        return {
            "reply": None,
            "needs_capture": needs_capture,
            "capture_label": names,
            "suggested_commands": None,
        }

    result = await chat_with_context(
        job_id=job.job_id,
        user_message=req.message,
        local_files=job.local_files,
        initial_analysis=job.ai_analysis,
        chat_history=job.chat_history,
        grafana_metrics=job.grafana_metrics,
    )
    job.chat_history.append({"role": "user", "content": req.message})
    job.chat_history.append({"role": "assistant", "content": result["reply"]})
    return result


@app.get("/api/chat/{job_id}")
async def get_chat(job_id: str) -> dict:
    """Return full chat history for a job."""
    job = _require_job(job_id)
    return {"history": job.chat_history}


# ── Kubernetes discovery API ──────────────────────────────────────────────────

def _run_kubectl(args: list[str], context: str | None = None) -> dict | list:
    """Run kubectl and return parsed JSON output. Raises HTTPException on failure."""
    # Validate context against known contexts to prevent injection
    if context is not None:
        known = _kubectl_context_names()
        if context not in known:
            raise HTTPException(status_code=400, detail=f"Unknown context: {context}")
    cmd = ["kubectl"]
    if context:
        cmd += ["--context", context]
    cmd += args + ["-o", "json"]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        if result.returncode != 0:
            raise HTTPException(status_code=502, detail=result.stderr.strip() or "kubectl error")
        return _json.loads(result.stdout)
    except subprocess.TimeoutExpired as e:
        raise HTTPException(status_code=504, detail="kubectl timed out") from e


def _kubectl_context_names() -> list[str]:
    """Return list of valid context names from kubeconfig."""
    result = subprocess.run(
        ["kubectl", "config", "get-contexts", "--no-headers", "-o", "name"],
        capture_output=True, text=True, timeout=10,
    )
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def _detect_csp(context: str) -> str:
    if context.startswith("gke_"):
        return "gcp"
    if context.startswith("arn:aws") or "eks" in context:
        return "aws"
    if "azure" in context or "aks" in context:
        return "azure"
    return "other"


def _friendly_cluster(context: str) -> str:
    """Extract a short readable cluster name from a context string."""
    # gke_project_region_cluster → cluster (strip leading digit-dash segment e.g. '-2')
    if context.startswith("gke_"):
        parts = context.split("_")
        name = parts[-1] if len(parts) >= 4 else context
        # Remove ordinal suffix like "-2", "-3" between service name and region
        # e.g. my-cluster-2-us-east4 → my-cluster-us-east4
        import re as _re2
        name = _re2.sub(r"-(\d+)-(us|eu|asia|me|af|au|sa|northamerica|southamerica)", r"-\2", name)
        return name
    # arn:aws:eks:region:account:cluster/name → name
    if "cluster/" in context:
        return context.split("cluster/")[-1]
    return context


# ── Kubernetes in-cluster API (used when running inside a pod, no kubectl) ───

_K8S_SA_TOKEN = "/var/run/secrets/kubernetes.io/serviceaccount/token"
_K8S_SA_CA    = "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt"
_K8S_API_HOST = "https://kubernetes.default.svc"


def _in_cluster() -> bool:
    return Path(_K8S_SA_TOKEN).exists()


async def _k8s_api(path: str) -> dict:
    """Call the Kubernetes API server using the pod's service-account token."""
    token = Path(_K8S_SA_TOKEN).read_text().strip()
    async with httpx.AsyncClient(verify=_K8S_SA_CA, timeout=10) as client:
        resp = await client.get(
            f"{_K8S_API_HOST}{path}",
            headers={"Authorization": f"Bearer {token}"},
        )
        if resp.status_code != 200:
            raise HTTPException(status_code=502, detail=f"k8s API error: {resp.text[:200]}")
        return resp.json()


@app.get("/api/k8s/clusters")
async def k8s_clusters() -> dict:
    """List selectable clusters. Uses K8S_STATIC_CLUSTERS env var when set (no kubectl needed),
    otherwise discovers from kubeconfig contexts filtered by k8s_allowed_clusters."""
    # Static mode: set K8S_STATIC_CLUSTERS="context1:name1,context2:name2" in prod secrets.
    if settings.k8s_static_clusters.strip():
        clusters = []
        for entry in settings.k8s_static_clusters.split(","):
            entry = entry.strip()
            if not entry:
                continue
            parts = entry.split(":", 1)
            ctx = parts[0].strip()
            name = parts[1].strip() if len(parts) > 1 else _friendly_cluster(ctx)
            clusters.append({"context": ctx, "name": name, "csp": _detect_csp(ctx)})
        return {"clusters": clusters}

    # Dynamic mode: discover from local kubeconfig.
    contexts = _kubectl_context_names()
    allowed = [s.strip() for s in settings.k8s_allowed_clusters.split(",") if s.strip()]
    clusters = []
    for ctx in contexts:
        if ctx == "rancher-desktop":
            continue
        name = _friendly_cluster(ctx)
        if allowed and not any(a in ctx or a in name for a in allowed):
            continue
        clusters.append({"context": ctx, "name": name, "csp": _detect_csp(ctx)})
    return {"clusters": clusters}


@app.get("/api/k8s/namespaces")
async def k8s_namespaces(context: str) -> dict:
    """List namespaces — uses in-cluster API when running inside a pod, else kubectl."""
    if _in_cluster():
        data = await _k8s_api("/api/v1/namespaces")
    else:
        data = _run_kubectl(["get", "namespaces"], context=context)
    names = [item["metadata"]["name"] for item in data.get("items", [])]
    return {"namespaces": sorted(names)}


@app.get("/api/k8s/pods")
async def k8s_pods(context: str, namespace: str = "") -> dict:
    """List pods — uses in-cluster API when running inside a pod, else kubectl."""
    if _in_cluster():
        path = f"/api/v1/namespaces/{namespace}/pods" if namespace else "/api/v1/pods"
        data = await _k8s_api(path)
    else:
        ns_args = ["-n", namespace] if namespace else ["--all-namespaces"]
        data = _run_kubectl(["get", "pods"] + ns_args, context=context)
    pods = []
    for item in data.get("items", []):
        meta = item.get("metadata", {})
        spec = item.get("spec", {})
        status = item.get("status", {})
        containers = [c["name"] for c in spec.get("containers", [])]
        pods.append({
            "name": meta.get("name", ""),
            "namespace": meta.get("namespace", namespace),
            "phase": status.get("phase", ""),
            "containers": containers,
        })
    return {"pods": pods}


# ── Service registry API ──────────────────────────────────────────────────────

@app.get("/api/services")
async def get_services() -> dict:
    return {"services": [s.model_dump() for s in list_services()]}


@app.post("/api/services")
async def create_service(svc: ServiceConfig) -> dict:
    upsert_service(svc)
    return {"ok": True}


@app.delete("/api/services/{name}")
async def remove_service(name: str) -> dict:
    if not delete_service(name):
        raise HTTPException(status_code=404, detail="Service not found")
    return {"ok": True}


# ── Code fix API ──────────────────────────────────────────────────────────────

@app.post("/api/fix-code/{job_id}")
async def fix_code(job_id: str, background_tasks: BackgroundTasks) -> dict:
    job = _require_job(job_id)
    if job.ai_analysis_status != AIAnalysisStatus.READY or not job.ai_analysis:
        raise HTTPException(status_code=400, detail="AI analysis not complete yet")
    if not job.service_name:
        raise HTTPException(status_code=400, detail="No service linked to this job")
    svc = get_service(job.service_name)
    if not svc:
        raise HTTPException(status_code=404, detail=f"Service '{job.service_name}' not registered")
    if job.code_fix_status == CodeFixStatus.RUNNING:
        return {"status": "already_running"}
    job.code_fix_status = CodeFixStatus.RUNNING
    job.code_fix_pr_url = None
    job.code_fix_error = None
    background_tasks.add_task(_run_code_fix, job_id, svc.repo_paths, svc.source_branch)
    return {"status": "started"}


@app.get("/api/fix-status/{job_id}")
async def fix_status(job_id: str) -> dict:
    job = _require_job(job_id)
    return {
        "status": job.code_fix_status,
        "pr_url": job.code_fix_pr_url,
        "error": job.code_fix_error,
    }


# ── Background tasks ──────────────────────────────────────────────────────────

async def _run_collection(job_id: str, req: AnalyzeRequest) -> None:
    job = _jobs[job_id]
    try:
        if req.commands:
            gcs_paths = await trigger_collection(
                env=req.env,
                csp=req.csp,
                cluster=req.cluster,
                pod=req.pod,
                container=req.container,
                commands=req.commands,
            )
            job.gcs_paths = gcs_paths
        else:
            job.gcs_paths = {}

        job.status = JobStatus.COMPLETED
        job.completed_at = datetime.now(timezone.utc)
        logger.info("Job %s collected %d files — starting GCS download", job_id, len(job.gcs_paths))

        parallel: list = [_download_files(job_id)]
        if req.fetch_grafana:
            full_cluster = f"{req.csp}/{req.cluster}"
            parallel.append(_fetch_grafana(job_id, req.pod, full_cluster, req.service_name, fetch_metrics=True, fetch_logs=False))
        if req.fetch_logs:
            full_cluster = f"{req.csp}/{req.cluster}"
            parallel.append(_fetch_grafana(job_id, req.pod, full_cluster, req.service_name, fetch_metrics=False, fetch_logs=True))
        await asyncio.gather(*parallel)

        # Auto-chain AI analysis if requested
        if req.auto_analyze and job.download_status == DownloadStatus.READY:
            await _run_ai_analysis(job_id)
            if req.callback_url and job.ai_analysis_status == AIAnalysisStatus.READY:
                await _fire_callback(job)

    except Exception as e:
        job.status = JobStatus.FAILED
        job.error = str(e)
        job.completed_at = datetime.now(timezone.utc)
        logger.error("Job %s failed: %s", job_id, e)


async def _download_files(job_id: str) -> None:
    job = _jobs[job_id]
    job.download_status = DownloadStatus.DOWNLOADING
    try:
        local_files = await download_text_files(job_id, job.gcs_paths)
        job.local_files = local_files
        job.download_status = DownloadStatus.READY
        expected = sum(1 for k in job.gcs_paths if k not in {"heap_dump", "jfr_profile"})
        logger.info(
            "Job %s downloaded %d/%d text files (binaries fetched on demand)",
            job_id, len(local_files), expected,
        )
        if not local_files and expected > 0:
            logger.warning(
                "Job %s — all %d text downloads failed; analysis will rely on binaries only",
                job_id, expected,
            )
    except Exception as e:
        job.download_status = DownloadStatus.FAILED
        logger.error("Job %s GCS download failed: %s", job_id, e)


_GRAFANA_TIMEOUT_SECONDS = 60  # max time to wait for Grafana/Loki before proceeding with what we have


async def _fetch_grafana(job_id: str, pod: str, cluster: str, service_name: str | None = None,
                        fetch_metrics: bool = True, fetch_logs: bool = True) -> None:
    job = _jobs[job_id]
    try:
        log_service_name = ""
        if fetch_logs and service_name:
            svc = get_service(service_name)
            log_service_name = svc.log_service_name if svc else ""
            logger.info("Job %s — looking up log_service_name for %s: %s", job_id, service_name, log_service_name)

        try:
            result = await asyncio.wait_for(
                grafana_client.fetch_all(pod=pod, cluster=cluster,
                                         log_service_name=log_service_name if fetch_logs else ""),
                timeout=_GRAFANA_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            logger.warning(
                "Job %s — Grafana fetch timed out after %ds — proceeding with whatever was collected",
                job_id, _GRAFANA_TIMEOUT_SECONDS,
            )
            # Unblock spinners; analysis will run with whatever files are already downloaded
            if fetch_metrics and job.grafana_charts is None:
                job.grafana_charts = []
            if fetch_logs and job.grafana_logs is None:
                job.grafana_logs = ""
            return

        if fetch_metrics:
            job.grafana_metrics = result.text or None
            job.grafana_charts = [asdict(c) for c in result.charts] if result.charts else None
            logger.info("Job %s — Grafana metrics fetched (%d charts)", job_id, len(result.charts or []))

        if fetch_logs:
            if result.logs:
                job.grafana_logs = result.logs
                logs_file = local_dir(job_id) / "pod_logs.txt"
                logs_file.write_text(result.logs)
                job.local_files["pod_logs"] = str(logs_file)
                logger.info("Job %s — stored %d chars of pod logs", job_id, len(result.logs))
            else:
                job.grafana_logs = ""  # empty string = fetched but no results (not None = still fetching)
                logger.info("Job %s — logs requested but none returned from Loki", job_id)
    except Exception as e:
        logger.warning("Job %s — Grafana fetch failed (non-fatal): %s", job_id, e)
        # Unblock the fetching spinners so the UI doesn't hang forever
        if fetch_metrics and job.grafana_charts is None:
            job.grafana_charts = []
        if fetch_logs and job.grafana_logs is None:
            job.grafana_logs = ""


async def _run_ai_analysis(job_id: str) -> None:
    job = _jobs[job_id]
    try:
        files_for_analysis = dict(job.local_files)

        # Heap dump — download + MAT/histogram parse
        heap_gcs = job.gcs_paths.get("heap_dump")
        if heap_gcs and "heap_dump_analysis" not in files_for_analysis:
            job.ai_analysis_status = AIAnalysisStatus.PARSING_HEAP
            try:
                hprof_path = await download_single(job_id, "heap_dump", heap_gcs)
                heap_text: str | None = None
                if mat_client.is_configured():
                    heap_text = await mat_client.analyze(hprof_path)
                if not heap_text:
                    heap_text = await asyncio.to_thread(hprof_parser.parse, hprof_path)
                if heap_text:
                    out_file = local_dir(job_id) / "heap_dump_analysis.txt"
                    out_file.write_text(heap_text)
                    files_for_analysis["heap_dump_analysis"] = str(out_file)
                    job.local_files["heap_dump_analysis"] = str(out_file)
                    logger.info("Job %s — heap analysis: %d chars", job_id, len(heap_text))
            except Exception as exc:
                logger.warning("Job %s — heap dump analysis failed (non-fatal): %s", job_id, exc)

        # JFR profile — download + parse
        jfr_gcs = job.gcs_paths.get("jfr_profile")
        if jfr_gcs and "jfr_profile_analysis" not in files_for_analysis:
            try:
                jfr_path = await download_single(job_id, "jfr_profile", jfr_gcs)
                jfr_text = await jfr_parser.parse(jfr_path)
                if jfr_text:
                    jfr_file = local_dir(job_id) / "jfr_profile_analysis.txt"
                    jfr_file.write_text(jfr_text)
                    files_for_analysis["jfr_profile_analysis"] = str(jfr_file)
                    job.local_files["jfr_profile_analysis"] = str(jfr_file)
                    logger.info("Job %s — JFR analysis: %d chars", job_id, len(jfr_text))
            except Exception as exc:
                logger.warning("Job %s — JFR parse failed (non-fatal): %s", job_id, exc)

        # Source files from linked service
        if job.service_name:
            svc = get_service(job.service_name)
            if svc and svc.repo_paths:
                try:
                    file_pairs = await asyncio.to_thread(
                        code_fixer.select_files, svc.repo_paths, job.ai_analysis or {}, svc.source_branch
                    )
                    for src_path, content in file_pairs:
                        dest = local_dir(job_id) / f"src_{src_path.name}"
                        dest.write_text(content)
                        files_for_analysis[f"source_{src_path.name}"] = str(dest)
                    logger.info("Job %s — %d source files from %s",
                                job_id, len(file_pairs), job.service_name)
                except Exception as exc:
                    logger.warning("Job %s — source file inclusion failed (non-fatal): %s", job_id, exc)

        job.ai_analysis_status = AIAnalysisStatus.RUNNING
        result = await analyze_job(job_id, files_for_analysis, grafana_metrics=job.grafana_metrics, grafana_logs=job.grafana_logs or None)
        job.ai_analysis = result.model_dump()
        job.ai_analysis_status = AIAnalysisStatus.READY
        logger.info("AI analysis complete for job %s", job_id)
    except Exception as e:
        job.ai_analysis_status = AIAnalysisStatus.FAILED
        job.ai_analysis_error = str(e)
        logger.error("AI analysis failed for job %s: %s", job_id, e)


async def _run_code_fix(job_id: str, repo_paths: list[str], source_branch: str = "") -> None:
    job = _jobs[job_id]
    try:
        fix = await code_fixer.generate_fixes(job_id, repo_paths, job.ai_analysis, source_branch=source_branch)
        if fix.get("no_fix_needed"):
            job.code_fix_status = CodeFixStatus.NO_FIX
            job.code_fix_error = fix.get("reason", "No code changes required.")
            logger.info("Code fix: no fix needed for job %s — %s", job_id, job.code_fix_error)
            return
        pr_url = await asyncio.to_thread(code_fixer.apply_and_raise_pr, repo_paths[0], fix)
        job.code_fix_pr_url = pr_url
        job.code_fix_status = CodeFixStatus.DONE
        logger.info("Code fix PR raised for job %s: %s", job_id, pr_url)
    except Exception as e:
        job.code_fix_status = CodeFixStatus.FAILED
        job.code_fix_error = str(e)
        logger.error("Code fix failed for job %s: %s", job_id, e)


async def _fire_callback(job: JobState) -> None:
    """POST the full job result to the caller-supplied callback URL."""
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            await client.post(job.callback_url, json=_job_to_dict(job))
        logger.info("Callback fired for job %s → %s", job.job_id, job.callback_url)
    except Exception as e:
        logger.warning("Callback failed for job %s: %s", job.job_id, e)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _job_to_dict(job: JobState) -> dict:
    return {
        "job_id": job.job_id,
        "pod": job.pod,
        "cluster": job.cluster,
        "env": job.env,
        "status": job.status,
        "started_at": job.started_at.isoformat(),
        "completed_at": job.completed_at.isoformat() if job.completed_at else None,
        "gcs_paths": job.gcs_paths,
        "download_status": job.download_status,
        "error": job.error,
        "ai_analysis_status": job.ai_analysis_status,
        "ai_analysis": job.ai_analysis,
        "ai_analysis_error": job.ai_analysis_error,
        "code_fix_status": job.code_fix_status,
        "code_fix_pr_url": job.code_fix_pr_url,
        "code_fix_error": job.code_fix_error,
        "chat_history": job.chat_history,
    }


def _start_ai_analysis(job: JobState, background_tasks: BackgroundTasks) -> None:
    job.ai_analysis_status = AIAnalysisStatus.RUNNING
    job.ai_analysis = None
    job.ai_analysis_error = None
    background_tasks.add_task(_run_ai_analysis, job.job_id)


def _require_job(job_id: str) -> JobState:
    job = _jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return job


# ── Entry point ───────────────────────────────────────────────────────────────

def main() -> None:
    import uvicorn
    uvicorn.run("backend.main:app", host="0.0.0.0", port=8080, reload=True)
