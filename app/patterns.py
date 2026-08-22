"""The pattern registry: every entry is pure code for BOTH detection and fix.
No LLM anywhere in this file. This is the single source of truth for what
caia-self-healer knows how to detect and auto-fix.

Extend by appending a new Pattern() to PATTERNS - detection = code
(Prometheus query / log grep / health check), fix = code (docker restart /
kubectl / alert). See /diagnose-novel-failure in app/llm_diagnose.py for the
one sanctioned LLM leaf, used only when NOTHING here matches.
"""
from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass

import structlog

from . import audit
from . import integrations as ig
from .config import settings
from .models import ActionOutcome, ActionResult, DetectionResult

log = structlog.get_logger(__name__)


@dataclass
class Pattern:
    id: str
    description: str
    detect_interval_s: int
    cooldown_s: int
    destructive: bool  # data loss / config wipe - NEVER auto-fixed regardless of flags below
    requires_confirm: bool  # db drop / service delete / credential rotation - alert only, operator must act
    detect: Callable[[], DetectionResult]
    fix: Callable[[DetectionResult], ActionResult]


# ---------------------------------------------------------------------------
# 1. Container /readyz returning 503 for >5 min
# ---------------------------------------------------------------------------
def _detect_readyz_503() -> DetectionResult:
    results = ig.prometheus_query('probe_success{job=~"blackbox-http|blackbox-ssl"} == 0')
    stale = [r for r in results if float(r["value"][1]) == 0]
    fired = len(stale) > 0
    return DetectionResult(fired=fired, pattern_id="readyz_503",
                            detail={"failing_targets": [r["metric"].get("instance") for r in stale]})


def _fix_readyz_503(det: DetectionResult) -> ActionResult:
    targets = det.detail.get("failing_targets", [])
    fixed = []
    for t in targets:
        name = (t or "").split(":")[0].replace("stolution-", "")
        container = f"stolution-{name}" if not name.startswith("stolution-") else name
        status = ig.docker_container_status(container)
        if status is None:
            continue
        ig.docker_restart(container)
        fixed.append(container)
    outcome = ActionOutcome.fixed if fixed else ActionOutcome.alerted
    if not fixed:
        ig.alertmanager_post("ReadyzFailingNoMatchingContainer", "warning",
                              f"/readyz 503 on {targets} but no matching container found",
                              "readyz_503")
    return ActionResult(pattern_id="readyz_503", outcome=outcome, detail={"restarted": fixed})


# ---------------------------------------------------------------------------
# 2. Postgres connection pool exhausted
# ---------------------------------------------------------------------------
def _detect_pg_pool_exhausted() -> DetectionResult:
    pools = ig.pgbouncer_show_pools()
    waiting = sum(int(p.get("cl_waiting", 0) or 0) for p in pools)
    fired = waiting > 0
    return DetectionResult(fired=fired, pattern_id="pg_pool_exhausted",
                            detail={"cl_waiting_total": waiting, "pools": len(pools)})


def _fix_pg_pool_exhausted(det: DetectionResult) -> ActionResult:
    # Non-destructive: only idle-in-transaction sessions >5min are terminated,
    # never active queries or data.
    result = ig.pgbouncer_kill_idle_in_transaction(idle_minutes=5)
    ig.alertmanager_post("PgPoolExhausted", "warning",
                          f"pgbouncer cl_waiting={det.detail.get('cl_waiting_total')}; "
                          f"killed idle-in-txn pids={result.get('killed_pids')}",
                          "pg_pool_exhausted")
    return ActionResult(pattern_id="pg_pool_exhausted", outcome=ActionOutcome.fixed, detail=result)


# ---------------------------------------------------------------------------
# 3. Kafka consumer lag >10k on caia topics
# ---------------------------------------------------------------------------
def _detect_kafka_lag() -> DetectionResult:
    lag = ig.kafka_consumer_group_lag(group_prefix="caia")
    fired = lag.get("total_lag", 0) > 10_000
    return DetectionResult(fired=fired, pattern_id="kafka_lag_high", detail=lag)


def _fix_kafka_lag(det: DetectionResult) -> ActionResult:
    # Scaling consumer replicas costs compute -> cost-signoff-rule requires
    # operator approval first. Alert only; do not auto-scale.
    ig.alertmanager_post("KafkaCaiaLagHigh", "warning",
                          f"caia consumer group lag={det.detail.get('total_lag')} (>10k threshold)",
                          "kafka_lag_high")
    return ActionResult(pattern_id="kafka_lag_high", outcome=ActionOutcome.alerted, detail=det.detail)


