"""10 pytest cases: pattern detection, happy-path fix, cooldown, escalation,
kill-switch, destructive/requires-confirm guardrails, and the LLM cost cap.
"""
from __future__ import annotations

from unittest.mock import patch

import pytest

from app import scheduler as scheduler_mod
from app.models import ActionOutcome, ActionResult, DetectionResult
from app.patterns import PATTERNS, PATTERNS_BY_ID


def _fake_pattern(pattern_id="test_pattern", cooldown_s=900, destructive=False, requires_confirm=False,
                   detect_fired=True, fix_outcome=ActionOutcome.fixed):
    from app.patterns import Pattern

    def detect():
        return DetectionResult(fired=detect_fired, pattern_id=pattern_id, detail={})

    def fix(det):
        return ActionResult(pattern_id=pattern_id, outcome=fix_outcome, detail={})

    return Pattern(pattern_id, "test pattern", 60, cooldown_s, destructive, requires_confirm, detect, fix)


# 1. Registry sanity - every pattern has a unique id and callable detect/fix.
def test_all_patterns_registered_uniquely():
    ids = [p.id for p in PATTERNS]
    assert len(ids) == len(set(ids)) == 10
    for p in PATTERNS:
        assert callable(p.detect) and callable(p.fix)


# 2. readyz_503 detection fires when a blackbox probe is failing.
def test_readyz_503_detects_failing_probe():
    from app.patterns import _detect_readyz_503

    fake_result = [{"metric": {"instance": "stolution-founder-wizard:9090"}, "value": ["1700000000", "0"]}]
    with patch("app.patterns.ig.prometheus_query", return_value=fake_result):
        det = _detect_readyz_503()
    assert det.fired is True
    assert det.detail["failing_targets"] == ["stolution-founder-wizard:9090"]


# 3. readyz_503 happy-path fix restarts the matching container.
def test_readyz_503_fix_restarts_container():
    from app.patterns import _fix_readyz_503

    det = DetectionResult(fired=True, pattern_id="readyz_503",
                           detail={"failing_targets": ["stolution-founder-wizard:9090"]})
    with patch("app.patterns.ig.docker_container_status", return_value="running"), \
         patch("app.patterns.ig.docker_restart") as mock_restart, \
         patch("app.patterns.ig.alertmanager_post"):
        result = _fix_readyz_503(det)
    mock_restart.assert_called_once_with("stolution-founder-wizard")
    assert result.outcome == ActionOutcome.fixed


# 4. disk_usage_high fires above the 85% threshold, not below it.
def test_disk_usage_threshold():
    from app.patterns import _detect_disk_usage

    with patch("app.patterns.ig.prometheus_query", return_value=[{"value": ["t", "90.5"]}]):
        det = _detect_disk_usage()
    assert det.fired is True and det.detail["pct_used"] == 90.5

    with patch("app.patterns.ig.prometheus_query", return_value=[{"value": ["t", "40.0"]}]):
        det = _detect_disk_usage()
    assert det.fired is False


# 5. vault_sealed happy-path fix alerts (not auto-unseal) when no unseal key is configured.
def test_vault_sealed_alerts_when_no_unseal_key_configured():
    from app.patterns import _fix_vault_sealed

    det = DetectionResult(fired=True, pattern_id="vault_sealed", detail={"sealed": True})
    with patch("app.patterns.ig.kubectl") as mock_kubectl, patch("app.patterns.ig.alertmanager_post") as mock_alert:
        mock_kubectl.return_value.stdout = ""
        result = _fix_vault_sealed(det)
    assert result.outcome == ActionOutcome.alerted
    mock_alert.assert_called_once()


# 6. cooldown: a second fire within cooldown_s is skipped.
def test_cooldown_blocks_repeat_fix():
    p = _fake_pattern(cooldown_s=900)
    det = DetectionResult(fired=True, pattern_id=p.id, detail={})

    first = scheduler_mod._run_guardrails_and_fix(p, det)
    assert first.outcome == ActionOutcome.fixed

    second = scheduler_mod._run_guardrails_and_fix(p, det)
    assert second.outcome == ActionOutcome.skipped_cooldown


# 7. escalation: 3 fires within the window disables auto-fix and the 4th is skipped_disabled.
def test_escalation_disables_after_three_fires(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "default_cooldown_seconds", 0)
    monkeypatch.setattr(settings, "escalation_fire_threshold", 3)
    p = _fake_pattern(cooldown_s=0)
    det = DetectionResult(fired=True, pattern_id=p.id, detail={})

    r1 = scheduler_mod._run_guardrails_and_fix(p, det)
    r2 = scheduler_mod._run_guardrails_and_fix(p, det)
    r3 = scheduler_mod._run_guardrails_and_fix(p, det)
    r4 = scheduler_mod._run_guardrails_and_fix(p, det)

    assert [r1.outcome, r2.outcome, r3.outcome] == [ActionOutcome.fixed] * 3
    assert r4.outcome == ActionOutcome.skipped_disabled
    assert scheduler_mod.state.is_disabled(p.id) is True


# 8. kill switch: when active, no pattern is fixed regardless of cooldown/escalation state.
def test_kill_switch_blocks_all_fixes(monkeypatch):
    p = _fake_pattern()
    det = DetectionResult(fired=True, pattern_id=p.id, detail={})
    monkeypatch.setattr(scheduler_mod.state, "kill_switch_active", lambda: True)
    result = scheduler_mod._run_guardrails_and_fix(p, det)
    assert result.outcome == ActionOutcome.skipped_killswitch


# 9. requires_confirm patterns (e.g. cf_access_token_expired) never auto-execute the
#    mutating action - they always resolve to skipped_no_confirm even when detected.
def test_requires_confirm_pattern_never_auto_fixes():
    p = _fake_pattern(requires_confirm=True, fix_outcome=ActionOutcome.alerted)
    det = DetectionResult(fired=True, pattern_id=p.id, detail={})
    result = scheduler_mod._run_guardrails_and_fix(p, det)
    assert result.outcome == ActionOutcome.skipped_no_confirm

    # Same guarantee for the real cf_access_token_expired pattern in the registry.
    real = PATTERNS_BY_ID["cf_access_token_expired"]
    assert real.requires_confirm is True


# 10. LLM cost cap: /diagnose-novel-failure refuses to call out once the hourly cap is hit.
def test_llm_diagnose_cost_cap_blocks_call(monkeypatch):
    from app import llm_diagnose
    from app.config import settings
    from app.models import DiagnoseNovelFailureRequest

    monkeypatch.setattr(settings, "llm_cost_cap_usd_per_hour", 0.02)
    monkeypatch.setattr(settings, "openrouter_api_key", "fake-key")
    llm_diagnose._spend_window.clear()
    llm_diagnose._record_spend(0.02)  # already at cap

    with pytest.raises(RuntimeError, match="cost cap"):
        llm_diagnose.diagnose(DiagnoseNovelFailureRequest(signature="weird error"))
