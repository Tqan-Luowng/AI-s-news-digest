from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from src.collectors import hackernews, huggingface, rss
from src.config import RssFeed, RssSettings, load_settings
from src.http import Http

FIXTURES = Path(__file__).parent / "fixtures"
CFG_PATH = Path("config/sources.yaml")


def _cfg():
    return load_settings(CFG_PATH)


def _mock_http(handler) -> Http:
    return Http(transport=httpx.MockTransport(handler), sleep=lambda _: None)


def _atom_xml(entries: list[tuple[str, str, datetime, str]]) -> str:
    items = []
    for title, link, published, summary in entries:
        iso = published.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        items.append(
            f"""<entry>
  <title>{title}</title>
  <link href="{link}"/>
  <id>{link}</id>
  <updated>{iso}</updated>
  <summary type="html">{summary}</summary>
</entry>"""
        )
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<feed xmlns="http://www.w3.org/2005/Atom">'
        "<title>Test Feed</title>"
        + "\n".join(items)
        + "</feed>"
    )


def _rss_xml(entries: list[tuple[str, str, datetime, str]]) -> str:
    items = []
    for title, link, published, desc in entries:
        rfc = published.astimezone(UTC).strftime("%a, %d %b %Y %H:%M:%S +0000")
        items.append(
            f"""<item>
  <title>{title}</title>
  <link>{link}</link>
  <pubDate>{rfc}</pubDate>
  <description>{desc}</description>
</item>"""
        )
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<rss version="2.0"><channel><title>Test RSS</title>'
        + "\n".join(items)
        + "</channel></rss>"
    )


def test_rss_filters_48h_and_marks_official():
    now = datetime(2026, 12, 28, 0, 0, tzinfo=UTC)
    cfg = _cfg()
    recent_xml = _rss_xml(
        [
            ("Recent Post", "https://example.com/recent?utm_source=rss", now - timedelta(hours=10), "<p>Hello &amp; world</p>"),
            ("Old Post", "https://example.com/old", now - timedelta(hours=49), "Too old"),
        ]
    )
    simon_atom = _atom_xml(
        [
            ("Simon Post", "https://simonwillison.net/2026/Dec/27/test/", now - timedelta(hours=5), "Blog note"),
            ("Old Simon", "https://simonwillison.net/2026/Dec/20/old/", now - timedelta(hours=100), "Old note"),
        ]
    )

    def handler(req: httpx.Request) -> httpx.Response:
        if "simonwillison" in str(req.url):
            return httpx.Response(200, text=simon_atom)
        # Differentiate URLs per feed so dedup/assertions stay distinct
        slug = req.url.host.split(".")[0]
        xml = recent_xml.replace("https://example.com/", f"https://{slug}.example.com/")
        return httpx.Response(200, text=xml)

    result = rss.collect(cfg, _mock_http(handler), now)
    assert len(result.statuses) == 1
    status = result.statuses[0]
    assert status.source == "rss"
    assert status.state == "ok"
    assert all(v == "ok" for v in status.feeds.values())

    # 4 official feeds (1 recent each) + Simon (1 recent) = 5 items; 49h posts dropped
    assert len(result.items) == 5
    official = [it for it in result.items if it.is_official]
    unofficial = [it for it in result.items if not it.is_official]
    assert len(official) == 4
    assert len(unofficial) == 1
    assert "simonwillison.net" in unofficial[0].canonical_url
    assert all(it.pool == "lab" and it.source == "rss" and it.category == "news" for it in result.items)
    assert all("utm_source" not in it.canonical_url for it in result.items)
    assert all("Hello & world" in it.description for it in official)


