from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    slack_bot_url: str = "http://localhost:3000"
    slack_bot_user_id: str = "dashboard-user"
    slack_bot_user_name: str = "dashboard"
    slack_bot_channel_name: str = ""
    trigger_timeout_seconds: int = 1200
    anthropic_api_key: str = ""
    grafana_url: str = ""
    grafana_api_key: str = ""
    grafana_datasource_uid: str = ""
    grafana_loki_uid: str = ""  # Loki datasource UID, e.g. "grafanacloud-logs"
    gcs_sa_key_path: str = ""  # path to GCP service account JSON key file
    mat_executable: str = "/Applications/MemoryAnalyzer.app/Contents/MacOS/MemoryAnalyzer"
    mat_heap_mb: int = 4096  # -Xmx for MAT itself when parsing large heap dumps

    # GitHub — used by code_fixer to push branches and create PRs
    github_token: str = ""           # Personal Access Token (Contents + PR write)
    github_base_branch: str = "main"  # branch to target for PRs

    # Kubernetes — comma-separated substrings; only contexts containing any of these are shown.
    # Leave empty to show all contexts (except rancher-desktop).
    k8s_allowed_clusters: str = "supporting-services"

    # Static cluster list for environments without kubeconfig (e.g. prod pods).
    # Format: "context1:friendly-name1,context2:friendly-name2"
    # When set, the /api/k8s/clusters endpoint uses this instead of kubectl.
    k8s_static_clusters: str = ""


settings = Settings()
