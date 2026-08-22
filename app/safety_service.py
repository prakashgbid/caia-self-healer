"""STOL-6987: durable Postgres-backed kill switch, hosted by caia-self-healer.

Source of truth: Postgres table `safety.kill_switch` (survives container
recreate, docker restart, host reboot - WAL-durable). Redis is a 5s TTL
read-through cache to keep hot-path checks cheap; Postgres is authoritative
and is always consulted on a cache miss.

Exposed as GET/POST /safety/kill-switch/{name} in main.py. Every other CAIA
service reads this over HTTP via caia_safety.KillSwitch, which fails SAFE
(reports "engaged"/paused) if this service or its DB is unreachable.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
from dataclasses import dataclass

import psycopg2
import psycopg2.extras

from .config import settings

log = logging.getLogger("selfheal.safety")

_redis_client = None


def _redis():
    global _redis_client
    if _redis_client is None:
        try:
            import redis as redis_lib
            _redis_client = redis_lib.Redis.from_url(
                settings.safety_redis_url, password=settings.safety_redis_password or None,
                socket_timeout=1.5, socket_connect_timeout=1.5)
        except Exception as e:  # noqa: BLE001
            log.warning("redis unavailable for kill-switch cache: %s - DB-only mode", e)
            _redis_client = False  # sentinel: don't retry every call
    return _redis_client or None


def _pg_conn():
    dsn = settings.safety_pg_dsn.format(password=settings.db_password)
    return psycopg2.connect(dsn, connect_timeout=3)


def _sync_legacy_file(row: KillSwitchRow) -> None:
    """STOL-6987 follow-up (2026-08-21, [[runaway-loop-guard]]): the legacy
    file marker (`/tmp/autofactory.paused`, bind-mounted at
    `settings.kill_switch_file` -- typically `/host-tmp/autofactory.paused`
    inside this container) is still read directly by caia-scheduler and used
    as a last-resort fallback by caia-orchestrator. Postgres is authoritative;
    this keeps the legacy file in sync so those consumers never see a file
    with no explanation attached, and so an engaged switch always carries a
    reason a human (or a monitor) can act on -- never a silent empty touch.

    enabled=True  -> write {"engaged": true, "reason", "engaged_at", "engaged_by"}
    enabled=False -> remove the file (no ambiguity: absence == not paused)
    Best-effort: a failure here must never break the durable DB write above,
    it only degrades the legacy-consumer compatibility path.
    """
    path = settings.kill_switch_file
    try:
        if row.enabled:
            payload = {
                "engaged": True,
                "reason": row.reason or "(no reason given)",
                "engaged_at": row.engaged_at,
                "engaged_by": row.engaged_by or "unknown",
            }
            d = os.path.dirname(path) or "."
            fd, tmp_path = tempfile.mkstemp(dir=d, prefix=".autofactory.paused.tmp")
            with os.fdopen(fd, "w") as f:
                json.dump(payload, f)
            os.replace(tmp_path, path)  # atomic swap, no half-written file
        else:
            if os.path.exists(path):
                os.remove(path)
    except Exception as e:  # noqa: BLE001
        log.error("legacy kill-switch file sync failed for %s (DB write already durable): %s",
                   path, e)


@dataclass
class KillSwitchRow:
    name: str
    enabled: bool
    engaged_at: str | None
    engaged_by: str | None
    reason: str | None
    updated_at: str | None


def get_kill_switch(name: str) -> KillSwitchRow:
    """Read-through: Redis (5s TTL) -> Postgres (authoritative) -> Postgres INSERT default row."""
    r = _redis()
    cache_key = f"caia:killswitch:{name}"
    if r is not None:
        try:
            cached = r.get(cache_key)
            if cached is not None:
                return KillSwitchRow(**json.loads(cached))
        except Exception as e:  # noqa: BLE001
            log.warning("redis read failed, falling through to Postgres: %s", e)

    with _pg_conn() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(
            "SELECT name, enabled, engaged_at, engaged_by, reason, updated_at "
            "FROM safety.kill_switch WHERE name = %s",
            (name,),
        )
        row = cur.fetchone()
        if row is None:
            # Unknown switch defaults to NOT engaged, but the row is created
            # explicitly so `set_kill_switch` always has something to UPDATE.
            cur.execute(
                "INSERT INTO safety.kill_switch (name, enabled) VALUES (%s, false) "
                "ON CONFLICT (name) DO NOTHING RETURNING name, enabled, engaged_at, "
                "engaged_by, reason, updated_at",
                (name,),
            )
            row = cur.fetchone()
            conn.commit()

    result = KillSwitchRow(
        name=row["name"],
        enabled=bool(row["enabled"]),
        engaged_at=row["engaged_at"].isoformat() if row["engaged_at"] else None,
        engaged_by=row["engaged_by"],
        reason=row["reason"],
        updated_at=row["updated_at"].isoformat() if row["updated_at"] else None,
    )

    if r is not None:
        try:
            r.setex(cache_key, settings.safety_cache_ttl_seconds, json.dumps(result.__dict__))
        except Exception as e:  # noqa: BLE001
            log.warning("redis write failed (non-fatal): %s", e)

    return result


def set_kill_switch(name: str, enabled: bool, engaged_by: str, reason: str) -> KillSwitchRow:
    with _pg_conn() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(
            """
                INSERT INTO safety.kill_switch (name, enabled, engaged_at, engaged_by, reason)
                VALUES (%s, %s, CASE WHEN %s THEN now() ELSE NULL END, %s, %s)
                ON CONFLICT (name) DO UPDATE SET
                    enabled = EXCLUDED.enabled,
                    engaged_at = CASE WHEN EXCLUDED.enabled THEN now() ELSE NULL END,
                    engaged_by = EXCLUDED.engaged_by,
                    reason = EXCLUDED.reason
                RETURNING name, enabled, engaged_at, engaged_by, reason, updated_at
                """,
            (name, enabled, enabled, engaged_by, reason),
        )
        row = cur.fetchone()
        conn.commit()

    result = KillSwitchRow(
        name=row["name"],
        enabled=bool(row["enabled"]),
        engaged_at=row["engaged_at"].isoformat() if row["engaged_at"] else None,
        engaged_by=row["engaged_by"],
        reason=row["reason"],
        updated_at=row["updated_at"].isoformat() if row["updated_at"] else None,
    )

    r = _redis()
    if r is not None:
        try:
            r.setex(f"caia:killswitch:{name}", settings.safety_cache_ttl_seconds,
                     json.dumps(result.__dict__))
        except Exception as e:  # noqa: BLE001
            log.warning("redis write failed (non-fatal): %s", e)

    log.warning("kill-switch %s set enabled=%s by=%s reason=%s", name, enabled, engaged_by, reason)
    _sync_legacy_file(result)
    return result
