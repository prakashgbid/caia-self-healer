"""The ONE sanctioned LLM leaf in this service: /diagnose-novel-failure.

Per code-first-ai-only-for-decisions: the LLM never decides WHETHER to act
and never executes an action. It only returns a human-readable diagnosis and
a suggested_pattern_match string for a human (or a future code-defined
pattern) to act on. Called only when no known pattern matched.

Uses OpenRouter (already-provisioned key, per E1 hybrid stack / stolution
reuse doctrine) with a Haiku-class model, function-call style (structured
JSON out). Hard cost cap enforced in code BEFORE the call, never by the LLM.
"""
from __future__ import annotations

import threading
import time

import httpx
import structlog

from .config import settings
from .metrics import selfheal_llm_cost_usd_total
from .models import DiagnoseNovelFailureRequest, DiagnoseNovelFailureResponse

log = structlog.get_logger(__name__)

_lock = threading.Lock()
_spend_window: list[tuple[float, float]] = []  # (timestamp, cost_usd)

# Conservative flat per-call estimate for a short Haiku-class completion
# (~400 output tokens + short prompt). Real cost cap enforcement uses this
# estimate BEFORE calling out, so we never exceed budget even if the actual
# invoice lags.
_ESTIMATED_COST_PER_CALL_USD = 0.01


def _spend_last_hour() -> float:
    now = time.time()
    with _lock:
        global _spend_window
        _spend_window = [(t, c) for t, c in _spend_window if t >= now - 3600]
        return sum(c for _, c in _spend_window)


def _record_spend(cost: float) -> None:
    with _lock:
        _spend_window.append((time.time(), cost))
    selfheal_llm_cost_usd_total.inc(cost)


def cost_cap_available() -> bool:
    return (_spend_last_hour() + _ESTIMATED_COST_PER_CALL_USD) <= settings.llm_cost_cap_usd_per_hour


def diagnose(req: DiagnoseNovelFailureRequest) -> DiagnoseNovelFailureResponse:
    if not cost_cap_available():
        raise RuntimeError(
            f"LLM cost cap ${settings.llm_cost_cap_usd_per_hour}/hr reached "
            f"(spent ${_spend_last_hour():.2f} in the last hour) - diagnose-novel-failure is code-gated off, "
            f"not an LLM decision."
        )
    if not settings.openrouter_api_key:
        raise RuntimeError("openrouter_api_key not configured - cannot call diagnose-novel-failure")

    known_patterns = [
        "readyz_503", "pg_pool_exhausted", "kafka_lag_high", "disk_usage_high", "vault_sealed",
        "matrix_task_pending", "caia_slice_sf105_loop", "planner_ingress_kafka_bootstrap_fail",
        "github_runner_offline", "cf_access_token_expired",
    ]
    system = (
        "You are a narrow diagnostic function for an infra self-healer, not an autonomous operator. "
        "Given a failure signature, respond ONLY with a compact JSON object: "
        '{"diagnosis": "<one paragraph>", "suggested_pattern_match": "<one of the known pattern ids or null>", '
        '"confidence": <0..1 float>}. '
        f"Known pattern ids: {known_patterns}. Never suggest or describe an executable action - "
        "that decision is made by code, not you."
    )
    resp = httpx.post(
        "https://openrouter.ai/api/v1/chat/completions",
        headers={"Authorization": f"Bearer {settings.openrouter_api_key}", "Content-Type": "application/json"},
        json={
            "model": settings.llm_model,
            "max_tokens": settings.llm_max_tokens,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": f"Failure signature:\n{req.signature}\n\nContext: {req.context}"},
            ],
            "response_format": {"type": "json_object"},
        },
        timeout=30,
    )
    resp.raise_for_status()
    data = resp.json()
    content = data["choices"][0]["message"]["content"]

    import json as _json
    parsed = _json.loads(content)

    usage = data.get("usage", {})
    cost = usage.get("total_cost") or _ESTIMATED_COST_PER_CALL_USD
    _record_spend(float(cost))

    return DiagnoseNovelFailureResponse(
        diagnosis=parsed.get("diagnosis", ""),
        suggested_pattern_match=parsed.get("suggested_pattern_match"),
        confidence=float(parsed.get("confidence", 0.0)),
        cost_usd=float(cost),
        model=settings.llm_model,
    )
