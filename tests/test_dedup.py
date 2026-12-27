from datetime import UTC, date, datetime

import pytest

from src.config import item_id
from src.dedup import drop_sent, merge_duplicates, normalize_url
from src.models import HistoryEntry, NewsItem


def _make_item(
    url: str,
    *,
    source: str = "hackernews",
    category: str = "news",
    pool: str = "hn",
    title: str = "Example",
    rank_score: float = 0.0,
    related_urls: list[str] | None = None,
) -> NewsItem:
    return NewsItem(
        id=item_id(url),
        canonical_url=url,
        title=title,
        source=source,  # type: ignore[arg-type]
        category=category,  # type: ignore[arg-type]
        pool=pool,  # type: ignore[arg-type]
        rank_score=rank_score,
        related_urls=list(related_urls or []),
    )


def test_a1_tracking_params_ignored():
    assert (
        normalize_url("https://GitHub.com/Foo/Bar/?utm_source=x&ref=y#readme")
        == "https://github.com/Foo/Bar"
    )


def test_non_root_github_links_kept():
    assert (
        normalize_url("https://github.com/Foo/Bar/issues/3?ref=a")
        == "https://github.com/Foo/Bar/issues/3"
    )


def test_other_params_kept_and_trailing_slash():
    assert (
        normalize_url("https://ex.com/a/?utm_medium=m&id=2")
        == "https://ex.com/a?id=2"
    )


def test_normalize_url_more_tracking_and_fragment():
    assert (
        normalize_url(
            "  HTTPS://Example.COM:443/post/?utm_campaign=c&source=newsletter&fbclid=1&gclid=2&b=2&a=1#top  "
        )
        == "https://example.com/post?a=1&b=2"
    )
    assert normalize_url("http://example.com:80/") == "http://example.com"


def test_normalize_url_github_root_canonicalization():
    assert (
        normalize_url("http://www.github.com/Foo/Bar.git?source=hn#readme")
        == "https://github.com/Foo/Bar"
    )
    assert (
        normalize_url("http://github.com/Foo/Bar/") == "https://github.com/Foo/Bar"
    )
    assert (
        normalize_url("https://github.com/Foo/Bar.git")
        == "https://github.com/Foo/Bar"
    )
    # Non-root GitHub link stays non-root (and preserves scheme/host/path)
    assert (
        normalize_url("http://www.github.com/Foo/Bar/issues/3?source=hn&page=2")
        == "http://www.github.com/Foo/Bar/issues/3?page=2"
    )
    # Reserved GitHub paths are not treated as owner/repo roots
    assert (
        normalize_url("http://github.com/topics/llm")
        == "http://github.com/topics/llm"
    )


def test_merge_github_and_hn_same_repo():
    gh = _make_item(
        "https://github.com/foo/bar",
        source="github",
        category="repo",
        pool="new_repo",
        title="foo/bar",
    )
    hn = _make_item(
        "https://github.com/foo/bar?utm_source=hn",
        source="hackernews",
        category="news",
        pool="hn",
        title="Show HN: foo/bar",
        related_urls=["https://news.ycombinator.com/item?id=12345"],
    )
    merged = merge_duplicates([hn, gh])
    assert len(merged) == 1
    assert merged[0].source == "github"
    assert merged[0].pool == "new_repo"
    assert "https://news.ycombinator.com/item?id=12345" in merged[0].related_urls


def test_merge_case_insensitive_repo():
    gh = _make_item(
        "https://github.com/Foo/Bar",
        source="github",
        category="repo",
        pool="rising_repo",
        title="Foo/Bar",
    )
    hn = _make_item(
        "https://github.com/foo/bar/",
        source="hackernews",
        category="news",
        pool="hn",
        title="HN discussion",
        related_urls=["https://news.ycombinator.com/item?id=99"],
    )
    new_gh = _make_item(
        "https://GITHUB.COM/FOO/bar.git",
        source="github",
        category="repo",
        pool="new_repo",
        title="FOO/bar",
    )
    merged = merge_duplicates([new_gh, hn, gh])
    assert len(merged) == 1
    assert merged[0].pool == "rising_repo"
    assert merged[0].canonical_url == "https://github.com/Foo/Bar"
    assert "https://news.ycombinator.com/item?id=99" in merged[0].related_urls


def test_merge_pool_priority_order():
    # Priority: rising_repo, new_repo, lab, hf, hn
    url = "https://example.com/shared-story"
    items = [
        _make_item(url, source="hackernews", pool="hn", title="hn"),
        _make_item(url, source="huggingface", pool="hf", title="hf"),
        _make_item(url, source="rss", pool="lab", title="lab"),
        _make_item(url, source="github", category="repo", pool="new_repo", title="new"),
        _make_item(
            url, source="github", category="repo", pool="rising_repo", title="rising"
        ),
    ]
    assert merge_duplicates(items[:4])[0].pool == "new_repo"
    assert merge_duplicates(items[:3])[0].pool == "lab"
    assert merge_duplicates(items[:2])[0].pool == "hf"
    assert merge_duplicates(items)[0].pool == "rising_repo"


