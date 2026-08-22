"""Prometheus metrics - code-first, no LLM involved."""
from prometheus_client import Counter, Gauge, Histogram

selfheal_detections_total = Counter(
    "selfheal_detections_total", "Total detection loop runs that FIRED", ["pattern"]
)
selfheal_actions_total = Counter(
    "selfheal_actions_total", "Total fix actions attempted", ["pattern", "result"]
)
selfheal_detection_duration_seconds = Histogram(
    "selfheal_detection_duration_seconds", "Detection function latency", ["pattern"]
)
selfheal_pattern_disabled = Gauge(
    "selfheal_pattern_disabled", "1 if auto-fix disabled for pattern due to escalation", ["pattern"]
)
selfheal_llm_cost_usd_total = Counter(
    "selfheal_llm_cost_usd_total", "Cumulative estimated USD spent on diagnose-novel-failure calls"
)
