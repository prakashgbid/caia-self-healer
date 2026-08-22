import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from app.state import StateStore


@pytest.fixture(autouse=True)
def fresh_state(monkeypatch):
    """Every test gets an isolated StateStore so cooldown/escalation counters
    never leak between tests."""
    import app.scheduler as scheduler_mod
    import app.state as state_mod

    fresh = StateStore()
    monkeypatch.setattr(state_mod, "state", fresh)
    monkeypatch.setattr(scheduler_mod, "state", fresh)
    yield fresh


@pytest.fixture(autouse=True)
def no_kill_switch(monkeypatch, tmp_path):
    """STOL-6987 fixed 2026-08-22: the Postgres-backed kill switch replaced
    the legacy file marker, but this fixture only ever stubbed the file
    path. state.kill_switch_active() now always calls the DB-backed
    safety_service.get_kill_switch(), which fails SAFE (paused) whenever
    Postgres/Redis are unreachable -- true in any sandbox or CI runner
    without those services wired up, silently failing every fix-path test.
    Stub the StateStore method directly so unit tests exercise pattern
    logic without needing a live Postgres/Redis."""
    import app.state as state_mod
    from app.config import settings
    monkeypatch.setattr(settings, "kill_switch_file", str(tmp_path / "autofactory.paused"))
    monkeypatch.setattr(state_mod.StateStore, "kill_switch_active", lambda self: False)
    yield


@pytest.fixture(autouse=True)
def stub_audit(monkeypatch):
    """Never touch real Kafka/Postgres during tests."""
    import app.audit as audit_mod
    monkeypatch.setattr(audit_mod, "record", lambda *a, **k: None)
    monkeypatch.setattr(audit_mod, "latest_snapshot", lambda *a, **k: None)
    yield


@pytest.fixture(autouse=True)
def stub_alerting(monkeypatch):
    import app.integrations as ig
    monkeypatch.setattr(ig, "alertmanager_post", lambda *a, **k: None)
    monkeypatch.setattr(ig, "discord_direct", lambda *a, **k: None)
    yield
