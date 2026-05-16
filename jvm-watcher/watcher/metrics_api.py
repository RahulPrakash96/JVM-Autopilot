"""
Tier-1 memory check via Kubernetes Metrics API.

Queries are scoped to a specific namespace + pod prefix — never cluster-wide.
Two API calls per service check:
  1. /api/v1/namespaces/{ns}/pods          → memory limits + pod age + restart count
  2. /apis/metrics.k8s.io/.../pods         → current memory usage per pod
"""

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import httpx

logger = logging.getLogger(__name__)

_TOKEN_PATH = Path("/var/run/secrets/kubernetes.io/serviceaccount/token")
_CA_PATH    = Path("/var/run/secrets/kubernetes.io/serviceaccount/ca.crt")
_K8S_HOST   = "https://kubernetes.default.svc"


@dataclass
class PodContext:
    age_minutes: float      # how long the pod has been Running
    restart_count: int      # total container restarts
    last_restart_minutes: float | None  # minutes since most recent restart (None if never restarted)


def _parse_quantity(q: str) -> int:
    """Parse a Kubernetes memory quantity string to bytes."""
    suffixes = {
        "Ki": 1024, "Mi": 1024**2, "Gi": 1024**3, "Ti": 1024**4,
        "K":  1000, "M":  1000**2, "G":  1000**3, "T":  1000**4,
    }
    for suffix, mult in suffixes.items():
        if q.endswith(suffix):
            return int(q[:-len(suffix)]) * mult
    return int(q)


def _make_client() -> httpx.AsyncClient:
    """Build an httpx client authenticated for in-cluster K8s API access."""
    token = _TOKEN_PATH.read_text().strip() if _TOKEN_PATH.exists() else ""
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    verify  = str(_CA_PATH) if _CA_PATH.exists() else False
    return httpx.AsyncClient(base_url=_K8S_HOST, headers=headers, verify=verify, timeout=10)


async def get_pod_memory_pct(namespace: str, pod_prefix: str) -> dict[str, float]:
    """
    Return {pod_name: memory_pct} for pods matching pod_prefix in namespace.

    memory_pct = current_usage / memory_limit * 100.
    Pods with no limit set are excluded (can't compute %).
    """
    async with _make_client() as client:
        limits, pod_contexts = await _fetch_pod_specs(client, namespace, pod_prefix)
        usage    = await _fetch_usage(client, namespace, pod_prefix)

    if not limits or not usage:
        return {}

    result: dict[str, float] = {}
    for pod, used_bytes in usage.items():
        limit = limits.get(pod)
        if not limit:
            logger.debug("Pod %s has no memory limit set — skipping", pod)
            continue
        result[pod] = round(used_bytes / limit * 100, 1)

    logger.info(
        "Memory check  namespace=%s  prefix=%s  → %s",
        namespace, pod_prefix,
        {p: f"{v}%" for p, v in result.items()},
    )
    return result


async def get_pod_contexts(namespace: str, pod_prefix: str) -> dict[str, PodContext]:
    """Return {pod_name: PodContext} with age and restart info."""
    async with _make_client() as client:
        _, contexts = await _fetch_pod_specs(client, namespace, pod_prefix)
    return contexts


async def _fetch_pod_specs(
    client: httpx.AsyncClient,
    namespace: str,
    pod_prefix: str,
) -> tuple[dict[str, int], dict[str, PodContext]]:
    """Fetch memory limits AND pod context (age, restarts) in a single API call."""
    url = f"/api/v1/namespaces/{namespace}/pods"
    try:
        resp = await client.get(url)
        resp.raise_for_status()
    except Exception as exc:
        logger.warning("Failed to fetch pod specs (ns=%s): %s", namespace, exc)
        return {}, {}

    limits: dict[str, int] = {}
    contexts: dict[str, PodContext] = {}
    now = datetime.now(timezone.utc)

    for pod in resp.json().get("items", []):
        name = pod["metadata"]["name"]
        if not name.startswith(pod_prefix):
            continue

        # Memory limit (first container)
        for container in pod["spec"].get("containers", []):
            raw = container.get("resources", {}).get("limits", {}).get("memory")
            if raw:
                limits[name] = _parse_quantity(raw)
                break

        # Pod age from startTime
        start_str = pod["status"].get("startTime")
        age_minutes = 0.0
        if start_str:
            try:
                start_dt = datetime.fromisoformat(start_str.replace("Z", "+00:00"))
                age_minutes = (now - start_dt).total_seconds() / 60
            except Exception:
                pass

        # Restart count + last restart time from containerStatuses
        restart_count = 0
        last_restart_minutes: float | None = None
        for cs in pod["status"].get("containerStatuses", []):
            restart_count += cs.get("restartCount", 0)
            last_state = cs.get("lastState", {}).get("terminated", {})
            finished_at = last_state.get("finishedAt")
            if finished_at:
                try:
                    finished_dt = datetime.fromisoformat(finished_at.replace("Z", "+00:00"))
                    mins = (now - finished_dt).total_seconds() / 60
                    if last_restart_minutes is None or mins < last_restart_minutes:
                        last_restart_minutes = mins
                except Exception:
                    pass

        contexts[name] = PodContext(
            age_minutes=round(age_minutes, 1),
            restart_count=restart_count,
            last_restart_minutes=round(last_restart_minutes, 1) if last_restart_minutes is not None else None,
        )

    logger.debug("Pod specs  ns=%s  prefix=%s  → %s pods", namespace, pod_prefix, len(limits))
    return limits, contexts


async def _fetch_usage(
    client: httpx.AsyncClient,
    namespace: str,
    pod_prefix: str,
) -> dict[str, int]:
    """Fetch current memory usage for pods matching pod_prefix in namespace."""
    url = f"/apis/metrics.k8s.io/v1beta1/namespaces/{namespace}/pods"
    try:
        resp = await client.get(url)
        resp.raise_for_status()
    except Exception as exc:
        logger.warning("Failed to fetch pod metrics (ns=%s): %s", namespace, exc)
        return {}

    usage: dict[str, int] = {}
    for item in resp.json().get("items", []):
        name = item["metadata"]["name"]
        if not name.startswith(pod_prefix):
            continue
        total = sum(
            _parse_quantity(c["usage"]["memory"])
            for c in item.get("containers", [])
            if c.get("usage", {}).get("memory")
        )
        if total:
            usage[name] = total

    logger.debug("Memory usage   ns=%s  prefix=%s  → %s pods", namespace, pod_prefix, len(usage))
    return usage
