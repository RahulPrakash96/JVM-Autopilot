from pydantic import BaseModel
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # In-cluster Prometheus (JVM metrics — tier 2)
    prometheus_url: str = "http://prometheus-server.prometheus-monitoring:80"

    # Central JVM Analyser API
    jvm_analyser_url: str = "http://jvm-analyser.tools:8080"

    # Anthropic — Haiku only
    anthropic_api_key: str = ""

    # How often to reload watch_targets.json and re-check which services are due (seconds)
    loop_tick_seconds: int = 30

    # When True: log what would be triggered but skip the actual HTTP call to JVM Analyser
    dry_run: bool = False


class WatchTarget(BaseModel):
    service: str
    namespace: str
    pod_prefix: str
    env: str
    cluster: str
    interval_minutes: int = 3
    cooldown_minutes: int = 30

    # ── Startup / restart grace periods ──────────────────────────────────────
    startup_grace_minutes: float = 1.0  # skip pods younger than this (JVM warmup noise)
    restart_grace_minutes: float = 1.0  # skip pods that restarted within this window

    # ── Hard thresholds — ANY crossing immediately triggers diagnostics ────────
    memory_threshold_pct: float = 80.0    # container memory % of limit
    heap_threshold_pct: float   = 80.0    # JVM heap % of max
    thread_threshold: int       = 200     # live thread count (absolute)
    gc_rate_threshold: float    = 0.1     # GC pause seconds per second
    nonheap_growth_mb: float    = 50.0    # nonheap growth over 60-min window (MB)

    # ── Re-trigger sensitivity — worsening since last trigger ─────────────────
    retrigger_heap_growth_pp: float    = 10.0   # heap grew this many pp since last trigger
    retrigger_thread_growth: int       = 50     # thread count grew this much since last trigger
    retrigger_gc_rate_growth: float    = 0.05   # GC rate grew this much since last trigger

    # ── Legacy ────────────────────────────────────────────────────────────────
    memory_growth_pp: float = 15.0    # kept for backward compat


settings = Settings()
