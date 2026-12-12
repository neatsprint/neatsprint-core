from neatsprint_lib.settings import ServiceSettings


class Settings(ServiceSettings):
    service_name: str = "core"
    api_prefix: str = "core"
    bootstrap_token: str | None = None
    service_token: str | None = None
    outbox_enabled: bool = True
    outbox_stream: str = "neatsprint.events"

    # Tenant lifecycle (docs/TENANT_LIFECYCLE.md). The archive is encrypted with
    # BACKUP_PASSPHRASE; without one, backups refuse to run rather than write plaintext PII.
    backup_dir: str = "/var/lib/neatsprint/backups"
    backup_passphrase: str | None = None
    backup_http_timeout_seconds: int = 120
    iam_internal_url: str = "http://neatsprint-iam:8000"
    team_internal_url: str = "http://neatsprint-team:8000"
    task_internal_url: str = "http://neatsprint-task:8000"
    chat_internal_url: str = "http://neatsprint-chat:8000"
    worklog_internal_url: str = "http://neatsprint-worklog:8000"
    monitoring_internal_url: str = "http://neatsprint-monitoring:8000"
    ai_internal_url: str = "http://neatsprint-ai:8000"
    reports_internal_url: str = "http://neatsprint-reports:8000"


settings = Settings()