def test_rss_unsorted_feed_scans_all_entries():
    now = datetime(2026, 12, 28, 0, 0, tzinfo=UTC)
    cfg = _cfg().model_copy(
        update={
            "rss": RssSettings(
                feeds=[
                    RssFeed(
                        name="Mistral",
                        url="https://mirror.example.com/mistral.xml",
                        official=True,
                    )
                ]
            )
        }
    )
    # Oldest entry FIRST, recent entry LAST (mirrors real Mistral community feed)
    unsorted_xml = _rss_xml(
        [
            ("Ancient 2024", "https://mistral.ai/news/old/", now - timedelta(days=365), "old"),
            ("Mid 2026", "https://mistral.ai/news/mid/", now - timedelta(days=30), "mid"),
            ("Fresh Release", "https://mistral.ai/news/fresh/", now - timedelta(hours=3), "fresh"),
        ]
    )
    result = rss.collect(cfg, _mock_http(lambda req: httpx.Response(200, text=unsorted_xml)), now)
    assert result.statuses[0].state == "ok"
    assert [it.title for it in result.items] == ["Fresh Release"]


def test_rss_one_feed_500_others_ok():
    now = datetime(2026, 12, 28, 0, 0, tzinfo=UTC)
    cfg = _cfg()
    ok_xml = _rss_xml([("Post", "https://ok.example.com/p", now - timedelta(hours=2), "desc")])

    def handler(req: httpx.Request) -> httpx.Response:
        if "openai.com" in str(req.url):
            return httpx.Response(500, text="boom")
        slug = req.url.host.split(".")[0]
        return httpx.Response(200, text=ok_xml.replace("ok.example.com", f"{slug}.example.com"))

    result = rss.collect(cfg, _mock_http(handler), now)
    status = result.statuses[0]
    assert status.state == "ok"
    assert status.feeds["OpenAI"] == "error"
    assert status.feeds["DeepMind"] == "ok"
    assert status.feeds["Hugging Face Blog"] == "ok"
    assert status.feeds["Mistral"] == "ok"
    assert status.feeds["Simon Willison"] == "ok"
    assert len(result.items) == 4


def test_rss_all_feeds_fail_is_error():
    now = datetime(2026, 12, 28, 0, 0, tzinfo=UTC)
    cfg = _cfg()
    result = rss.collect(cfg, _mock_http(lambda req: httpx.Response(500, text="down")), now)
    status = result.statuses[0]
    assert status.source == "rss"
    assert status.state == "error"
    assert result.items == []
    assert all(v == "error" for v in status.feeds.values())


def test_rss_html_instead_of_xml_is_error_not_crash():
    now = datetime(2026, 12, 28, 0, 0, tzinfo=UTC)
    cfg = _cfg().model_copy(
        update={
            "rss": RssSettings(
                feeds=[
                    RssFeed(name="Broken", url="https://broken.example.com/feed", official=True),
                    RssFeed(name="Good", url="https://good.example.com/feed", official=False),
                ]
            )
        }
    )
    html_page = "<!DOCTYPE html><html><head><title>Error</title></head><body>Not a feed</body></html>"
    good_xml = _rss_xml([("OK", "https://good.example.com/1", now - timedelta(hours=1), "good")])

    def handler(req: httpx.Request) -> httpx.Response:
        if "broken" in str(req.url):
            return httpx.Response(200, text=html_page, headers={"content-type": "text/html"})
        return httpx.Response(200, text=good_xml)

    result = rss.collect(cfg, _mock_http(handler), now)
    status = result.statuses[0]
    assert status.state == "ok"
    assert status.feeds["Broken"] == "error"
    assert status.feeds["Good"] == "ok"
    assert [it.title for it in result.items] == ["OK"]


