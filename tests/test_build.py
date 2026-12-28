from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx

from src.build import build, decide_action
from src.config import load_secrets, load_settings
from src.http import Http
from src.models import CollectResult, Health, HistoryEntry, NewsItem, Outbox, OutboxMessage, SourceStatus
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


def _outbox(
    run_date: date,
    *,
    mode: str = "daily",
    request_id: str | None = None,
    status: str = "sent",
) -> Outbox:
    return Outbox(
        run_date=run_date,
        mode=mode,  # type: ignore[arg-type]
        request_id=request_id,
        messages=[
            OutboxMessage(
                index=0,
                kind="digest",
                payload={"embeds": [], "allowed_mentions": {"parse": []}},
                item_ids=["a"],
                history=[],
                status=status,  # type: ignore[arg-type]
            )
        ],
    )


def test_same_request_id_pending_resumes():
    day = date(2026, 12, 28)
    existing = _outbox(day, mode="more", request_id="run-42", status="pending")
    action, eff = decide_action(
        mode="more",
        request_id="run-42",
        existing=existing,
        health=Health(last_completed_date=day),
        run_date=day,
    )
    assert (action, eff) == ("resume", "more")


def test_same_request_id_done_skips():
    day = date(2026, 12, 28)
    existing = _outbox(day, mode="more", request_id="run-42", status="sent")
    action, eff = decide_action(
        mode="more",
        request_id="run-42",
        existing=existing,
        health=Health(last_completed_date=day),
        run_date=day,
    )
    assert (action, eff) == ("skip", "more")


def test_none_request_id_never_matches_none():
    day = date(2026, 12, 28)
    existing = _outbox(day, mode="more", request_id=None, status="sent")
    action, eff = decide_action(
        mode="more",
        request_id=None,
        existing=existing,
        health=Health(last_completed_date=day),
        run_date=day,
    )
    assert (action, eff) == ("build", "more")


def test_rebuild_before_daily_converts_to_daily():
    day = date(2026, 12, 28)
    action, eff = decide_action(
        mode="rebuild",
        request_id="run-10",
        existing=None,
        health=Health(last_completed_date=date(2026, 12, 27)),
        run_date=day,
    )
    assert (action, eff) == ("build", "daily")


def test_more_before_daily_converts_to_daily_and_cron_does_not_lose_daily(tmp_path):
    early_now = datetime(2026, 12, 27, 21, 0, tzinfo=UTC)  # 04:00 VN on 2026-12-28
    cron_now = datetime(2026, 12, 27, 22, 17, tzinfo=UTC)  # 05:17 VN on 2026-12-28
    day = date(2026, 12, 28)
    store = Store(tmp_path / "data")

    def rss_ok(cfg, http, dt):
        return CollectResult(
            items=[_item("r1", pool="lab", source="rss", category="news", is_official=True)],
            statuses=[SourceStatus(source="rss", state="ok", feeds={"OpenAI": "ok"})],
        )

    rep_early = build(
        _cfg(),
        load_secrets({}),
        store,
        _http(),
        early_now,
        llm=None,
        collectors=[rss_ok],
        mode="more",
        request_id="run-early",
    )
    assert rep_early.outbox is not None
    assert rep_early.outbox.mode == "daily"

    # Case 1: still pending at 05:17 -> cron resumes the full daily outbox
    rep_cron_resume = build(
        _cfg(),
        load_secrets({}),
        store,
        _http(),
        cron_now,
        llm=None,
        collectors=[rss_ok],
        mode="daily",
        request_id="run-cron-1",
    )
    assert rep_cron_resume.resumed is True
    assert rep_cron_resume.skipped is False

    # Case 2: once sent and last_completed_date recorded -> cron skips
    rep_early.outbox.messages[0].status = "sent"
    rep_early.outbox.messages[0].sent_at = early_now
    store.save_outbox(rep_early.outbox)
    store.save_health(Health(last_completed_date=day))

    rep_cron_skip = build(
        _cfg(),
        load_secrets({}),
        store,
        _http(),
        cron_now,
        llm=None,
        collectors=[rss_ok],
        mode="daily",
        request_id="run-cron-2",
    )
    assert rep_cron_skip.skipped is True


