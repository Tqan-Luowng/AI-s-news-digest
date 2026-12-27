from __future__ import annotations

from datetime import datetime, timezone

from src.models import NewsItem, Pool, Selection

POOL_LIMITS: dict[Pool, int] = {
    "new_repo": 15,
    "rising_repo": 10,
    "hn": 15,
    "hf": 8,
    "lab": 10,
}

MIN_REPOS = 3
MAX_REPOS = 5
MAX_RISING = 3
MIN_NEWS = 4
MAX_NEWS = 6
MIN_OFFICIAL_LAB = 1
MAX_OFFICIAL_LAB = 3

_UTC = timezone.utc
_MIN_DT = datetime.min.replace(tzinfo=_UTC)


def _as_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return _MIN_DT
    if dt.tzinfo is None or dt.utcoffset() is None:
        return dt.replace(tzinfo=_UTC)
    return dt.astimezone(_UTC)


def _is_repo(item: NewsItem) -> bool:
    return item.category == "repo"


def _is_news(item: NewsItem) -> bool:
    return item.category == "news"


def _is_official_lab(item: NewsItem) -> bool:
    return item.pool == "lab" and item.is_official


def _sort_key_desc(item: NewsItem) -> tuple[float, datetime, str]:
    return (item.rank_score, _as_utc(item.published_at), item.id)


def _dedup_by_id(items: list[NewsItem]) -> list[NewsItem]:
    seen: set[str] = set()
    result: list[NewsItem] = []
    for item in items:
        if item.id not in seen:
            seen.add(item.id)
            result.append(item)
    return result


def rank_items(items: list[NewsItem]) -> list[NewsItem]:
    """Assign per-pool percentile rank_score in [0.0, 1.0]; lab ranked by recency."""
    if not items:
        return []

    by_pool: dict[Pool, list[tuple[int, NewsItem]]] = {}
    for idx, item in enumerate(items):
        by_pool.setdefault(item.pool, []).append((idx, item))

    ranked: list[NewsItem] = []
    for pool, indexed in by_pool.items():
        if pool == "lab":
            ordered = sorted(indexed, key=lambda pair: (_as_utc(pair[1].published_at), -pair[0]))
        else:
            ordered = sorted(indexed, key=lambda pair: (pair[1].rank_score, -pair[0]))

        total = len(ordered)
        for rank_idx, (_, item) in enumerate(ordered):
            score = 1.0 if total == 1 else rank_idx / (total - 1)
            ranked.append(item.model_copy(update={"rank_score": score}))

    return ranked


def top_candidates(items: list[NewsItem]) -> list[NewsItem]:
    """Cap each pool to POOL_LIMITS, keeping the highest-ranked items."""
    by_pool: dict[Pool, list[NewsItem]] = {}
    for item in items:
        by_pool.setdefault(item.pool, []).append(item)

    result: list[NewsItem] = []
    for pool, limit in POOL_LIMITS.items():
        pool_items = by_pool.get(pool, [])
        pool_items.sort(key=_sort_key_desc, reverse=True)
        result.extend(pool_items[:limit])
    return result


def _cap_subset(items: list[NewsItem], predicate, limit: int) -> list[NewsItem]:
    matching = [item for item in items if predicate(item)]
    if len(matching) <= limit:
        return items
    matching.sort(key=_sort_key_desc, reverse=True)
    drop_ids = {item.id for item in matching[limit:]}
    return [item for item in items if item.id not in drop_ids]