def test_hn_filters_points_hours_keywords():
    now = datetime(2026, 12, 27, 14, 0, tzinfo=UTC)
    cfg = _cfg()
    fixture = json.loads((FIXTURES / "hn_search.json").read_text(encoding="utf-8"))
    # Fixture has 1 matching AI item (points=211, within 48h). Add extra boundary cases.
    fixture["hits"].extend(
        [
            {
                "objectID": "1001",
                "title": "Low point LLM news",
                "url": "https://example.com/low",
                "points": 79,
                "num_comments": 5,
                "created_at_i": int((now - timedelta(hours=2)).timestamp()),
            },
            {
                "objectID": "1002",
                "title": "Stale LLM news",
                "url": "https://example.com/stale",
                "points": 200,
                "num_comments": 10,
                "created_at_i": int((now - timedelta(hours=49)).timestamp()),
            },
            {
                "objectID": "1003",
                "title": "New fast compiler released",
                "url": "https://example.com/compiler?utm_source=hn",
                "points": 120,
                "num_comments": 30,
                "created_at_i": int((now - timedelta(hours=5)).timestamp()),
            },
        ]
    )

    result = hackernews.collect(
        cfg,
        _mock_http(lambda req: httpx.Response(200, json=fixture)),
        now,
    )
    status = result.statuses[0]
    assert status.source == "hackernews"
    assert status.state == "ok"
    titles = [it.title for it in result.items]
    assert "Japan's word of the year is 'gyurareru', a term for losing your job to AI" in titles
    assert "New fast compiler released" in titles
    assert "Low point LLM news" not in titles
    assert "Stale LLM news" not in titles
    assert all(it.pool == "hn" and it.source == "hackernews" and it.category == "news" for it in result.items)
    compiler_item = next(it for it in result.items if "compiler" in it.title)
    assert compiler_item.canonical_url == "https://example.com/compiler"
    assert "https://news.ycombinator.com/item?id=1003" in compiler_item.related_urls


def test_hn_keyword_word_boundary():
    now = datetime(2026, 12, 27, 14, 0, tzinfo=UTC)
    cfg = _cfg()
    payload = {
        "hits": [
            {
                "objectID": "2001",
                "title": "He said the rain failed again",
                "url": "https://example.com/said",
                "points": 300,
                "num_comments": 50,
                "created_at_i": int((now - timedelta(hours=1)).timestamp()),
            },
            {
                "objectID": "2002",
                "title": "Building a local Agent runtime",
                "url": "https://example.com/agent",
                "points": 150,
                "num_comments": 20,
                "created_at_i": int((now - timedelta(hours=1)).timestamp()),
            },
        ]
    }
    result = hackernews.collect(
        cfg,
        _mock_http(lambda req: httpx.Response(200, json=payload)),
        now,
    )
    assert [it.title for it in result.items] == ["Building a local Agent runtime"]


def test_hn_no_url_uses_discussion_link():
    now = datetime(2026, 12, 27, 14, 0, tzinfo=UTC)
    cfg = _cfg()
    payload = {
        "hits": [
            {
                "objectID": "3001",
                "title": "Ask HN: Best LLM tooling?",
                "url": None,
                "story_text": "<p>Looking for <b>open</b> tools &amp; benchmarks.</p>",
                "points": 180,
                "num_comments": 95,
                "created_at_i": int((now - timedelta(hours=3)).timestamp()),
            }
        ]
    }
    result = hackernews.collect(
        cfg,
        _mock_http(lambda req: httpx.Response(200, json=payload)),
        now,
    )
    assert result.statuses[0].state == "ok"
    assert len(result.items) == 1
    item = result.items[0]
    assert item.canonical_url == "https://news.ycombinator.com/item?id=3001"
    assert item.description == "Looking for open tools & benchmarks."
    assert item.related_urls == []


def test_hn_empty_is_error():
    now = datetime(2026, 12, 27, 14, 0, tzinfo=UTC)
    cfg = _cfg()
    result = hackernews.collect(
        cfg,
        _mock_http(lambda req: httpx.Response(200, json={"hits": []})),
        now,
    )
    assert result.statuses[0].source == "hackernews"
    assert result.statuses[0].state == "error"
    assert result.items == []