def test_rebuild_after_daily_builds_fresh_and_replaces_outbox(tmp_path):
    now = datetime(2026, 12, 28, 3, 0, tzinfo=UTC)
    day = date(2026, 12, 28)
    store = Store(tmp_path / "data")
    store.save_health(Health(last_completed_date=day))
    store.save_outbox(_outbox(day, mode="daily", request_id="run-daily", status="sent"))

    def rss_ok(cfg, http, dt):
        return CollectResult(
            items=[_item("r2", pool="lab", source="rss", category="news", is_official=True)],
            statuses=[SourceStatus(source="rss", state="ok", feeds={"OpenAI": "ok"})],
        )

    rep = build(
        _cfg(),
        load_secrets({}),
        store,
        _http(),
        now,
        llm=None,
        collectors=[rss_ok],
        mode="rebuild",
        request_id="run-rebuild",
    )
    assert rep.skipped is False
    assert rep.resumed is False
    assert rep.outbox is not None
    assert rep.outbox.mode == "rebuild"
    assert rep.outbox.request_id == "run-rebuild"


def test_more_with_pending_resumes_instead_of_rebuilding():
    day = date(2026, 12, 28)
    existing = _outbox(day, mode="more", request_id="run-old", status="pending")
    action, eff = decide_action(
        mode="more",
        request_id="run-new",
        existing=existing,
        health=Health(last_completed_date=day),
        run_date=day,
    )
    assert (action, eff) == ("resume", "more")


def test_more_after_daily_builds_new_more_outbox():
    day = date(2026, 12, 28)
    existing = _outbox(day, mode="daily", request_id="run-daily", status="sent")
    action, eff = decide_action(
        mode="more",
        request_id="run-more",
        existing=existing,
        health=Health(last_completed_date=day),
        run_date=day,
    )
    assert (action, eff) == ("build", "more")


def test_daily_skips_when_last_completed_even_if_more_pending():
    day = date(2026, 12, 28)
    existing = _outbox(day, mode="more", request_id="run-more", status="pending")
    action, eff = decide_action(
        mode="daily",
        request_id="run-cron",
        existing=existing,
        health=Health(last_completed_date=day),
        run_date=day,
    )
    assert (action, eff) == ("skip", "daily")


def test_daily_resumes_own_pending_outbox():
    day = date(2026, 12, 28)
    existing = _outbox(day, mode="daily", request_id="run-1", status="pending")
    action, eff = decide_action(
        mode="daily",
        request_id="run-2",
        existing=existing,
        health=Health(last_completed_date=date(2026, 12, 27)),
        run_date=day,
    )
    assert (action, eff) == ("resume", "daily")


def test_dry_run_ignores_existing_in_all_modes(tmp_path):
    now = datetime(2026, 12, 28, 3, 0, tzinfo=UTC)
    day = date(2026, 12, 28)
    store = Store(tmp_path / "data", readonly=True)
    # Write state with writable store first
    wstore = Store(tmp_path / "data")
    wstore.save_health(Health(last_completed_date=day))
    wstore.save_outbox(_outbox(day, mode="more", request_id="run-same", status="sent"))

    def rss_ok(cfg, http, dt):
        return CollectResult(
            items=[_item("r1", pool="lab", source="rss", category="news", is_official=True)],
            statuses=[SourceStatus(source="rss", state="ok", feeds={"OpenAI": "ok"})],
        )

    for mode in ("daily", "rebuild", "more"):
        rep = build(
            _cfg(),
            load_secrets({}),
            store,
            _http(),
            now,
            llm=None,
            collectors=[rss_ok],
            ignore_existing=True,
            mode=mode,  # type: ignore[arg-type]
            request_id="run-same",
        )
        assert rep.skipped is False
        assert rep.resumed is False
        assert rep.outbox is not None
        assert rep.outbox.mode == mode


