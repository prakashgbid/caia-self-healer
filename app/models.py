"""Pydantic models."""
from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class DetectionResult(BaseModel):
    fired: bool
    pattern_id: str
    detail: dict[str, Any] = Field(default_factory=dict)


class ActionOutcome(str, Enum):
    fixed = "fixed"
    alerted = "alerted"
    skipped_cooldown = "skipped_cooldown"
    skipped_disabled = "skipped_disabled"
    skipped_killswitch = "skipped_killswitch"
    skipped_no_confirm = "skipped_no_confirm"
    error = "error"


class ActionResult(BaseModel):
    pattern_id: str
    outcome: ActionOutcome
    detail: dict[str, Any] = Field(default_factory=dict)
    timestamp: datetime = Field(default_factory=lambda: datetime.now())


class PatternStatus(BaseModel):
    pattern_id: str
    description: str
    detect_interval_s: int
    cooldown_s: int
    destructive: bool
    requires_confirm: bool
    disabled: bool
    last_detected_at: datetime | None = None
    last_fixed_at: datetime | None = None
    fires_in_window: int = 0


class ManualFireRequest(BaseModel):
    pattern_id: str
    dry_run: bool = False


class DiagnoseNovelFailureRequest(BaseModel):
    signature: str  # log excerpt / error text operator or a caller supplies
    context: dict[str, Any] = Field(default_factory=dict)


class DiagnoseNovelFailureResponse(BaseModel):
    diagnosis: str
    suggested_pattern_match: str | None = None
    confidence: float
    cost_usd: float
    model: str
