from __future__ import annotations

from datetime import datetime, timedelta, timezone

from src.models import NewsItem
from src.rank import (
    DAILY,
    MORE,
    POOL_LIMITS,
    Quota,
    apply_quotas,
    fallback_selection,
    rank_items,
    top_candidates,
)

UTC = timezone.utc
NOW = datetime(2026, 12, 27, 23, 0, tzinfo=UTC)


def _item(
    item_id: str,
    pool: str,
    *,
    score: float = 0.0,
    published_at: datetime | None = None,
    is_official: bool = False,
) -> NewsItem:
    is_repo = pool in ("new_repo", "rising_repo")
    source = "github" if is_repo else ("hackernews" if pool == "hn" else ("huggingface" if pool == "hf" else "rss"))
    return NewsItem(
        id=item_id,
        canonical_url=f"https://example.com/{item_id}",
        title=f"Title {item_id}",
        source=source,
        category="repo" if is_repo else "news",
        pool=pool,  # type: ignore[arg-type]
        rank_score=score,
        published_at=published_at,
        is_official=is_official,
    )


def test_percentile_is_per_pool() -> None:
    items = [
        _item("hn1", "hn", score=100),
        _item("hn2", "hn", score=200),
        _item("hn3", "hn", score=300),
        _item("hf1", "hf", score=1),
        _item("hf2", "hf", score=2),
    ]
    ranked = rank_items(items)
    hn_scores = sorted(i.rank_score for i in ranked if i.pool == "hn")
    hf_scores = sorted(i.rank_score for i in ranked if i.pool == "hf")

    assert hn_scores == [0.0, 0.5, 1.0]
    assert hf_scores == [0.0, 1.0]


def test_lab_ranked_by_recency() -> None:
    items = [
        _item("old", "lab", score=999.0, published_at=NOW - timedelta(hours=40)),
        _item("mid", "lab", score=1.0, published_at=NOW - timedelta(hours=20)),
        _item("new", "lab", score=0.0, published_at=NOW - timedelta(hours=1)),
    ]
    by_id = {i.id: i for i in rank_items(items)}
    assert by_id["new"].rank_score == 1.0
    assert by_id["mid"].rank_score == 0.5
    assert by_id["old"].rank_score == 0.0


def test_top_candidates_limits_match_table() -> None:
    assert POOL_LIMITS == {"new_repo": 15, "rising_repo": 10, "hn": 15, "hf": 8, "lab": 10}
    items: list[NewsItem] = []
    for pool, limit in POOL_LIMITS.items():
        for i in range(limit + 5):
            items.append(_item(f"{pool}-{i}", pool, score=float(i)))
    ranked = rank_items(items)
    cands = top_candidates(ranked)

    for pool, limit in POOL_LIMITS.items():
        pool_items = [i for i in cands if i.pool == pool]
        assert len(pool_items) == limit
        assert pool_items[0].rank_score == 1.0


def test_quotas_cap_repos_and_rising() -> None:
    cands = [
        _item("r1", "rising_repo", score=0.95),
        _item("r2", "rising_repo", score=0.90),
        _item("r3", "rising_repo", score=0.85),
        _item("r4", "rising_repo", score=0.80),
        _item("n1", "new_repo", score=0.92),
        _item("n2", "new_repo", score=0.88),
        _item("n3", "new_repo", score=0.84),
        _item("h1", "hn", score=0.70),
        _item("h2", "hn", score=0.60),
    ]
    out = apply_quotas(cands, cands, max_items=10)
    repos = [i for i in out if i.category == "repo"]
    rising = [i for i in out if i.pool == "rising_repo"]
    assert len(repos) <= 5
    assert len(rising) <= 3
    assert len(out) <= 10


