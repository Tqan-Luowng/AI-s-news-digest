from datetime import UTC, date, datetime
from pathlib import Path

from src.build import build
from src.config import load_secrets, load_settings
from src.http import Http
from src.models import CollectResult, NewsItem, Outbox, OutboxMessage, SourceStatus
from src.state import Store


def _cfg():
    return load_settings(Path("config/sources.yaml"))


def _http():
    return Http(sleep=lambda _: None)


def _item(
    id: str,
    pool: str = "new_repo",
    source: str = "github",
    category: str = "repo",
    score: float = 10.0,
    is_official: bool = False,
    published_at: datetime | None = None,
) -> NewsItem:
    return NewsItem(
        id=id,
        canonical_url=f"https://example.com/{pool}/{id}",
        title=f"Item {id}",
        source=source,  # type: ignore[arg-type]
        category=category,  # type: ignore[arg-type]
        pool=pool,  # type: ignore[arg-type]
        description=f"Description for {id}",
        rank_score=score,
        is_official=is_official,
        published_at=published_at or datetime(2026, 12, 27, 20, 0, tzinfo=UTC),
    )


def _dir_digest(path: Path) -> dict[str, bytes]:
    if not path.exists():
        return {}
    return {
        str(p.relative_to(path)): p.read_bytes()
        for p in sorted(path.rglob("*"))
        if p.is_file()
    }


def test_a3_one_collector_raises_pipeline_continues(tmp_path):
    now = datetime(2026, 12, 27, 22, 17, tzinfo=UTC)

    def hackernews_boom(cfg, http, dt):
        raise RuntimeError("HN timeout")

    def rss_ok(cfg, http, dt):
        return CollectResult(
            items=[_item("r1", pool="lab", source="rss", category="news", is_official=True)],
            statuses=[SourceStatus(source="rss", state="ok", feeds={"OpenAI": "ok"})],
        )

    store = Store(tmp_path / "data")
    report = build(
        _cfg(),
        load_secrets({}),
        store,
        _http(),
        now,
        llm=None,
        collectors=[hackernews_boom, rss_ok],
    )
    assert not report.skipped
    assert not report.resumed
    assert report.outbox is not None
    assert any(s.source == "hackernews" and s.state == "error" for s in report.statuses)
    assert any(s.source == "rss" and s.state == "ok" for s in report.statuses)
    assert any(m.kind == "digest" for m in report.outbox.messages)


def test_a7_second_run_same_day_skips(tmp_path):
    now = datetime(2026, 12, 27, 22, 17, tzinfo=UTC)
    run_date = date(2026, 12, 28)
    data_dir = tmp_path / "data"
    store = Store(data_dir)
    store.save_outbox(
        Outbox(
            run_date=run_date,
            messages=[
                OutboxMessage(
                    index=0,
                    kind="digest",
                    payload={"embeds": [], "allowed_mentions": {"parse": []}},
                    item_ids=["a"],
                    history=[],
                    status="sent",
                    sent_at=now,
                )
            ],
        )
    )
    before = _dir_digest(data_dir)
    calls = 0

    def collector(cfg, http, dt):
        nonlocal calls
        calls += 1
        return CollectResult(items=[], statuses=[])

    report = build(
        _cfg(),
        load_secrets({}),
        store,
        _http(),
        now,
        llm=None,
        collectors=[collector],
    )
    assert report.skipped is True
    assert report.resumed is False
    assert calls == 0
    assert _dir_digest(data_dir) == before