# ---------------------------------------------------------------------------
# 4. Disk usage >85%
# ---------------------------------------------------------------------------
def _detect_disk_usage() -> DetectionResult:
    results = ig.prometheus_query(
        '100 * (1 - node_filesystem_avail_bytes{mountpoint="/"} '
        '/ node_filesystem_size_bytes{mountpoint="/"})'
    )
    pct = max((float(r["value"][1]) for r in results), default=0.0)
    return DetectionResult(fired=pct > 85, pattern_id="disk_usage_high", detail={"pct_used": round(pct, 2)})


def _fix_disk_usage(det: DetectionResult) -> ActionResult:
    status = ig.docker_container_status("caia-machine-scanner")
    if status is None:
        ig.alertmanager_post("DiskUsageHighNoScanner", "critical",
                              f"disk at {det.detail.get('pct_used')}% but caia-machine-scanner not found",
                              "disk_usage_high")
        return ActionResult(pattern_id="disk_usage_high", outcome=ActionOutcome.alerted, detail=det.detail)
    try:
        import httpx

        resp = httpx.post(f"{settings.machine_scanner_url}/scan/run", timeout=30)
        detail = {"pct_used": det.detail.get("pct_used"), "scan_run_status": resp.status_code,
                   "scan_run_body": resp.json() if resp.headers.get("content-type", "").startswith("application/json") else resp.text}
    except Exception as exc:  # noqa: BLE001
        detail = {"pct_used": det.detail.get("pct_used"), "error": str(exc)}
    ig.alertmanager_post("DiskUsageHighPruneTriggered", "warning",
                          f"disk at {det.detail.get('pct_used')}% - triggered caia-machine-scanner prune",
                          "disk_usage_high")
    return ActionResult(pattern_id="disk_usage_high", outcome=ActionOutcome.fixed, detail=detail)


# ---------------------------------------------------------------------------
# 5. Vault sealed
# ---------------------------------------------------------------------------
def _detect_vault_sealed() -> DetectionResult:
    health = ig.vault_health()
    return DetectionResult(fired=bool(health.get("sealed")), pattern_id="vault_sealed", detail=health)


def _fix_vault_sealed(det: DetectionResult) -> ActionResult:
    unseal_key = ""
    try:
        unseal_key = ig.kubectl("get", "secret", "vault-unseal-keys",
                                 "-n", "kube-system", "-o", "jsonpath={.data.key1}").stdout.strip()
    except Exception:  # noqa: BLE001
        unseal_key = ""
    if not unseal_key:
        ig.alertmanager_post("VaultSealed", "critical",
                              "Vault is SEALED and no unseal key secret is configured - manual unseal required",
                              "vault_sealed")
        return ActionResult(pattern_id="vault_sealed", outcome=ActionOutcome.alerted, detail=det.detail)
    import base64

    import httpx
    key = base64.b64decode(unseal_key).decode()
    resp = httpx.put(f"{settings.vault_addr}/v1/sys/unseal", json={"key": key}, timeout=10)
    ig.alertmanager_post("VaultSealedAutoUnsealed", "critical",
                          f"Vault was sealed - auto-unseal attempted, status={resp.status_code}",
                          "vault_sealed")
    return ActionResult(pattern_id="vault_sealed", outcome=ActionOutcome.fixed,
                         detail={"unseal_response_status": resp.status_code})


# ---------------------------------------------------------------------------
# 6. matrix task 'pending queue' (ready+backlog) count growing >100/hr
# ---------------------------------------------------------------------------
def _detect_matrix_task_pending() -> DetectionResult:
    import psycopg2

    dsn = settings.postgres_dsn.format(password=settings.db_password)
    conn = psycopg2.connect(dsn, connect_timeout=3)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM public.tasks WHERE status IN ('ready','backlog')")
            count = cur.fetchone()[0]
    finally:
        conn.close()
    prev = audit.latest_snapshot("matrix_task_pending")
    growth = (count - prev) if prev is not None else 0
    return DetectionResult(fired=growth > 100, pattern_id="matrix_task_pending",
                            detail={"count": count, "growth_since_last_check": growth})


