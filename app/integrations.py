"""Thin, pure-code wrappers over already-deployed stolution infra.

Per stolution-reuse-doctrine: query Prometheus/Alertmanager, don't rebuild
them. Per docker-group-is-root-equivalent, container restarts use the docker
SDK against the mounted socket - no sudo needed. kubectl actions use the
read-only-mounted kubeconfig via the `kubernetes` python client.
"""
from __future__ import annotations

import subprocess
import time

import docker
import httpx
import structlog

from .config import settings

log = structlog.get_logger(__name__)

_docker_client: docker.DockerClient | None = None


def docker_client() -> docker.DockerClient:
    global _docker_client
    if _docker_client is None:
        _docker_client = docker.DockerClient(base_url=f"unix://{settings.docker_sock}")
    return _docker_client


def docker_restart(container_name: str) -> dict:
    client = docker_client()
    c = client.containers.get(container_name)
    c.restart(timeout=30)
    return {"container": container_name, "action": "restart", "status": "restarted"}


def docker_container_status(container_name: str) -> str | None:
    try:
        c = docker_client().containers.get(container_name)
        return c.status
    except Exception:  # noqa: BLE001
        return None


def prometheus_query(promql: str) -> list[dict]:
    resp = httpx.get(
        f"{settings.prometheus_url}/api/v1/query", params={"query": promql}, timeout=10
    )
    resp.raise_for_status()
    data = resp.json()
    if data.get("status") != "success":
        raise RuntimeError(f"prometheus query failed: {data}")
    return data["data"]["result"]


def alertmanager_post(
    alertname: str,
    severity: str,
    summary: str,
    pattern_id: str,
    extra_labels: dict | None = None,
) -> None:
    """Reuse the already-deployed, Discord-wired Alertmanager (do not rebuild
    alerting). severity in {critical, warning, info} routes to the matching
    Discord channel per /home/s903/stolution/monitoring/alertmanager/alertmanager.yml."""
    labels = {
        "alertname": alertname,
        "severity": severity,
        "source": "caia-self-healer",
        "pattern": pattern_id,
    }
    labels.update(extra_labels or {})
    alert = [
        {
            "labels": labels,
            "annotations": {"summary": summary},
            "startsAt": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }
    ]
    try:
        httpx.post(f"{settings.alertmanager_url}/api/v2/alerts", json=alert, timeout=10)
    except Exception as exc:  # noqa: BLE001
        log.warning("alertmanager_post_failed", error=str(exc), pattern_id=pattern_id)


def discord_direct(message: str) -> None:
    """Direct Discord post for escalations - reuses the existing factory-alerts
    webhook (secret/stolution/prod/webhooks/factory-alerts), per the ticket's
    explicit ask for a Discord escalation channel distinct from routine Alertmanager
    routing.

    Delegates to caia-discord-alert (extracted 2026-08-22 from this same
    call-site pattern in caia-scheduler/caia-hourly-reporter) instead of a
    bespoke httpx POST - single source of truth for the 1900-char truncation
    and never-raises contract, per stolution-reuse-doctrine."""
    from caia_discord_alert import send
    if not settings.discord_webhook_url:
        log.warning("discord_direct_skipped_no_webhook")
        return
    ok = send(message, webhook=settings.discord_webhook_url)
    if not ok:
        log.warning("discord_direct_failed")


def kubectl(*args: str, timeout: int = 15) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["kubectl", f"--kubeconfig={settings.kubeconfig_path}", *args],
        capture_output=True,
        check=False,
        text=True,
        timeout=timeout,
    )


def kubectl_endpoint_count(namespace: str, service: str) -> int:
    proc = kubectl(
        "get", "endpoints", service, "-n", namespace,
        "-o", "jsonpath={.subsets[*].addresses[*].ip}",
    )
    if proc.returncode != 0:
        return -1
    return len([a for a in proc.stdout.split() if a])


