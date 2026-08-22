"""APScheduler wiring: one detection job per pattern, code-first guardrail
chain before any fix executes. This is the only place detection and action
are joined - keeping it in one small, auditable function.
"""
from __future__ import annotations

import queue
import threading
import time

import structlog
from apscheduler.schedulers.background import BackgroundScheduler

from . import audit
from . import integrations as ig
from .metrics import (
    selfheal_actions_total,
    selfheal_detection_duration_seconds,
    selfheal_detections_total,
    selfheal_pattern_disabled,
)
from .models import ActionOutcome, ActionResult, DetectionResult
from .patterns import PATTERNS, PATTERNS_BY_ID, Pattern
from .state import state

log = structlog.get_logger(__name__)

# Serial action queue - avoid restart storms from concurrent fixes.
_action_queue: queue.Queue[Pattern] = queue.Queue()
_worker_started = False


def evaluate_pattern(pattern: Pattern) -> None:
    """Runs on every scheduled tick for this pattern. Detection always runs
    (and is always audited) even when fixing is currently blocked, so /patterns
    stays accurate."""
    start = time.monotonic()
    try:
        det = pattern.detect()
    except Exception as exc:  # noqa: BLE001
        log.error("pattern.detect_failed", pattern_id=pattern.id, error=str(exc))
        return
    finally:
        selfheal_detection_duration_seconds.labels(pattern=pattern.id).observe(time.monotonic() - start)

    audit.record("detection", pattern.id, "fired" if det.fired else "clean", det.detail)
    if not det.fired:
        return

    selfheal_detections_total.labels(pattern=pattern.id).inc()
    state.record_detection(pattern.id)
    _action_queue.put((pattern, det))


def _run_guardrails_and_fix(pattern: Pattern, det: DetectionResult) -> ActionResult:
    if state.kill_switch_active():
        result = ActionResult(pattern_id=pattern.id, outcome=ActionOutcome.skipped_killswitch, detail=det.detail)
    elif pattern.destructive:
        # Never auto-fixed, regardless of any other flag. Belt-and-braces.
        ig.alertmanager_post(f"{pattern.id}Destructive", "critical",
                              "Pattern flagged destructive - auto-fix permanently disabled, manual action required",
                              pattern.id)
        result = ActionResult(pattern_id=pattern.id, outcome=ActionOutcome.skipped_no_confirm, detail=det.detail)
    elif pattern.requires_confirm:
        ig.alertmanager_post(f"{pattern.id}NeedsConfirm", "critical",
                              "Pattern requires operator confirmation (credential rotation / destructive class) - "
                              "auto-fix skipped, alert-only",
                              pattern.id)
        result = pattern.fix(det)  # fix() for these patterns only alerts, never mutates state
        result = ActionResult(pattern_id=pattern.id, outcome=ActionOutcome.skipped_no_confirm, detail=result.detail)
    elif state.is_disabled(pattern.id):
        result = ActionResult(pattern_id=pattern.id, outcome=ActionOutcome.skipped_disabled, detail=det.detail)
    elif state.in_cooldown(pattern.id, pattern.cooldown_s):
        result = ActionResult(pattern_id=pattern.id, outcome=ActionOutcome.skipped_cooldown, detail=det.detail)
    else:
        try:
            result = pattern.fix(det)
        except Exception as exc:  # noqa: BLE001
            log.error("pattern.fix_failed", pattern_id=pattern.id, error=str(exc))
            result = ActionResult(pattern_id=pattern.id, outcome=ActionOutcome.error, detail={"error": str(exc)})

    if result.outcome in (ActionOutcome.fixed, ActionOutcome.alerted):
        escalate = state.record_fire(pattern.id)
        if escalate:
            selfheal_pattern_disabled.labels(pattern=pattern.id).set(1)
            msg = (f"caia-self-healer: pattern `{pattern.id}` fired "
                   f"{state.fires_in_window(pattern.id)}x in the last hour - AUTO-FIX DISABLED. "
                   f"Human review required. Reset via POST /manual-fire is blocked while disabled; "
                   f"use the escalation-reset runbook.")
            ig.discord_direct(msg)
            ig.alertmanager_post(f"{pattern.id}Escalated", "critical", msg, pattern.id)
            audit.record("escalation", pattern.id, "auto_fix_disabled", det.detail)

    selfheal_actions_total.labels(pattern=pattern.id, result=result.outcome.value).inc()
    audit.record("action", pattern.id, result.outcome.value, result.detail)
    return result


def _worker_loop() -> None:
    while True:
        pattern, det = _action_queue.get()
        try:
            _run_guardrails_and_fix(pattern, det)
        except Exception as exc:  # noqa: BLE001
            log.error("worker.unhandled_error", pattern_id=pattern.id, error=str(exc))
        finally:
            _action_queue.task_done()


_scheduler: BackgroundScheduler | None = None


def start_scheduler() -> BackgroundScheduler:
    global _scheduler, _worker_started
    if not _worker_started:
        threading.Thread(target=_worker_loop, daemon=True, name="selfheal-action-worker").start()
        _worker_started = True

    sched = BackgroundScheduler()
    for pattern in PATTERNS:
        sched.add_job(
            evaluate_pattern, "interval", seconds=pattern.detect_interval_s,
            args=[pattern], id=f"detect-{pattern.id}", max_instances=1, coalesce=True,
        )
    sched.start()
    _scheduler = sched
    log.info("scheduler.started", pattern_count=len(PATTERNS))
    return sched


def manual_fire(pattern_id: str, dry_run: bool = False) -> ActionResult:
    pattern = PATTERNS_BY_ID.get(pattern_id)
    if pattern is None:
        raise KeyError(pattern_id)
    det = pattern.detect()
    audit.record("detection", pattern.id, "fired" if det.fired else "clean", {**det.detail, "manual": True})
    if dry_run:
        return ActionResult(pattern_id=pattern.id, outcome=ActionOutcome.skipped_cooldown,
                             detail={"dry_run": True, "would_fire": det.fired, **det.detail})
    if not det.fired:
        return ActionResult(pattern_id=pattern.id, outcome=ActionOutcome.skipped_cooldown,
                             detail={"reason": "detection_not_fired", **det.detail})
    return _run_guardrails_and_fix(pattern, det)
