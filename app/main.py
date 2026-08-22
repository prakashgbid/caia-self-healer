"""FastAPI entrypoint for caia-self-healer."""
from __future__ import annotations

import structlog
from fastapi import Depends, FastAPI, Header, HTTPException, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel

from .config import settings
from .llm_diagnose import diagnose as llm_diagnose
from .models import (
    DiagnoseNovelFailureRequest,
    DiagnoseNovelFailureResponse,
    ManualFireRequest,
    PatternStatus,
)
from .patterns import PATTERNS, PATTERNS_BY_ID
from .safety_service import get_kill_switch, set_kill_switch
from .scheduler import manual_fire as scheduler_manual_fire
from .scheduler import start_scheduler
from .state import state

log = structlog.get_logger(__name__)

app = FastAPI(title="caia-self-healer", version="0.1.0")

_scheduler = None


@app.on_event("startup")
def _startup() -> None:
    global _scheduler
    _scheduler = start_scheduler()


def _require_manual_fire_auth(authorization: str | None = Header(default=None)) -> None:
    if not settings.manual_fire_token:
        return  # not configured -> open in dev, but logged loudly
    expected = f"Bearer {settings.manual_fire_token}"
    if authorization != expected:
        raise HTTPException(status_code=401, detail="unauthorized")


@app.get("/healthz")
async def healthz() -> dict:
    running = bool(_scheduler and _scheduler.running)
    kill_switch = state.kill_switch_active()
    return {
        "ok": running,
        "scheduler_running": running,
        "kill_switch_active": kill_switch,
        "pattern_count": len(PATTERNS),
        "version": "0.1.0",
    }


class KillSwitchWrite(BaseModel):
    enabled: bool
    engaged_by: str
    reason: str = ""


@app.get("/safety/kill-switch/{name}")
async def read_kill_switch(name: str) -> dict:
    """STOL-6987: durable Postgres-backed kill switch, read by all CAIA
    consumers via caia_safety.KillSwitch. Redis-cached 5s; Postgres is
    authoritative and survives container recreate/restart/reboot.

    Fails SAFE: if Postgres/Redis are unreachable this must report engaged
    (paused), matching state.StateStore.kill_switch_active() and the
    documented contract in README.md - a raw 500 here would leave callers
    with no signal at all and undermine the whole point of a durable,
    fail-safe switch."""
    try:
        row = get_kill_switch(name)
        return row.__dict__
    except Exception as exc:  # noqa: BLE001
        log.error("kill_switch_read_failed_failing_safe", name=name, error=str(exc))
        return {
            "name": name,
            "enabled": True,
            "engaged_at": None,
            "engaged_by": None,
            "reason": f"fail-safe: kill-switch backend unreachable ({exc.__class__.__name__})",
            "updated_at": None,
        }


@app.post("/safety/kill-switch/{name}", dependencies=[Depends(_require_manual_fire_auth)])
async def write_kill_switch(name: str, body: KillSwitchWrite) -> dict:
    """Admin-only (reuses the existing manual-fire bearer auth). Engaging or
    releasing the switch is durable immediately - no file, no container-local
    state."""
    row = set_kill_switch(name, body.enabled, body.engaged_by, body.reason)
    return row.__dict__


@app.get("/metrics")
async def metrics() -> Response:
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.get("/patterns", response_model=list[PatternStatus])
async def patterns() -> list[PatternStatus]:
    out = []
    for p in PATTERNS:
        snap = state.snapshot(p.id)
        out.append(PatternStatus(
            pattern_id=p.id,
            description=p.description,
            detect_interval_s=p.detect_interval_s,
            cooldown_s=p.cooldown_s,
            destructive=p.destructive,
            requires_confirm=p.requires_confirm,
            disabled=snap.disabled,
            last_detected_at=_to_dt(snap.last_detected_at),
            last_fixed_at=_to_dt(snap.last_fixed_at),
            fires_in_window=state.fires_in_window(p.id),
        ))
    return out


def _to_dt(ts: float | None):
    if ts is None:
        return None
    from datetime import datetime
    return datetime.fromtimestamp(ts)


@app.post("/manual-fire", dependencies=[Depends(_require_manual_fire_auth)])
async def manual_fire(req: ManualFireRequest) -> dict:
    if req.pattern_id not in PATTERNS_BY_ID:
        raise HTTPException(status_code=404, detail=f"unknown pattern_id: {req.pattern_id}")
    result = scheduler_manual_fire(req.pattern_id, dry_run=req.dry_run)
    return result.model_dump()


@app.post("/diagnose-novel-failure", response_model=DiagnoseNovelFailureResponse)
async def diagnose_novel_failure(req: DiagnoseNovelFailureRequest) -> DiagnoseNovelFailureResponse:
    """The one sanctioned LLM leaf. Never called by the detection/action loops
    themselves - only by a human or an upstream tool that has already
    determined no known pattern matches."""
    try:
        return llm_diagnose(req)
    except RuntimeError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