def apply_quotas(
    selected: list[NewsItem],
    candidates: list[NewsItem],
    max_items: int = 10,
) -> list[NewsItem]:
    """Enforce upper bounds and 1..3 official lab slot without padding lower bounds."""
    if max_items <= 0:
        return []

    result = _dedup_by_id(selected)

    # Upper bounds
    result = _cap_subset(result, lambda i: i.pool == "rising_repo", MAX_RISING)
    result = _cap_subset(result, _is_repo, MAX_REPOS)
    result = _cap_subset(result, _is_official_lab, MAX_OFFICIAL_LAB)
    result = _cap_subset(result, _is_news, MAX_NEWS)

    # Guarantee at least 1 official lab item if present in eligible candidates
    existing_ids = {item.id for item in result}
    eligible_labs = sorted(
        (i for i in _dedup_by_id(candidates) if _is_official_lab(i) and i.id not in existing_ids),
        key=_sort_key_desc,
        reverse=True,
    )
    has_official_lab = any(_is_official_lab(item) for item in result)

    if not has_official_lab and eligible_labs:
        best_lab = eligible_labs[0]
        news_count = sum(1 for item in result if _is_news(item))
        if len(result) < max_items and news_count < MAX_NEWS:
            result.append(best_lab)
        else:
            non_official_news = sorted(
                (i for i in result if _is_news(i) and not _is_official_lab(i)),
                key=_sort_key_desc,
            )
            if non_official_news:
                victim_id = non_official_news[0].id
                result = [best_lab if item.id == victim_id else item for item in result]
            elif result:
                repos = sorted((i for i in result if _is_repo(i)), key=_sort_key_desc)
                if repos:
                    victim_id = repos[0].id
                    result = [best_lab if item.id == victim_id else item for item in result]

    # Cap total at max_items while preserving the single official lab slot when possible
    while len(result) > max_items:
        official_count = sum(1 for item in result if _is_official_lab(item))
        droppable = [
            item for item in result if not (_is_official_lab(item) and official_count <= MIN_OFFICIAL_LAB)
        ]
        pool_to_drop = droppable if droppable else result
        victim = min(pool_to_drop, key=_sort_key_desc)
        result = [item for item in result if item.id != victim.id]

    return result


def fallback_selection(candidates: list[NewsItem], max_items: int = 10) -> Selection:
    """Deterministic selection honoring lower/upper bounds and official lab priority."""
    if max_items <= 0 or not candidates:
        return Selection(selected_ids=[], clusters=[], already_sent_ids=[])

    unique = _dedup_by_id(candidates)
    chosen: list[NewsItem] = []
    chosen_ids: set[str] = set()
    repo_count = 0
    rising_count = 0
    news_count = 0
    official_lab_count = 0

    def _can_add(item: NewsItem) -> bool:
        if item.id in chosen_ids or len(chosen) >= max_items:
            return False
        if _is_repo(item):
            if repo_count >= MAX_REPOS:
                return False
            if item.pool == "rising_repo" and rising_count >= MAX_RISING:
                return False
            return True
        if news_count >= MAX_NEWS:
            return False
        if _is_official_lab(item) and official_lab_count >= MAX_OFFICIAL_LAB:
            return False
        return True

    def _add(item: NewsItem) -> bool:
        nonlocal repo_count, rising_count, news_count, official_lab_count
        if not _can_add(item):
            return False
        chosen.append(item)
        chosen_ids.add(item.id)
        if _is_repo(item):
            repo_count += 1
            if item.pool == "rising_repo":
                rising_count += 1
        else:
            news_count += 1
            if _is_official_lab(item):
                official_lab_count += 1
        return True

    sorted_all = sorted(unique, key=_sort_key_desc, reverse=True)
    repos = [i for i in sorted_all if _is_repo(i)]
    news = [i for i in sorted_all if _is_news(i)]
    official_labs = [i for i in sorted_all if _is_official_lab(i)]

    # 1. Reserve 1 official lab item if available
    if official_labs:
        _add(official_labs[0])

    # 2. Meet repo lower bound (3)
    for item in repos:
        if repo_count >= MIN_REPOS or len(chosen) >= max_items:
            break
        _add(item)

    # 3. Meet news lower bound (4)
    for item in news:
        if news_count >= MIN_NEWS or len(chosen) >= max_items:
            break
        _add(item)

    # 4. Fill remaining slots up to max_items respecting all upper bounds
    for item in sorted_all:
        if len(chosen) >= max_items:
            break
        _add(item)

    return Selection(
        selected_ids=[item.id for item in chosen],
        clusters=[],
        already_sent_ids=[],
    )
