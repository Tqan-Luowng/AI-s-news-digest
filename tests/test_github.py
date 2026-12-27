from __future__ import annotations

import json
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from src.collectors import github
from src.config import GithubSettings, load_settings
from src.http import Http
from src.models import NewsItem, StarPoint

FIXTURES = Path(__file__).parent / "fixtures"
CFG_PATH = Path("config/sources.yaml")


def _cfg():
    return load_settings(CFG_PATH)


def _mock_http(handler) -> Http:
    return Http(transport=httpx.MockTransport(handler), sleep=lambda _: None)


def _repo_payload(full_name: str, stars: int, created_at: datetime, desc: str = "Cool repo") -> dict:
    return {
        "full_name": full_name,
        "html_url": f"https://github.com/{full_name}",
        "description": desc,
        "stargazers_count": stars,
        "created_at": created_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def test_delta_scales_to_24h():
    now = datetime(2026, 12, 28, 0, 0, tzinfo=UTC)
    points = [StarPoint(ts=now - timedelta(hours=48), stars=100)]
    assert github.compute_delta_24h(points, 460, now) == pytest.approx(180.0)


def test_delta_none_outside_window():
    now = datetime(2026, 12, 28, 0, 0, tzinfo=UTC)
    points = [
        StarPoint(ts=now - timedelta(hours=6), stars=150),
        StarPoint(ts=now - timedelta(hours=100), stars=50),
    ]
    assert github.compute_delta_24h(points, 200, now) is None


def test_a2_no_snapshot_means_no_rate_label():
    now = datetime(2026, 12, 28, 0, 0, tzinfo=UTC)
    cfg = _cfg().model_copy(
        update={
            "github": GithubSettings(
                new_repo_days=30,
                new_repo_min_stars=100,
                rising_min_delta=30,
                watchlist_max=300,
                topics=["llm"],
                watch=[],
            )
        }
    )
    search_resp = {"items": [_repo_payload("acme/fresh", 500, now - timedelta(days=5))]}
    snapshots: dict[str, list[StarPoint]] = {}

    result = github.collect(
        cfg,
        _mock_http(lambda req: httpx.Response(200, json=search_resp)),
        now,
        snapshots,
        sleep=lambda _: None,
    )
    assert result.statuses[0].state == "ok"
    assert len(result.items) == 1
    item = result.items[0]
    assert "/24h" not in item.metrics_label
    assert "500" in item.metrics_label
    assert "acme/fresh" in snapshots


def test_new_repo_query_and_sleep_between_topics():
    now = datetime(2026, 12, 28, 0, 0, tzinfo=UTC)
    cfg = _cfg().model_copy(
        update={
            "github": GithubSettings(
                new_repo_days=30,
                new_repo_min_stars=100,
                rising_min_delta=30,
                watchlist_max=300,
                topics=["llm", "mcp", "rag"],
                watch=[],
            )
        }
    )
    seen_queries: list[str] = []
    sleeps: list[float] = []
    created_cutoff = (now - timedelta(days=30)).date().isoformat()

    def handler(req: httpx.Request) -> httpx.Response:
        q = req.url.params.get("q", "")
        seen_queries.append(q)
        topic = q.split()[0].split(":", 1)[1]
        return httpx.Response(
            200,
            json={"items": [_repo_payload(f"org/{topic}-repo", 250, now - timedelta(days=10))]},
        )

    result = github.collect(
        cfg,
        _mock_http(handler),
        now,
        {},
        sleep=sleeps.append,
    )
    assert result.statuses[0].state == "ok"
    assert len(seen_queries) == 3
    for topic, q in zip(["llm", "mcp", "rag"], seen_queries):
        assert f"topic:{topic}" in q
        assert f"created:>={created_cutoff}" in q
        assert "stars:>=100" in q
    assert len(sleeps) == 2
    assert all(2.0 <= s <= 3.0 for s in sleeps)


def test_rising_threshold_and_score():
    now = datetime(2026, 12, 28, 0, 0, tzinfo=UTC)
    cfg = _cfg().model_copy(
        update={
            "github": GithubSettings(
                new_repo_days=30,
                new_repo_min_stars=100,
                rising_min_delta=30,
                watchlist_max=300,
                topics=["llm"],
                watch=[],
            )
        }
    )
    snapshots: dict[str, list[StarPoint]] = {
        "org/slow": [StarPoint(ts=now - timedelta(hours=24), stars=200)],
        "org/rising": [StarPoint(ts=now - timedelta(hours=24), stars=400)],
    }

    def handler(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path == "/search/repositories":
            return httpx.Response(
                200,
                json={"items": [_repo_payload("org/new-one", 300, now - timedelta(days=3))]},
            )
        if path == "/repos/org/slow":
            return httpx.Response(200, json=_repo_payload("org/slow", 229, now - timedelta(days=60)))
        if path == "/repos/org/rising":
            return httpx.Response(200, json=_repo_payload("org/rising", 430, now - timedelta(days=60)))
        return httpx.Response(404)

    result = github.collect(cfg, _mock_http(handler), now, snapshots, sleep=lambda _: None)
    assert result.statuses[0].state == "ok"
    rising = [it for it in result.items if it.pool == "rising_repo"]
    assert [it.title for it in rising] == ["org/rising"]
    assert rising[0].rank_score == pytest.approx(30.0 / math.sqrt(430))
    assert "≈+30/24h" in rising[0].metrics_label


def test_negative_delta_clamped():
    now = datetime(2026, 12, 28, 0, 0, tzinfo=UTC)
    points = [StarPoint(ts=now - timedelta(hours=24), stars=500)]
    assert github.compute_delta_24h(points, 480, now) == 0.0


def test_repo_404_removed_not_error():
    now = datetime(2026, 12, 28, 0, 0, tzinfo=UTC)
    cfg = _cfg().model_copy(
        update={
            "github": GithubSettings(
                new_repo_days=30,
                new_repo_min_stars=100,
                rising_min_delta=30,
                watchlist_max=300,
                topics=["llm"],
                watch=[],
            )
        }
    )
    snapshots: dict[str, list[StarPoint]] = {
        "gone/repo": [StarPoint(ts=now - timedelta(days=2), stars=120)],
    }

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/search/repositories":
            return httpx.Response(
                200,
                json={"items": [_repo_payload("org/alive", 200, now - timedelta(days=5))]},
            )
        if req.url.path == "/repos/gone/repo":
            return httpx.Response(404, json={"message": "Not Found"})
        return httpx.Response(500)

    result = github.collect(cfg, _mock_http(handler), now, snapshots, sleep=lambda _: None)
    assert result.statuses[0].state == "ok"
    assert "gone/repo" not in snapshots
    assert "org/alive" in snapshots


def test_watchlist_cap_300_evicts_slowest_but_keeps_configured_watch():
    now = datetime(2026, 12, 28, 0, 0, tzinfo=UTC)
    cfg = _cfg().model_copy(
        update={
            "github": GithubSettings(
                new_repo_days=30,
                new_repo_min_stars=100,
                rising_min_delta=30,
                watchlist_max=300,
                topics=["llm"],
                watch=["pinned/slow"],
            )
        }
    )
    snapshots: dict[str, list[StarPoint]] = {
        "pinned/slow": [StarPoint(ts=now - timedelta(days=10), stars=100)],
    }
    for i in range(304):
        snapshots[f"org/r{i:03d}"] = [
            StarPoint(ts=now - timedelta(days=10), stars=100),
            StarPoint(ts=now - timedelta(days=1), stars=100 + i),
        ]

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/search/repositories":
            return httpx.Response(
                200,
                json={"items": [_repo_payload("org/new-star", 200, now - timedelta(days=2))]},
            )
        if req.url.path.startswith("/repos/"):
            full = req.url.path[len("/repos/") :]
            pts = snapshots.get(full, [])
            stars = pts[-1].stars if pts else 100
            return httpx.Response(200, json=_repo_payload(full, stars, now - timedelta(days=20)))
        return httpx.Response(404)

    result = github.collect(cfg, _mock_http(handler), now, snapshots, sleep=lambda _: None)
    assert result.statuses[0].state == "ok"
    assert len(snapshots) <= 300
    assert "pinned/slow" in snapshots
    assert "org/r303" in snapshots
    assert "org/r000" not in snapshots


def test_watchlist_prunes_stale_repo_at_13d_span_keeps_12d_and_configured_watch():
    now = datetime(2026, 12, 28, 0, 0, tzinfo=UTC)
    cfg = _cfg().model_copy(
        update={
            "github": GithubSettings(
                new_repo_days=30,
                new_repo_min_stars=100,
                rising_min_delta=30,
                watchlist_max=300,
                topics=["llm"],
                watch=["pinned/stale"],
            )
        }
    )
    snapshots: dict[str, list[StarPoint]] = {
        "stale/13d": [
            StarPoint(ts=now - timedelta(days=13, hours=1), stars=100),
            StarPoint(ts=now - timedelta(hours=1), stars=129),
        ],
        "young/12d": [
            StarPoint(ts=now - timedelta(days=12), stars=100),
            StarPoint(ts=now - timedelta(hours=1), stars=105),
        ],
        "growing/13d": [
            StarPoint(ts=now - timedelta(days=13, hours=1), stars=100),
            StarPoint(ts=now - timedelta(hours=1), stars=130),
        ],
        "pinned/stale": [
            StarPoint(ts=now - timedelta(days=13, hours=1), stars=100),
            StarPoint(ts=now - timedelta(hours=1), stars=100),
        ],
    }

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/search/repositories":
            return httpx.Response(
                200,
                json={"items": [_repo_payload("org/fresh", 200, now - timedelta(days=2))]},
            )
        if req.url.path.startswith("/repos/"):
            full = req.url.path[len("/repos/") :]
            stars = snapshots[full][-1].stars
            return httpx.Response(200, json=_repo_payload(full, stars, now - timedelta(days=30)))
        return httpx.Response(404)

    result = github.collect(cfg, _mock_http(handler), now, snapshots, sleep=lambda _: None)
    assert result.statuses[0].state == "ok"
    assert "stale/13d" not in snapshots
    assert "young/12d" in snapshots
    assert "growing/13d" in snapshots
    assert "pinned/stale" in snapshots


def test_repos_from_items():
    items = [
        NewsItem(
            id="1",
            canonical_url="https://github.com/Foo/Bar?utm_source=hn",
            title="Show HN: Foo/Bar",
            source="hackernews",
            category="news",
            pool="hn",
        ),
        NewsItem(
            id="2",
            canonical_url="https://blog.example.com/post",
            title="Blog post",
            source="rss",
            category="news",
            pool="lab",
            description="Check out https://github.com/Alpha/Beta/ and ignore https://github.com/Alpha/Gamma/issues/5 and https://github.com/topics/llm.",
            related_urls=["https://github.com/Delta/Eps.git"],
        ),
        NewsItem(
            id="3",
            canonical_url="https://github.com/foo/bar/blob/main/README.md",
            title="README",
            source="hackernews",
            category="news",
            pool="hn",
        ),
    ]
    repos = github.repos_from_items(items)
    assert repos == ["Foo/Bar", "Delta/Eps", "Alpha/Beta"]


def test_all_searches_empty_is_error():
    now = datetime(2026, 12, 28, 0, 0, tzinfo=UTC)
    cfg = _cfg().model_copy(
        update={
            "github": GithubSettings(
                new_repo_days=30,
                new_repo_min_stars=100,
                rising_min_delta=30,
                watchlist_max=300,
                topics=["llm", "mcp"],
                watch=[],
            )
        }
    )
    result = github.collect(
        cfg,
        _mock_http(lambda req: httpx.Response(200, json={"items": []})),
        now,
        {},
        sleep=lambda _: None,
    )
    assert result.statuses[0].source == "github"
    assert result.statuses[0].state == "error"
    assert result.items == []


def test_github_fixture_parses_stars():
    fixture = json.loads((FIXTURES / "github_repo.json").read_text(encoding="utf-8"))
    now = datetime(2026, 12, 28, 0, 0, tzinfo=UTC)
    cfg = _cfg().model_copy(
        update={
            "github": GithubSettings(
                new_repo_days=30,
                new_repo_min_stars=100,
                rising_min_delta=30,
                watchlist_max=300,
                topics=["llm"],
                watch=[],
            )
        }
    )
    snapshots = {
        fixture["full_name"]: [
            StarPoint(ts=now - timedelta(hours=24), stars=fixture["stargazers_count"] - 120)
        ]
    }

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/search/repositories":
            return httpx.Response(
                200,
                json={"items": [_repo_payload("org/new-fixture", 200, now - timedelta(days=5))]},
            )
        return httpx.Response(200, json=fixture)

    result = github.collect(cfg, _mock_http(handler), now, snapshots, sleep=lambda _: None)
    assert result.statuses[0].state == "ok"
    rising = [it for it in result.items if it.pool == "rising_repo"]
    assert len(rising) == 1
    assert rising[0].title == fixture["full_name"]
    assert "≈+120/24h" in rising[0].metrics_label