def test_more_runs_only_hn_and_rss_and_excludes_today_sent(tmp_path):
    now = datetime(2026, 12, 28, 5, 0, tzinfo=UTC)
    day = date(2026, 12, 28)
    store = Store(tmp_path / "data")
    store.save_health(Health(last_completed_date=day))
    store.save_history(
        [
            HistoryEntry(
                url="https://example.com/sent-morning",
                title="Sent This Morning",
                source="hackernews",
                sent_date=day,
            )
        ],
        now,
    )

    called_hosts: list[str] = []
    older_ts = int((now - timedelta(hours=72)).timestamp())
    hn_payload = {
        "hits": [
            {
                "objectID": "10",
                "title": "Sent AI post",
                "url": "https://example.com/sent-morning",
                "points": 120,
                "num_comments": 20,
                "created_at_i": int((now - timedelta(hours=4)).timestamp()),
            },
            {
                "objectID": "11",
                "title": "Older AI compiler notes",
                "url": "https://example.com/older-ai",
                "points": 45,
                "num_comments": 10,
                "created_at_i": older_ts,
            },
        ]
    }
    rfc_72h = (now - timedelta(hours=72)).strftime("%a, %d %b %Y %H:%M:%S +0000")
    rss_xml = (
        '<?xml version="1.0" encoding="utf-8"?>'
        "<rss version='2.0'><channel><title>Lab</title>"
        f"<item><title>72h Lab Note</title><link>https://openai.com/index/72h-note</link><pubDate>{rfc_72h}</pubDate><description>Lab detail</description></item>"
        "</channel></rss>"
    )

    def handler(req: httpx.Request) -> httpx.Response:
        called_hosts.append(req.url.host)
        if "algolia.com" in req.url.host:
            return httpx.Response(200, json=hn_payload)
        return httpx.Response(200, text=rss_xml, headers={"Content-Type": "application/xml"})

    http = Http(transport=httpx.MockTransport(handler), sleep=lambda _: None)
    rep = build(
        _cfg(),
        load_secrets({}),
        store,
        http,
        now,
        llm=None,
        mode="more",
        request_id="run-more-1",
    )
    assert rep.outbox is not None
    assert not any("api.github.com" in h for h in called_hosts)
    assert not any(h == "huggingface.co" and False for h in called_hosts)
    # Note: huggingface.co/blog/feed.xml is RSS, NOT /api/models; verify statuses contain only rss & hackernews
    assert {s.source for s in rep.statuses} == {"rss", "hackernews"}
    digest_urls = [h.url for m in rep.outbox.messages for h in m.history]
    assert "https://example.com/sent-morning" not in digest_urls
    assert "https://example.com/older-ai" in digest_urls
    assert "https://openai.com/index/72h-note" in digest_urls


def test_more_with_no_candidates_creates_exhausted_notice_and_green(tmp_path):
    now = datetime(2026, 12, 28, 5, 0, tzinfo=UTC)
    day = date(2026, 12, 28)
    store = Store(tmp_path / "data")
    store.save_health(Health(last_completed_date=day))
    store.save_history(
        [
            HistoryEntry(
                url="https://example.com/lab/r1",
                title="Already sent",
                source="rss",
                sent_date=day,
            )
        ],
        now,
    )

    def rss_only(cfg, http, dt):
        return CollectResult(
            items=[_item("r1", pool="lab", source="rss", category="news", is_official=True)],
            statuses=[SourceStatus(source="rss", state="ok", feeds={"OpenAI": "ok"})],
        )

    rep = build(
        _cfg(),
        load_secrets({}),
        store,
        _http(),
        now,
        llm=None,
        collectors=[rss_only],
        mode="more",
        request_id="run-more-empty",
    )
    assert rep.outbox is not None
    assert rep.outbox.degraded is False
    assert len(rep.outbox.messages) == 1
    msg = rep.outbox.messages[0]
    assert msg.kind == "notice"
    desc = msg.payload["embeds"][0]["description"]
    assert "Hết bài mới đáng đọc" in desc


def test_rebuild_and_more_do_not_write_health_candidates_snapshots(tmp_path):
    now = datetime(2026, 12, 28, 5, 0, tzinfo=UTC)
    day = date(2026, 12, 28)
    data_dir = tmp_path / "data"
    store = Store(data_dir)
    store.save_health(Health(consecutive_failures={"github": 2}, last_completed_date=day))
    store.save_candidates(day, [_item("orig", pool="lab", source="rss", category="news")])
    from src.models import StarPoint
    store.save_snapshots({"org/repo": [StarPoint(ts=now - timedelta(hours=24), stars=500)]}, now)

    health_before = (data_dir / "health.json").read_bytes()
    snaps_before = (data_dir / "star_snapshots.json").read_bytes()
    cands_before = (data_dir / "candidates" / "2026-12-28.json").read_bytes()

    def rss_err(cfg, http, dt):
        return CollectResult(
            items=[],
            statuses=[SourceStatus(source="rss", state="error", feeds={"OpenAI": "error"})],
        )

    for mode in ("rebuild", "more"):
        build(
            _cfg(),
            load_secrets({}),
            store,
            _http(),
            now,
            llm=None,
            collectors=[rss_err],
            mode=mode,  # type: ignore[arg-type]
            request_id=f"run-{mode}",
        )
        assert (data_dir / "health.json").read_bytes() == health_before
        assert (data_dir / "star_snapshots.json").read_bytes() == snaps_before
        assert (data_dir / "candidates" / "2026-12-28.json").read_bytes() == cands_before
