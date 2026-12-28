from datetime import UTC, date, datetime
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from src.config import item_id, load_secrets, load_settings, local_date
from src.models import (
    Cluster,
    CollectResult,
    DigestEntry,
    Health,
    HistoryEntry,
    NewsItem,
    Outbox,
    OutboxMessage,
    Selection,
    SourceStatus,
    StarPoint,
    Summary,
)


def test_defaults():
    s = load_settings(Path("config/sources.yaml"))
    assert (
        s.timezone,
        s.llm.model,
        s.llm.fallback_model,
        s.github.rising_min_delta,
        s.digest.max_items,
    ) == (
        "Asia/Ho_Chi_Minh",
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
        30,
        10,
    )
    assert s.github.new_repo_days == 30
    assert s.github.new_repo_min_stars == 100
    assert s.github.watchlist_max == 300
    assert s.github.topics == [
        "llm",
        "ai-agent",
        "mcp",
        "rag",
        "inference",
        "developer-tools",
    ]
    assert s.github.watch == []
    assert s.hackernews.min_points == 80
    assert s.hackernews.hours == 48
    assert s.hackernews.keywords == ["AI", "LLM", "agent", "compiler"]
    assert s.digest.dedup_days == 30
    assert len(s.rss.feeds) == 5
    assert [f.official for f in s.rss.feeds] == [True, True, True, True, False]
    assert all(f.url.startswith("https://") for f in s.rss.feeds)


def test_unknown_key_rejected(tmp_path):
    raw = yaml.safe_load(Path("config/sources.yaml").read_text(encoding="utf-8"))
    raw["unknown_top_key"] = 123
    cfg_path = tmp_path / "sources.yaml"
    cfg_path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    with pytest.raises(ValidationError):
        load_settings(cfg_path)


def test_unknown_nested_key_rejected(tmp_path):
    raw = yaml.safe_load(Path("config/sources.yaml").read_text(encoding="utf-8"))
    raw["github"]["typo_key"] = 999
    cfg_path = tmp_path / "sources.yaml"
    cfg_path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    with pytest.raises(ValidationError):
        load_settings(cfg_path)


def test_pool_validated():
    with pytest.raises(ValidationError):
        NewsItem(
            id="abc123456789",
            canonical_url="https://example.com",
            title="Example",
            source="rss",
            category="news",
            pool="x",  # type: ignore[arg-type]
        )


def test_local_date_vn():
    assert local_date(
        datetime(2026, 12, 27, 23, 17, tzinfo=UTC), "Asia/Ho_Chi_Minh"
    ) == date(2026, 12, 28)
    assert local_date(
        datetime(2026, 12, 27, 16, 59, tzinfo=UTC), "Asia/Ho_Chi_Minh"
    ) == date(2026, 12, 27)
    assert local_date(
        datetime(2026, 12, 27, 17, 0, tzinfo=UTC), "Asia/Ho_Chi_Minh"
    ) == date(2026, 12, 28)


def test_local_date_rejects_naive_datetime():
    with pytest.raises(ValueError):
        local_date(datetime(2026, 12, 27, 23, 17), "Asia/Ho_Chi_Minh")


def test_secrets_optional():
    empty = load_secrets({})
    assert empty.discord_webhook_url is None
    assert empty.gemini_api_key is None
    assert empty.github_token is None

    blank = load_secrets(
        {"DISCORD_WEBHOOK_URL": "", "GEMINI_API_KEY": "   ", "GITHUB_TOKEN": ""}
    )
    assert blank.discord_webhook_url is None
    assert blank.gemini_api_key is None
    assert blank.github_token is None

    populated = load_secrets(
        {
            "DISCORD_WEBHOOK_URL": "https://discord.com/api/webhooks/1/tok",
            "GEMINI_API_KEY": "gem-key",
            "GITHUB_TOKEN": "gh-tok",
        }
    )
    assert populated.discord_webhook_url == "https://discord.com/api/webhooks/1/tok"
    assert populated.gemini_api_key == "gem-key"
    assert populated.github_token == "gh-tok"
    assert "gem-key" not in repr(populated)
    assert "gh-tok" not in repr(populated)
    assert "discord.com/api/webhooks/1/tok" not in repr(populated)


def test_item_id_deterministic_12_hex():
    first = item_id("https://github.com/foo/bar")
    second = item_id("https://github.com/foo/bar")
    other = item_id("https://github.com/foo/baz")
    assert first == second
    assert first != other
    assert len(first) == 12
    assert all(c in "0123456789abcdef" for c in first)


def test_models_roundtrip_and_defaults():
    now = datetime(2026, 12, 27, 22, 17, tzinfo=UTC)
    item = NewsItem(
        id=item_id("https://github.com/org/repo"),
        canonical_url="https://github.com/org/repo",
        title="org/repo",
        source="github",
        category="repo",
        pool="new_repo",
    )
    status = SourceStatus(source="github", state="ok")
    collected = CollectResult(items=[item], statuses=[status])
    assert collected.statuses[0].feeds == {}

    cluster = Cluster(primary_id=item.id, member_ids=[item.id])
    selection = Selection(selected_ids=[item.id], clusters=[cluster])
    assert selection.already_sent_ids == []

    summary = Summary(
        item_id=item.id,
        summary_vi="Tom tat",
        evidence_quote="A valid evidence quote here",
    )
    assert summary.why_vi is None

    entry = DigestEntry(
        item=item,
        summary_vi=summary.summary_vi,
        why_vi=None,
        ai_summarized=True,
    )
    hist = HistoryEntry(
        url=item.canonical_url,
        title=item.title,
        source=item.source,
        sent_date=date(2026, 12, 28),
    )
    msg = OutboxMessage(
        index=0,
        kind="digest",
        payload={"embeds": [], "allowed_mentions": {"parse": []}},
        item_ids=[item.id],
        history=[hist],
    )
    assert msg.status == "pending"
    assert msg.sent_at is None

    outbox = Outbox(run_date=date(2026, 12, 28), messages=[msg])
    assert outbox.degraded is False
    assert outbox.reasons == []
    assert Outbox.model_validate_json(outbox.model_dump_json()) == outbox

    health = Health()
    assert health.consecutive_failures == {}
    assert health.last_completed_date is None

    pt = StarPoint(ts=now, stars=123)
    assert pt.stars == 123
    assert entry.ai_summarized is True


def test_outbox_legacy_json_defaults_mode_and_request_id():
    o = Outbox.model_validate({"run_date": "2026-12-28", "messages": []})
    assert o.mode == "daily"
    assert o.request_id is None


def test_outbox_invalid_mode_rejected():
    with pytest.raises(ValidationError):
        Outbox.model_validate(
            {"run_date": "2026-12-28", "mode": "invalid", "messages": []}
        )


def test_more_settings_loaded():
    s = load_settings(Path("config/sources.yaml"))
    assert (s.more.max_items, s.more.hn_min_points, s.more.lookback_hours) == (5, 40, 96)
