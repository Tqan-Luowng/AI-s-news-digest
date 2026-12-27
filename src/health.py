from __future__ import annotations

from collections.abc import Collection
from datetime import date

from pydantic import BaseModel

from src.models import Health, Source, SourceStatus

DEFAULT_OFFICIAL_FEEDS: frozenset[str] = frozenset(
    {"OpenAI", "DeepMind", "Hugging Face Blog", "Mistral"}
)

_SOURCE_ORDER: tuple[Source, ...] = ("github", "hackernews", "huggingface", "rss")
_SOURCE_LABELS: dict[Source, str] = {
    "github": "GitHub",
    "hackernews": "HN",
    "huggingface": "HF",
    "rss": "RSS",
}
_RSS_CONSECUTIVE_ALERT_THRESHOLD = 3


class HealthReport(BaseModel):
    alerts: list[str]
    degraded: bool
    reasons: list[str]


def evaluate(
    statuses: list[SourceStatus],
    health: Health,
    *,
    llm_fallback: bool,
    official_feeds: Collection[str] | None = None,
) -> tuple[HealthReport, Health]:
    """Evaluate source statuses and update consecutive failure counters."""
    counts = dict(health.consecutive_failures)
    alerts: list[str] = []
    reasons: list[str] = []
    degraded = False

    official_lower = {
        name.lower() for name in (DEFAULT_OFFICIAL_FEEDS if official_feeds is None else official_feeds)
    }

    failed_sources: list[Source] = []
    rss_status: SourceStatus | None = None

    for status in statuses:
        if status.state == "error":
            counts[status.source] = counts.get(status.source, 0) + 1
            if status.source not in failed_sources:
                failed_sources.append(status.source)
        else:
            counts[status.source] = 0

        if status.source == "rss":
            rss_status = status
            for feed_name, feed_state in status.feeds.items():
                key = f"rss:{feed_name}"
                if feed_state == "error":
                    counts[key] = counts.get(key, 0) + 1
                    if counts[key] >= _RSS_CONSECUTIVE_ALERT_THRESHOLD:
                        alerts.append(f"Feed RSS {feed_name} lỗi {counts[key]} lần liên tiếp.")
                else:
                    counts[key] = 0

    def _add_degraded(message: str) -> None:
        nonlocal degraded
        degraded = True
        alerts.append(message)
        reasons.append(message)

    if "github" in failed_sources:
        _add_degraded("Nguồn GitHub gặp lỗi.")

    if rss_status is not None:
        all_labs_failed = False
        if rss_status.state == "error":
            all_labs_failed = True
        elif rss_status.feeds:
            official_states = [
                state for name, state in rss_status.feeds.items() if name.lower() in official_lower
            ]
            if official_states and all(state == "error" for state in official_states):
                all_labs_failed = True
        if all_labs_failed:
            _add_degraded("Tất cả feed lab chính thức đều gặp lỗi.")

    if len(failed_sources) >= 2:
        labels = ", ".join(_SOURCE_LABELS[src] for src in failed_sources)
        _add_degraded(f"Có {len(failed_sources)} nguồn gặp lỗi: {labels}.")

    if llm_fallback:
        _add_degraded("LLM gặp sự cố, phải dùng chế độ dự phòng.")

    new_health = Health(
        consecutive_failures=counts,
        last_completed_date=health.last_completed_date,
    )
    return HealthReport(alerts=alerts, degraded=degraded, reasons=reasons), new_health


def footer(statuses: list[SourceStatus], missed_days: int) -> str:
    """Format status footer, e.g. 'GitHub ✓ · HN ✓ · HF ✗ · RSS ✓ · Lỡ 2 ngày'."""
    by_source = {status.source: status for status in statuses}
    parts: list[str] = []
    for source in _SOURCE_ORDER:
        if source in by_source:
            mark = "✗" if by_source[source].state == "error" else "✓"
            parts.append(f"{_SOURCE_LABELS[source]} {mark}")
    if missed_days > 0:
        parts.append(f"Lỡ {missed_days} ngày")
    return " · ".join(parts)


def missed_days(health: Health, today: date) -> int:
    """Number of full days missed between last completed run and today."""
    if health.last_completed_date is None:
        return 0
    return max(0, (today - health.last_completed_date).days - 1)