def kubectl_delete_pods_by_label(namespace: str, label: str) -> dict:
    proc = kubectl("delete", "pod", "-n", namespace, "-l", label, "--wait=false")
    return {"returncode": proc.returncode, "stdout": proc.stdout.strip(), "stderr": proc.stderr.strip()}


def kubectl_recent_logs(namespace: str, label: str, since: str = "10m", tail: int = 200) -> str:
    proc = kubectl(
        "logs", "-n", namespace, "-l", label, f"--since={since}", f"--tail={tail}",
        "--all-containers=true", "--prefix=true",
    )
    return proc.stdout if proc.returncode == 0 else ""


def pgbouncer_show_pools() -> list[dict]:
    """Query pgbouncer's admin console directly (no dedicated exporter deployed
    yet) - pure protocol query, no LLM involved."""
    import psycopg2

    dsn = settings.pgbouncer_dsn.format(password=settings.db_password)
    conn = psycopg2.connect(dsn, connect_timeout=3)
    conn.set_isolation_level(0)
    try:
        with conn.cursor() as cur:
            cur.execute("SHOW POOLS;")
            cols = [c.name for c in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
        return rows
    finally:
        conn.close()


def pgbouncer_kill_idle_in_transaction(idle_minutes: int = 5) -> dict:
    """Kill backend sessions idle-in-transaction for longer than idle_minutes on
    the real Postgres (not pgbouncer itself - pgbouncer has no session kill).
    This is a non-destructive connection-pool hygiene action (terminates idle
    transactions only, never active queries, never drops data)."""
    import psycopg2

    dsn = settings.postgres_dsn.format(password=settings.db_password)
    conn = psycopg2.connect(dsn, connect_timeout=3)
    conn.autocommit = True
    killed = []
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT pid FROM pg_stat_activity "
                "WHERE state = 'idle in transaction' "
                "AND now() - state_change > interval '%s minutes'",
                (idle_minutes,),
            )
            pids = [r[0] for r in cur.fetchall()]
            for pid in pids:
                cur.execute("SELECT pg_terminate_backend(%s)", (pid,))
                killed.append(pid)
        return {"killed_pids": killed}
    finally:
        conn.close()


def kafka_consumer_group_lag(group_prefix: str = "caia") -> dict:
    """Shell out to kafka-consumer-groups.sh inside the kafka container (pure
    code, real broker query) and sum LAG across all consumer groups whose name
    contains `group_prefix`."""
    proc = subprocess.run(
        [
            "docker", "exec", "stolution-kafka",
            "/opt/kafka/bin/kafka-consumer-groups.sh", "--bootstrap-server", "localhost:9092",
            "--list",
        ],
        capture_output=True, text=True, timeout=20,
    )
    if proc.returncode != 0:
        return {"error": proc.stderr.strip(), "total_lag": 0, "groups": []}
    groups = [g for g in proc.stdout.splitlines() if group_prefix in g]
    total_lag = 0
    per_group = {}
    for g in groups:
        d = subprocess.run(
            [
                "docker", "exec", "stolution-kafka",
                "/opt/kafka/bin/kafka-consumer-groups.sh", "--bootstrap-server", "localhost:9092",
                "--describe", "--group", g,
            ],
            capture_output=True, text=True, timeout=20,
        )
        lag_sum = 0
        for line in d.stdout.splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 6 and parts[5].lstrip("-").isdigit():
                lag_sum += max(int(parts[5]), 0)
        per_group[g] = lag_sum
        total_lag += lag_sum
    return {"total_lag": total_lag, "groups": per_group}


def github_runner_statuses(org: str, repo: str, token: str) -> list[dict]:
    resp = httpx.get(
        f"https://api.github.com/repos/{org}/{repo}/actions/runners",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
        timeout=10,
    )
    resp.raise_for_status()
    return resp.json().get("runners", [])


def vault_health() -> dict:
    resp = httpx.get(f"{settings.vault_addr}/v1/sys/health", timeout=5)
    return resp.json()