def test_hf_maps_fields_and_label():
    now = datetime(2026, 12, 27, 14, 0, tzinfo=UTC)
    cfg = _cfg()
    fixture = json.loads((FIXTURES / "hf_trending.json").read_text(encoding="utf-8"))

    result = huggingface.collect(
        cfg,
        _mock_http(lambda req: httpx.Response(200, json=fixture)),
        now,
    )
    status = result.statuses[0]
    assert status.source == "huggingface"
    assert status.state == "ok"
    assert len(result.items) == 5

    first = result.items[0]
    assert first.title == "meta-models/Muse-Glimmer-1.5-30B"
    assert first.canonical_url == "https://huggingface.co/meta-models/Muse-Glimmer-1.5-30B"
    assert first.source == "huggingface"
    assert first.category == "news"
    assert first.pool == "hf"
    assert first.description == ""
    assert first.metrics_label == "❤ 2,105 · ↓ 83,905"
    # Trending order strictly preserved via descending raw rank_score
    scores = [it.rank_score for it in result.items]
    assert scores == sorted(scores, reverse=True)
    assert len(set(scores)) == len(scores)


def test_hf_empty_is_error():
    now = datetime(2026, 12, 27, 14, 0, tzinfo=UTC)
    cfg = _cfg()
    result = huggingface.collect(
        cfg,
        _mock_http(lambda req: httpx.Response(200, json=[])),
        now,
    )
    assert result.statuses[0].source == "huggingface"
    assert result.statuses[0].state == "error"
    assert result.items == []


def test_collectors_catch_network_errors():
    now = datetime(2026, 12, 27, 14, 0, tzinfo=UTC)
    cfg = _cfg()

    def boom(req: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="unavailable")

    for mod, expected_src in (
        (rss, "rss"),
        (hackernews, "hackernews"),
        (huggingface, "huggingface"),
    ):
        res = mod.collect(cfg, _mock_http(boom), now)
        assert res.items == []
        assert res.statuses[0].source == expected_src
        assert res.statuses[0].state == "error"


def test_rss_custom_max_age_hours():
    now = datetime(2026, 12, 28, 0, 0, tzinfo=UTC)
    cfg = _cfg().model_copy(
        update={
            "rss": RssSettings(
                feeds=[RssFeed(name="OpenAI", url="https://openai.com/news/rss.xml", official=True)]
            )
        }
    )
    xml = _rss_xml(
        [
            ("Age 72h Post", "https://openai.com/index/72h", now - timedelta(hours=72), "72h desc"),
            ("Age 100h Post", "https://openai.com/index/100h", now - timedelta(hours=100), "100h desc"),
        ]
    )
    http = _mock_http(lambda req: httpx.Response(200, text=xml))
    assert rss.collect(cfg, http, now).items == []
    widened = rss.collect(cfg, http, now, max_age_hours=96)
    assert [it.title for it in widened.items] == ["Age 72h Post"]


def test_hn_custom_points_hours_and_hits_per_page():
    now = datetime(2026, 12, 28, 0, 0, tzinfo=UTC)
    cfg = _cfg()
    captured: list[httpx.Request] = []
    payload = {
        "hits": [
            {
                "objectID": "4001",
                "title": "72h old AI benchmark with 45 pts",
                "url": "https://example.com/bench",
                "points": 45,
                "num_comments": 12,
                "created_at_i": int((now - timedelta(hours=72)).timestamp()),
            }
        ]
    }

    def handler(req: httpx.Request) -> httpx.Response:
        captured.append(req)
        return httpx.Response(200, json=payload)

    res = hackernews.collect(
        cfg,
        _mock_http(handler),
        now,
        min_points=40,
        hours=96,
        hits_per_page=500,
    )
    assert len(captured) == 1
    params = captured[0].url.params
    assert params.get("hitsPerPage") == "500"
    nf = params.get("numericFilters") or ""
    assert "points>=40" in nf
    expected_cutoff = int((now - timedelta(hours=96)).timestamp())
    assert f"created_at_i>={expected_cutoff}" in nf
    assert [it.title for it in res.items] == ["72h old AI benchmark with 45 pts"]
