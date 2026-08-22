"""Runtime configuration - env-driven, per stolution 12-factor.

All secrets are injected as env vars by entrypoint.sh, which fetches them
from Vault at container start (per all-credentials-in-vault hard rule).
Nothing sensitive is hardcoded here - only defaults for non-secret wiring
that reuses already-deployed stolution infrastructure (reuse doctrine).
"""
from __future__ import annotations

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SELFHEAL_", env_file=".env", extra="ignore")

    # --- Reused stolution infra (per stolution-reuse-doctrine; nothing rebuilt) ---
    prometheus_url: str = "http://stolution-prometheus:9090"
    machine_scanner_url: str = "http://caia-machine-scanner:9110"
    alertmanager_url: str = "http://stolution-alertmanager:9093"
    kafka_bootstrap: str = "stolution-kafka:9092"
    kafka_topic: str = "caia.selfheal.events"
    vault_addr: str = "http://stolution-vault:8200"
    pgbouncer_dsn: str = "postgresql://stolution:{password}@stolution-pgbouncer:5432/pgbouncer"
    postgres_dsn: str = "postgresql://stolution:{password}@host.docker.internal:5432/stolution"

    # --- Secrets, injected by entrypoint.sh from Vault (never hardcoded) ---
    db_password: str = ""
    discord_webhook_url: str = ""  # secret/stolution/prod/webhooks/factory-alerts
    openrouter_api_key: str = ""   # secret/stolution/prod/openrouter (for /diagnose-novel-failure only)
    github_token: str = ""         # secret/stolution/prod/github-admin (runner status polling)
    manual_fire_token: str = ""    # bearer token guarding /manual-fire

    # --- GitHub ---
    github_org: str = "thivaan"
    github_runner_repo: str = "stolution"

    # --- Kubernetes (kubeconfig mounted read-only into the container) ---
    kubeconfig_path: str = "/root/.kube/config"
    planner_ingress_namespace: str = "stolution-orchestrator"
    planner_ingress_label: str = "app=planner-ingress"

    # --- Docker (socket mounted read-write for restart actions only) ---
    docker_sock: str = "/var/run/docker.sock"

    # --- Cloudflare Access probe target for the cf-access-token-expired pattern ---
    cf_access_probe_url: str = "https://ssh.stolution.com/cdn-cgi/access/get-identity"

    # --- caia-slice bridge pause sentinel (matches existing /tmp kill-switch convention) ---
    caia_slice_bridge_pause_file: str = "/tmp/caia-slice-bridge.paused"
    caia_slice_container: str = "stolution-caia-slice"

    # --- Kill switch (per factory-v2-policies) ---
    kill_switch_file: str = "/tmp/autofactory.paused"

    # --- STOL-6987: durable Postgres-backed kill switch (replaces the file
    # marker above, which lived in the container's own ephemeral /tmp and was
    # wiped on every recreate/rebuild). self-healer is the single source of
    # truth service; other consumers read it over HTTP (see caia_safety.KillSwitch).
    safety_pg_dsn: str = "postgresql://stolution:{password}@host.docker.internal:5432/orch"
    safety_redis_url: str = "redis://stolution-redis:6379/13"
    safety_redis_password: str = ""  # secret/stolution/prod/cache, injected by entrypoint.sh
    safety_cache_ttl_seconds: int = 5

    # --- Cooldown / escalation ---
    default_cooldown_seconds: int = 900          # 15 min - don't re-fix same pattern
    escalation_window_seconds: int = 3600         # 1 hr
    escalation_fire_threshold: int = 3            # 3x in window -> disable auto-fix + alert human

    # --- LLM cost cap for /diagnose-novel-failure (hard cap, enforced in code, not by the LLM) ---
    llm_cost_cap_usd_per_hour: float = 0.50
    llm_model: str = "anthropic/claude-3-5-haiku"  # via OpenRouter (E1 hybrid stack)
    llm_max_tokens: int = 400

    # --- Server ---
    api_port: int = 9140
    log_level: str = "INFO"


settings = Settings()