def test_merge_hf_model_id_case_insensitive():
    hf = _make_item(
        "https://huggingface.co/Org/Model-X",
        source="huggingface",
        category="news",
        pool="hf",
        title="Org/Model-X",
    )
    hn = _make_item(
        "https://huggingface.co/org/model-x?ref=hn",
        source="hackernews",
        category="news",
        pool="hn",
        title="HN about Model-X",
        related_urls=["https://news.ycombinator.com/item?id=777"],
    )
    merged = merge_duplicates([hn, hf])
    assert len(merged) == 1
    assert merged[0].pool == "hf"
    assert merged[0].source == "huggingface"
    assert "https://news.ycombinator.com/item?id=777" in merged[0].related_urls


def test_merge_keeps_non_root_github_url_separate():
    repo = _make_item(
        "https://github.com/Foo/Bar",
        source="github",
        category="repo",
        pool="new_repo",
    )
    issue = _make_item(
        "https://github.com/Foo/Bar/issues/3",
        source="hackernews",
        category="news",
        pool="hn",
    )
    merged = merge_duplicates([repo, issue])
    assert len(merged) == 2


def test_merge_records_loser_canonical_url_in_related():
    lab = _make_item(
        "https://lab.example.com/release",
        source="rss",
        pool="lab",
        title="Official post",
    )
    hn = _make_item(
        "https://lab.example.com/release/?utm_source=hn#comments",
        source="hackernews",
        pool="hn",
        title="HN post",
        related_urls=["https://news.ycombinator.com/item?id=1"],
    )
    # Also test distinct URL merged via same GitHub repo: non-normalized/case URL
    gh = _make_item(
        "https://github.com/Acme/Tool",
        source="github",
        category="repo",
        pool="new_repo",
    )
    hn_repo = _make_item(
        "https://github.com/acme/tool/blob/main/README.md",
        source="hackernews",
        category="news",
        pool="hn",
    )
    merged = merge_duplicates([lab, hn])
    assert len(merged) == 1
    assert merged[0].pool == "lab"
    assert "https://news.ycombinator.com/item?id=1" in merged[0].related_urls

    # Non-root GitHub link does not merge with repo root
    merged2 = merge_duplicates([gh, hn_repo])
    assert len(merged2) == 2


def test_merge_does_not_mutate_input_and_transitive():
    a = _make_item(
        "https://github.com/Org/Repo",
        source="github",
        category="repo",
        pool="new_repo",
        related_urls=["https://example.com/a"],
    )
    b = _make_item(
        "https://github.com/org/repo/?utm_source=x",
        source="hackernews",
        pool="hn",
        related_urls=["https://news.ycombinator.com/item?id=55"],
    )
    merged = merge_duplicates([a, b])
    assert len(merged) == 1
    assert a.related_urls == ["https://example.com/a"]
    assert merged[0].related_urls == [
        "https://example.com/a",
        "https://news.ycombinator.com/item?id=55",
    ]


def test_merge_github_non_repo_paths_not_merged_as_repo():
    topic1 = _make_item("https://github.com/topics/llm", source="rss", pool="lab")
    topic2 = _make_item("https://github.com/topics/rag", source="rss", pool="lab")
    assert len(merge_duplicates([topic1, topic2])) == 2


def test_drop_sent_within_30_days_including_related():
    now = datetime(2026, 12, 28, 0, 0, tzinfo=UTC)
    history = [
        HistoryEntry(
            url="https://example.com/recent",
            related_urls=["https://news.ycombinator.com/item?id=29"],
            title="Recent",
            source="rss",
            sent_date=date(2026, 11, 29),  # 29 days ago
        ),
        HistoryEntry(
            url="https://example.com/old",
            related_urls=["https://news.ycombinator.com/item?id=31"],
            title="Old",
            source="rss",
            sent_date=date(2026, 11, 27),  # 31 days ago
        ),
        HistoryEntry(
            url="https://github.com/Foo/Bar",
            related_urls=[],
            title="Foo/Bar",
            source="github",
            sent_date=date(2026, 12, 20),  # 8 days ago
        ),
    ]
    items = [
        _make_item("https://example.com/recent?utm_source=x"),
        _make_item(
            "https://example.com/alt-link",
            related_urls=["https://news.ycombinator.com/item?id=29"],
        ),
        _make_item("https://example.com/old"),
        _make_item(
            "https://example.com/another-old",
            related_urls=["https://news.ycombinator.com/item?id=31"],
        ),
        _make_item(
            "https://github.com/foo/bar/",
            source="github",
            category="repo",
            pool="new_repo",
        ),
        _make_item("https://example.com/brand-new"),
    ]
    kept = drop_sent(items, history, now, days=30)
    kept_urls = [it.canonical_url for it in kept]
    assert kept_urls == [
        "https://example.com/old",
        "https://example.com/another-old",
        "https://example.com/brand-new",
    ]


def test_drop_sent_rejects_naive_now():
    with pytest.raises(ValueError):
        drop_sent([], [], datetime(2026, 12, 28, 0, 0))