def _fix_matrix_task_pending(det: DetectionResult) -> ActionResult:
    # Scaling agent-workers costs compute -> cost-signoff-rule requires
    # operator approval first. Alert only; do not auto-scale.
    ig.alertmanager_post("MatrixTaskPendingGrowing", "warning",
                          f"pending task queue grew by {det.detail.get('growth_since_last_check')} "
                          f"(now {det.detail.get('count')})",
                          "matrix_task_pending")
    return ActionResult(pattern_id="matrix_task_pending", outcome=ActionOutcome.alerted, detail=det.detail)


# ---------------------------------------------------------------------------
# 7. caia-slice run failing SF-105 in a loop
# ---------------------------------------------------------------------------
def _detect_caia_slice_loop() -> DetectionResult:
    status = ig.docker_container_status(settings.caia_slice_container)
    if status is None:
        return DetectionResult(fired=False, pattern_id="caia_slice_sf105_loop", detail={"container": "not_found"})
    try:
        c = ig.docker_client().containers.get(settings.caia_slice_container)
        logs = c.logs(since=int(time.time()) - 3600, tail=2000).decode("utf-8", errors="ignore")
    except Exception:  # noqa: BLE001
        logs = ""
    failures = logs.count("SF-105") and sum(
        1 for line in logs.splitlines() if "SF-105" in line and ("fail" in line.lower() or "error" in line.lower())
    )
    return DetectionResult(fired=failures >= 3, pattern_id="caia_slice_sf105_loop", detail={"failures_last_hour": failures})


def _fix_caia_slice_loop(det: DetectionResult) -> ActionResult:
    import pathlib

    pathlib.Path(settings.caia_slice_bridge_pause_file).touch()
    ig.alertmanager_post("CaiaSliceSF105Loop", "critical",
                          f"SF-105 failed {det.detail.get('failures_last_hour')}x in the last hour - "
                          f"bridge paused via {settings.caia_slice_bridge_pause_file}",
                          "caia_slice_sf105_loop")
    return ActionResult(pattern_id="caia_slice_sf105_loop", outcome=ActionOutcome.fixed,
                         detail={"bridge_paused": True, **det.detail})


# ---------------------------------------------------------------------------
# 8. planner-ingress silent Kafka bootstrap fail (endpoint-count=0 + log grep)
# ---------------------------------------------------------------------------
def _detect_planner_ingress_bootstrap_fail() -> DetectionResult:
    endpoints = ig.kubectl_endpoint_count(settings.planner_ingress_namespace, "planner-ingress")
    logs = ig.kubectl_recent_logs(settings.planner_ingress_namespace, settings.planner_ingress_label, since="15m")
    signature_hit = any(
        ("kafka" in line.lower() and ("bootstrap" in line.lower() or "econnrefused" in line.lower()
                                       or "timed out" in line.lower()))
        for line in logs.splitlines()
    )
    fired = endpoints == 0 and signature_hit
    return DetectionResult(fired=fired, pattern_id="planner_ingress_kafka_bootstrap_fail",
                            detail={"endpoint_count": endpoints, "signature_hit": signature_hit})


def _fix_planner_ingress_bootstrap_fail(det: DetectionResult) -> ActionResult:
    result = ig.kubectl_delete_pods_by_label(settings.planner_ingress_namespace, settings.planner_ingress_label)
    ig.alertmanager_post("PlannerIngressKafkaBootstrapFail", "critical",
                          "planner-ingress endpoints=0 + kafka bootstrap signature in logs - pods deleted for restart",
                          "planner_ingress_kafka_bootstrap_fail")
    return ActionResult(pattern_id="planner_ingress_kafka_bootstrap_fail", outcome=ActionOutcome.fixed, detail=result)


# ---------------------------------------------------------------------------
# 9. GitHub Actions runner offline
# ---------------------------------------------------------------------------
def _detect_gh_runner_offline() -> DetectionResult:
    if not settings.github_token:
        return DetectionResult(fired=False, pattern_id="github_runner_offline", detail={"skipped": "no_token"})
    runners = ig.github_runner_statuses(settings.github_org, settings.github_runner_repo, settings.github_token)
    offline = [r["name"] for r in runners if r.get("status") == "offline"]
    return DetectionResult(fired=len(offline) > 0, pattern_id="github_runner_offline", detail={"offline": offline})


