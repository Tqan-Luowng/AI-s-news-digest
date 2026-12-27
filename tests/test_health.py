from __future__ import annotations

from datetime import date

from src.health import HealthReport, evaluate, footer, missed_days
from src.models import Health, SourceStatus


def _all_ok_statuses() -> list[SourceStatus]:
    return [
        SourceStatus(source="github", state="ok"),
        SourceStatus(source="hackernews", state="ok"),
        SourceStatus(source="huggingface", state="ok"),
        SourceStatus(
            source="rss",
            state="ok",
            feeds={
                "OpenAI": "ok",
                "DeepMind": "ok",
                "Hugging Face Blog": "ok",
                "Mistral": "ok",
                "Simon Willison": "ok",
            },
        ),
    ]


def test_single_hn_failure_footer_only() -> None:
    statuses = _all_ok_statuses()
    statuses[1] = SourceStatus(source="hackernews", state="error", detail="timeout")
    report, new_health = evaluate(statuses, Health(), llm_fallback=False)

    assert isinstance(report, HealthReport)
    assert report.degraded is False
    assert report.alerts == []
    assert report.reasons == []
    assert new_health.consecutive_failures["hackernews"] == 1
    assert footer(statuses, 0) == "GitHub ✓ · HN ✗ · HF ✓ · RSS ✓"


def test_single_hf_failure_footer_only() -> None:
    statuses = _all_ok_statuses()
    statuses[2] = SourceStatus(source="huggingface", state="error", detail="500")
    report, new_health = evaluate(statuses, Health(), llm_fallback=False)

    assert report.degraded is False
    assert report.alerts == []
    assert new_health.consecutive_failures["huggingface"] == 1
    assert footer(statuses, 0) == "GitHub ✓ · HN ✓ · HF ✗ · RSS ✓"


def test_github_failure_degraded() -> None:
    statuses = _all_ok_statuses()
    statuses[0] = SourceStatus(source="github", state="error", detail="rate limit")
    report, new_health = evaluate(statuses, Health(), llm_fallback=False)

    assert report.degraded is True
    assert len(report.alerts) >= 1
    assert len(report.reasons) >= 1
    assert new_health.consecutive_failures["github"] == 1


def test_two_sources_failed_degraded() -> None:
    statuses = _all_ok_statuses()
    statuses[1] = SourceStatus(source="hackernews", state="error")
    statuses[2] = SourceStatus(source="huggingface", state="error")
    report, _ = evaluate(statuses, Health(), llm_fallback=False)

    assert report.degraded is True
    assert len(report.alerts) >= 1
    assert len(report.reasons) >= 1


def test_all_labs_failed_degraded() -> None:
    statuses = _all_ok_statuses()
    statuses[3] = SourceStatus(
        source="rss",
        state="ok",
        feeds={
            "OpenAI": "error",
            "DeepMind": "error",
            "Hugging Face Blog": "error",
            "Mistral": "error",
            "Simon Willison": "ok",
        },
    )
    report, new_health = evaluate(statuses, Health(), llm_fallback=False)

    assert report.degraded is True
    assert len(report.alerts) >= 1
    assert len(report.reasons) >= 1
    assert new_health.consecutive_failures["rss:OpenAI"] == 1
    assert new_health.consecutive_failures["rss:Simon Willison"] == 0


def test_rss_feed_three_consecutive_failures_alerts_not_red() -> None:
    statuses = _all_ok_statuses()
    statuses[3] = SourceStatus(
        source="rss",
        state="ok",
        feeds={
            "OpenAI": "ok",
            "DeepMind": "ok",
            "Hugging Face Blog": "ok",
            "Mistral": "error",
            "Simon Willison": "ok",
        },
    )
    health = Health()
    r1, health = evaluate(statuses, health, llm_fallback=False)
    assert r1.alerts == [] and r1.degraded is False
    assert health.consecutive_failures["rss:Mistral"] == 1

    r2, health = evaluate(statuses, health, llm_fallback=False)
    assert r2.alerts == [] and r2.degraded is False
    assert health.consecutive_failures["rss:Mistral"] == 2

    r3, health = evaluate(statuses, health, llm_fallback=False)
    assert len(r3.alerts) == 1
    assert "Mistral" in r3.alerts[0]
    assert r3.degraded is False
    assert r3.reasons == []
    assert health.consecutive_failures["rss:Mistral"] == 3


def test_counter_resets_on_ok() -> None:
    health = Health(
        consecutive_failures={
            "hackernews": 2,
            "rss:Mistral": 2,
        }
    )
    statuses = _all_ok_statuses()
    report, new_health = evaluate(statuses, health, llm_fallback=False)

    assert report.degraded is False
    assert report.alerts == []
    assert new_health.consecutive_failures["hackernews"] == 0
    assert new_health.consecutive_failures["rss:Mistral"] == 0
    # Original health object must not be mutated
    assert health.consecutive_failures["hackernews"] == 2


def test_llm_fallback_degraded() -> None:
    statuses = _all_ok_statuses()
    report, _ = evaluate(statuses, Health(), llm_fallback=True)

    assert report.degraded is True
    assert len(report.alerts) >= 1
    assert len(report.reasons) >= 1


def test_all_ok_no_alerts() -> None:
    statuses = _all_ok_statuses()
    report, _ = evaluate(statuses, Health(), llm_fallback=False)

    assert report.degraded is False
    assert report.alerts == []
    assert report.reasons == []


def test_missed_days() -> None:
    assert missed_days(Health(last_completed_date=date(2026, 12, 24)), date(2026, 12, 27)) == 2
    assert missed_days(Health(last_completed_date=date(2026, 12, 26)), date(2026, 12, 27)) == 0
    assert missed_days(Health(last_completed_date=date(2026, 12, 27)), date(2026, 12, 27)) == 0
    assert missed_days(Health(last_completed_date=None), date(2026, 12, 27)) == 0


def test_footer_includes_missed_days() -> None:
    statuses = _all_ok_statuses()
    assert "Lỡ 2 ngày" in footer(statuses, 2)
    assert "Lỡ" not in footer(statuses, 0)
