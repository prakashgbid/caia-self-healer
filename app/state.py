"""In-memory runtime state: cooldowns, escalation counters, disabled patterns,
kill switch. Pure code - no LLM anywhere in this file.

Persisted history of record lives in Postgres (app/audit.py); this module is
the fast-path guard evaluated before every fix attempt.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field

from .config import settings


@dataclass
class PatternRuntimeState:
    last_detected_at: float | None = None
    last_fixed_at: float | None = None
    fire_timestamps: list[float] = field(default_factory=list)
    disabled: bool = False


class StateStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._patterns: dict[str, PatternRuntimeState] = {}

    def _get(self, pattern_id: str) -> PatternRuntimeState:
        return self._patterns.setdefault(pattern_id, PatternRuntimeState())

    def kill_switch_active(self) -> bool:
        """STOL-6987: durable Postgres-backed check (self-healer is the
        source-of-truth service). Fails SAFE (paused) if the DB is
        unreachable rather than silently un-pausing."""
        try:
            from .safety_service import get_kill_switch
            return get_kill_switch("autofactory").enabled
        except Exception as e:  # noqa: BLE001
            import logging
            logging.getLogger("selfheal.state").error(
                "kill-switch DB check failed: %s - failing SAFE (paused)", e)
            return True

    def in_cooldown(self, pattern_id: str, cooldown_s: int) -> bool:
        with self._lock:
            st = self._get(pattern_id)
            if st.last_fixed_at is None:
                return False
            return (time.time() - st.last_fixed_at) < cooldown_s

    def is_disabled(self, pattern_id: str) -> bool:
        with self._lock:
            return self._get(pattern_id).disabled

    def record_detection(self, pattern_id: str) -> None:
        with self._lock:
            self._get(pattern_id).last_detected_at = time.time()

    def record_fire(self, pattern_id: str) -> bool:
        """Record a fix-fire event; returns True if this fire breaches the
        escalation threshold (>= N fires within the rolling window), in which
        case the caller must disable auto-fix for this pattern and alert."""
        now = time.time()
        with self._lock:
            st = self._get(pattern_id)
            st.last_fixed_at = now
            st.fire_timestamps.append(now)
            window_start = now - settings.escalation_window_seconds
            st.fire_timestamps = [t for t in st.fire_timestamps if t >= window_start]
            if len(st.fire_timestamps) >= settings.escalation_fire_threshold and not st.disabled:
                st.disabled = True
                return True
            return False

    def fires_in_window(self, pattern_id: str) -> int:
        now = time.time()
        with self._lock:
            st = self._get(pattern_id)
            window_start = now - settings.escalation_window_seconds
            return len([t for t in st.fire_timestamps if t >= window_start])

    def snapshot(self, pattern_id: str) -> PatternRuntimeState:
        with self._lock:
            st = self._get(pattern_id)
            return PatternRuntimeState(
                last_detected_at=st.last_detected_at,
                last_fixed_at=st.last_fixed_at,
                fire_timestamps=list(st.fire_timestamps),
                disabled=st.disabled,
            )

    def reset_disabled(self, pattern_id: str) -> None:
        """Operator-only reset after investigating an escalation."""
        with self._lock:
            self._get(pattern_id).disabled = False
            self._get(pattern_id).fire_timestamps = []


state = StateStore()