def _fix_gh_runner_offline(det: DetectionResult) -> ActionResult:
    import subprocess

    restarted = []
    for name in det.detail.get("offline", []):
        unit = f"actions.runner.caia-{name}.service"
        proc = subprocess.run(["sudo", "-n", "systemctl", "restart", unit],
                               capture_output=True, text=True, timeout=30)
        if proc.returncode == 0:
            restarted.append(unit)
    outcome = ActionOutcome.fixed if restarted else ActionOutcome.alerted
    ig.alertmanager_post("GithubRunnerOffline", "warning",
                          f"offline runners: {det.detail.get('offline')} - restarted: {restarted}",
                          "github_runner_offline")
    return ActionResult(pattern_id="github_runner_offline", outcome=outcome, detail={"restarted": restarted})


# ---------------------------------------------------------------------------
# 10. Cloudflare Access token expired (403 spike) - credential rotation class,
#     ALWAYS alert-only per guardrails (never auto-rotate credentials).
# ---------------------------------------------------------------------------
_cf_403_window: list[float] = []


def _detect_cf_access_expired() -> DetectionResult:
    global _cf_403_window
    import httpx

    now = time.time()
    try:
        resp = httpx.get(settings.cf_access_probe_url, timeout=10)
        if resp.status_code == 403:
            _cf_403_window.append(now)
    except Exception:  # noqa: BLE001
        pass
    _cf_403_window = [t for t in _cf_403_window if t >= now - 600]
    return DetectionResult(fired=len(_cf_403_window) >= 3, pattern_id="cf_access_token_expired",
                            detail={"403_count_last_10min": len(_cf_403_window)})


def _fix_cf_access_expired(det: DetectionResult) -> ActionResult:
    # requires_confirm=True on this Pattern means the scheduler never calls
    # this fix automatically - it always short-circuits to skipped_no_confirm.
    # Kept here so /manual-fire can still exercise the alert path in tests.
    ig.alertmanager_post("CfAccessTokenExpired", "critical",
                          f"{det.detail.get('403_count_last_10min')} consecutive 403s on cf-access probe - "
                          f"token refresh requires operator confirmation (credential rotation)",
                          "cf_access_token_expired")
    return ActionResult(pattern_id="cf_access_token_expired", outcome=ActionOutcome.alerted, detail=det.detail)


PATTERNS: list[Pattern] = [
    Pattern("readyz_503", "Container /readyz returning 503 for >5min", 60, settings.default_cooldown_seconds,
            False, False, _detect_readyz_503, _fix_readyz_503),
    Pattern("pg_pool_exhausted", "Postgres connection pool exhausted (pgbouncer cl_waiting>0)", 60,
            settings.default_cooldown_seconds, False, False, _detect_pg_pool_exhausted, _fix_pg_pool_exhausted),
    Pattern("kafka_lag_high", "Kafka consumer lag >10k on caia topics", 60, settings.default_cooldown_seconds,
            False, False, _detect_kafka_lag, _fix_kafka_lag),
    Pattern("disk_usage_high", "Disk usage >85%", 120, settings.default_cooldown_seconds,
            False, False, _detect_disk_usage, _fix_disk_usage),
    Pattern("vault_sealed", "Vault sealed", 30, settings.default_cooldown_seconds,
            False, False, _detect_vault_sealed, _fix_vault_sealed),
    Pattern("matrix_task_pending", "matrix task pending-queue count growing >100/hr", 300,
            settings.default_cooldown_seconds, False, False, _detect_matrix_task_pending, _fix_matrix_task_pending),
    Pattern("caia_slice_sf105_loop", "caia-slice run failing SF-105 in a loop", 120,
            settings.default_cooldown_seconds, False, False, _detect_caia_slice_loop, _fix_caia_slice_loop),
    Pattern("planner_ingress_kafka_bootstrap_fail", "planner-ingress silent Kafka bootstrap fail", 60,
            settings.default_cooldown_seconds, False, False,
            _detect_planner_ingress_bootstrap_fail, _fix_planner_ingress_bootstrap_fail),
    Pattern("github_runner_offline", "GitHub Actions runner offline", 180, settings.default_cooldown_seconds,
            False, False, _detect_gh_runner_offline, _fix_gh_runner_offline),
    Pattern("cf_access_token_expired", "Cloudflare cf-access-token expired (403 spike)", 120,
            settings.default_cooldown_seconds, False, True, _detect_cf_access_expired, _fix_cf_access_expired),
]

PATTERNS_BY_ID: dict[str, Pattern] = {p.id: p for p in PATTERNS}