def test_review1_cron_times_same_vn_date(tmp_path):
    first_now = datetime(2026, 12, 27, 22, 17, tzinfo=UTC)
    second_now = datetime(2026, 12, 27, 23, 17, tzinfo=UTC)
    store = Store(tmp_path / "data")

    def rss_ok(cfg, http, dt):
        return CollectResult(
            items=[_item("r1", pool="lab", source="rss", category="news", is_official=True)],
            statuses=[SourceStatus(source="rss", state="ok", feeds={"OpenAI": "ok"})],
        )

    rep1 = build(_cfg(), load_secrets({}), store, _http(), first_now, llm=None, collectors=[rss_ok])
    assert rep1.outbox is not None
    assert rep1.outbox.run_date == date(2026, 12, 28)

    # Mark sent like `send` would
    rep1.outbox.messages[0].status = "sent"
    rep1.outbox.messages[0].sent_at = first_now
    store.save_outbox(rep1.outbox)

    rep2 = build(_cfg(), load_secrets({}), store, _http(), second_now, llm=None, collectors=[rss_ok])
    assert rep2.skipped is True


def test_resume_pending_does_not_collect(tmp_path):
    now = datetime(2026, 12, 27, 22, 17, tzinfo=UTC)
    store = Store(tmp_path / "data")
    store.save_outbox(
        Outbox(
            run_date=date(2026, 12, 28),
            messages=[
                OutboxMessage(
                    index=0,
                    kind="digest",
                    payload={"embeds": [], "allowed_mentions": {"parse": []}},
                    item_ids=["x"],
                    history=[],
                    status="pending",
                )
            ],
        )
    )
    calls = 0

    def collector(cfg, http, dt):
        nonlocal calls
        calls += 1
        return CollectResult(items=[], statuses=[])

    report = build(_cfg(), load_secrets({}), store, _http(), now, llm=None, collectors=[collector])
    assert report.skipped is False
    assert report.resumed is True
    assert calls == 0


def test_candidates_include_rejected_items(tmp_path):
    now = datetime(2026, 12, 27, 22, 17, tzinfo=UTC)
    data_dir = tmp_path / "data"
    store = Store(data_dir)
    many = [_item(f"g{i}", score=float(i)) for i in range(18)]

    def gh_ok(cfg, http, dt):
        return CollectResult(items=many, statuses=[SourceStatus(source="github", state="ok")])

    report = build(_cfg(), load_secrets({}), store, _http(), now, llm=None, collectors=[gh_ok])
    assert report.outbox is not None
    cand_file = data_dir / "candidates" / "2026-12-28.json"
    assert cand_file.exists()
    text = cand_file.read_text(encoding="utf-8")
    # Every item including items beyond max_items=10 and pool limit 15 is preserved
    for i in range(18):
        assert f'"g{i}"' in text


def test_degraded_puts_alert_first(tmp_path):
    now = datetime(2026, 12, 27, 22, 17, tzinfo=UTC)
    store = Store(tmp_path / "data")

    def gh_err(cfg, http, dt):
        return CollectResult(items=[], statuses=[SourceStatus(source="github", state="error", detail="500")])

    def rss_ok(cfg, http, dt):
        return CollectResult(
            items=[_item("r1", pool="lab", source="rss", category="news", is_official=True)],
            statuses=[SourceStatus(source="rss", state="ok", feeds={"OpenAI": "ok"})],
        )

    report = build(_cfg(), load_secrets({}), store, _http(), now, llm=None, collectors=[gh_err, rss_ok])
    assert report.outbox is not None
    assert report.outbox.degraded is True
    assert report.outbox.messages[0].kind == "alert"
    assert report.outbox.messages[0].index == 0
    assert report.outbox.messages[1].kind == "digest"
    assert report.outbox.messages[1].index == 1


def test_no_items_creates_notice_message(tmp_path):
    now = datetime(2026, 12, 27, 22, 17, tzinfo=UTC)
    store = Store(tmp_path / "data")

    def rss_empty(cfg, http, dt):
        return CollectResult(items=[], statuses=[SourceStatus(source="rss", state="empty", feeds={"OpenAI": "empty"})])

    report = build(_cfg(), load_secrets({}), store, _http(), now, llm=None, collectors=[rss_empty])
    assert report.outbox is not None
    assert report.outbox.degraded is False
    assert len(report.outbox.messages) == 1
    assert report.outbox.messages[0].kind == "notice"
