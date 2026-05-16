"""Persistent registry of services and their local repo paths."""

import json
import logging
from pathlib import Path
from pydantic import BaseModel

logger = logging.getLogger(__name__)

_REGISTRY_FILE = Path(__file__).parent.parent / "services.json"


class WatchConfig(BaseModel):
    enabled: bool = False
    env: str = "staging"
    cluster: str = ""           # e.g. "gcp/my-cluster"
    namespace: str = "default"
    pod_prefix: str = ""        # if empty, defaults to service name at runtime
    interval_minutes: int = 5
    cooldown_minutes: int = 30


class ServiceConfig(BaseModel):
    name: str
    repo_paths: list[str]         # one or more local repo paths
    description: str = ""
    log_service_name: str = ""    # Loki/Prometheus service_name label, e.g. "my-service"
    source_branch: str = ""       # branch to read source code from (default: repo's default branch)
    watch: WatchConfig | None = None


def _load() -> dict[str, ServiceConfig]:
    if not _REGISTRY_FILE.exists():
        return {}
    try:
        raw = json.loads(_REGISTRY_FILE.read_text())
        return {s["name"]: ServiceConfig(**s) for s in raw.get("services", [])}
    except Exception as exc:
        logger.warning("Could not load services.json: %s", exc)
        return {}


def _save(services: dict[str, ServiceConfig]) -> None:
    data = {"services": [s.model_dump() for s in services.values()]}
    _REGISTRY_FILE.write_text(json.dumps(data, indent=2))


def list_services() -> list[ServiceConfig]:
    return list(_load().values())


def get_service(name: str) -> ServiceConfig | None:
    return _load().get(name)


def upsert_service(svc: ServiceConfig) -> None:
    services = _load()
    services[svc.name] = svc
    _save(services)


def delete_service(name: str) -> bool:
    services = _load()
    if name not in services:
        return False
    del services[name]
    _save(services)
    return True
