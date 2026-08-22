"""Audit trail: every detection + action -> Kafka `caia.selfheal.events` + Postgres.

Best-effort: a Kafka or Postgres outage must never block a fix action, so
writes are fire-and-forget with logged failures.
"""
from __future__ import annotations

import json
import time

import psycopg2
import structlog
from kafka import KafkaProducer
from kafka.errors import KafkaError

from .config import settings

log = structlog.get_logger(__name__)

_producer: KafkaProducer | None = None


def _get_producer() -> KafkaProducer | None:
    global _producer
    if _producer is not None:
        return _producer
    try:
        _producer = KafkaProducer(
            bootstrap_servers=settings.kafka_bootstrap,
            value_serializer=lambda v: json.dumps(v, default=str).encode("utf-8"),
            request_timeout_ms=5000,
            max_block_ms=5000,
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("audit.kafka_producer_init_failed", error=str(exc))
        _producer = None
    return _producer


def _pg_conn():
    dsn = settings.postgres_dsn.format(password=settings.db_password)
    return psycopg2.connect(dsn, connect_timeout=3)


def record(event_type: str, pattern_id: str, result: str, detail: dict) -> None:
    payload = {
        "event_type": event_type,
        "pattern_id": pattern_id,
        "result": result,
        "detail": detail,
        "ts": time.time(),
    }
    # Kafka - best effort
    producer = _get_producer()
    if producer is not None:
        try:
            producer.send(settings.kafka_topic, value=payload)
            producer.flush(timeout=3)
        except KafkaError as exc:
            log.warning("audit.kafka_send_failed", error=str(exc), pattern_id=pattern_id)
    # Postgres - best effort, source of truth for /patterns queries
    try:
        with _pg_conn() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO public.selfheal_events (event_type, pattern_id, result, detail) "
                "VALUES (%s, %s, %s, %s::jsonb)",
                (event_type, pattern_id, result, json.dumps(detail, default=str)),
            )
            conn.commit()
    except Exception as exc:  # noqa: BLE001
        log.warning("audit.postgres_write_failed", error=str(exc), pattern_id=pattern_id)


def latest_snapshot(pattern_id: str) -> float | None:
    """Latest count for growth-comparison patterns (e.g. matrix_task pending)."""
    try:
        with _pg_conn() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT detail->>'count', created_at FROM public.selfheal_events "
                "WHERE pattern_id = %s AND event_type = 'detection' "
                "ORDER BY created_at DESC OFFSET 1 LIMIT 1",
                (pattern_id,),
            )
            row = cur.fetchone()
            return float(row[0]) if row and row[0] is not None else None
    except Exception as exc:  # noqa: BLE001
        log.warning("audit.snapshot_read_failed", error=str(exc), pattern_id=pattern_id)
        return None