def test_official_lab_guaranteed() -> None:
    labs = [
        _item("lab1", "lab", score=0.9, is_official=True),
        _item("lab2", "lab", score=0.8, is_official=True),
        _item("lab3", "lab", score=0.7, is_official=True),
        _item("lab4", "lab", score=0.6, is_official=True),
    ]
    others = [_item(f"h{i}", "hn", score=1.0 - i * 0.05) for i in range(6)]
    repos = [_item(f"n{i}", "new_repo", score=0.9 - i * 0.1) for i in range(4)]
    cands = labs + others + repos

    # LLM picked no official lab item -> must inject 1, replacing lowest-ranked news
    selected_no_lab = repos + others
    out = apply_quotas(selected_no_lab, cands, max_items=10)
    official_in_out = [i for i in out if i.pool == "lab" and i.is_official]
    assert len(official_in_out) == 1
    assert official_in_out[0].id == "lab1"
    assert len(out) <= 10
    assert "h5" not in {i.id for i in out}

    # LLM picked 4 official lab items -> capped at 3
    selected_too_many_labs = labs + others[:2]
    out2 = apply_quotas(selected_too_many_labs, cands, max_items=10)
    official_in_out2 = [i for i in out2 if i.pool == "lab" and i.is_official]
    assert len(official_in_out2) == 3
    assert {i.id for i in official_in_out2} == {"lab1", "lab2", "lab3"}


def test_fallback_keeps_official_and_respects_max() -> None:
    cands = (
        [_item(f"r{i}", "rising_repo", score=0.9 - i * 0.05) for i in range(4)]
        + [_item(f"n{i}", "new_repo", score=0.85 - i * 0.05) for i in range(5)]
        + [_item(f"h{i}", "hn", score=0.95 - i * 0.05) for i in range(6)]
        + [_item("lab1", "lab", score=0.1, is_official=True)]
    )
    sel = fallback_selection(cands, max_items=10)
    by_id = {i.id: i for i in cands}
    chosen = [by_id[i] for i in sel.selected_ids]

    assert len(chosen) == 10
    assert any(i.pool == "lab" and i.is_official for i in chosen)
    repos = [i for i in chosen if i.category == "repo"]
    rising = [i for i in chosen if i.pool == "rising_repo"]
    news = [i for i in chosen if i.category == "news"]
    assert 3 <= len(repos) <= 5
    assert len(rising) <= 3
    assert 4 <= len(news) <= 6


def test_no_official_available_no_forced_slot() -> None:
    cands = [
        _item("n1", "new_repo", score=0.9),
        _item("h1", "hn", score=0.8),
        _item("simon", "lab", score=0.7, is_official=False),
    ]
    out = apply_quotas([cands[0], cands[1]], cands, max_items=10)
    assert [i.id for i in out] == ["n1", "h1"]


def test_forced_slot_only_from_eligible_candidates() -> None:
    # Already-sent or merged official lab is NOT passed in `candidates`
    eligible = [
        _item("n1", "new_repo", score=0.9),
        _item("h1", "hn", score=0.8),
        _item("h2", "hn", score=0.7),
    ]
    out = apply_quotas(eligible, eligible, max_items=10)
    assert not any(i.pool == "lab" for i in out)
    assert len(out) == 3


def test_apply_quotas_does_not_pad_under_max() -> None:
    cands = [
        _item("n1", "new_repo", score=0.9),
        _item("n2", "new_repo", score=0.8),
        _item("n3", "new_repo", score=0.7),
        _item("h1", "hn", score=0.9),
        _item("h2", "hn", score=0.8),
        _item("h3", "hn", score=0.7),
        _item("h4", "hn", score=0.6),
    ]
    selected = [cands[0], cands[3]]
    out = apply_quotas(selected, cands, max_items=10)
    assert [i.id for i in out] == ["n1", "h1"]


def test_more_quota_excludes_repos_and_caps_at_five() -> None:
    cands = (
        [_item(f"n{i}", "new_repo", score=0.9 - i * 0.05) for i in range(3)]
        + [_item(f"h{i}", "hn", score=0.95 - i * 0.05) for i in range(7)]
    )
    out = apply_quotas(cands, cands, quota=MORE)
    assert len(out) == 5
    assert all(i.category == "news" for i in out)
    assert not any(i.category == "repo" for i in out)


def test_fallback_selection_with_more_quota() -> None:
    cands = (
        [_item(f"n{i}", "new_repo", score=0.99 - i * 0.01) for i in range(5)]
        + [_item(f"h{i}", "hn", score=0.8 - i * 0.05) for i in range(8)]
    )
    sel = fallback_selection(cands, quota=MORE)
    by_id = {i.id: i for i in cands}
    chosen = [by_id[i] for i in sel.selected_ids]
    assert len(chosen) == 5
    assert all(i.category == "news" for i in chosen)
    assert DAILY == Quota(10, 5, 3, 6, 3)
    assert MORE == Quota(5, 0, 0, 5, 3)
