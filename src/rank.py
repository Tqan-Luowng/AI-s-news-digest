from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone

from src.config import Settings
from src.models import NewsItem, Pool, RunMode, Selection


@dataclass(frozen=True)
class Quota:
    max_items: int
    max_repos: int
    max_rising: int
    max_news: int
    max_official: int


DAILY = Quota(max_items=10, max_repos=5, max_rising=3, max_news=6, max_official=3)
MORE = Quota(max_items=5, max_repos=0, max_rising=0, max_news=5, max_official=3)


def quota_for_mode(mode: RunMode, cfg: Settings) -> Quota:
    if mode == "more":
        more_cfg = getattr(cfg, "more", None)
        max_items = more_cfg.max_items if more_cfg is not None else MORE.max_items
        return replace(MORE, max_items=max_items, max_news=max_items)
    return replace(DAILY, max_items=cfg.digest.max_items)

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
    max_items: int | None = None,
    *,
    quota: Quota = DAILY,
) -> list[NewsItem]:
    """Enforce upper bounds and 1..max_official lab slot without padding lower bounds."""
    eff = replace(quota, max_items=max_items) if max_items is not None else quota
    if eff.max_items <= 0:
        return []

    result = _dedup_by_id(selected)

    # Upper bounds
    result = _cap_subset(result, lambda i: i.pool == "rising_repo", eff.max_rising)
    result = _cap_subset(result, _is_repo, eff.max_repos)
    result = _cap_subset(result, _is_official_lab, eff.max_official)
    result = _cap_subset(result, _is_news, eff.max_news)

    # Guarantee at least 1 official lab item if present in eligible candidates
    existing_ids = {item.id for item in result}
    eligible_labs = sorted(
        (i for i in _dedup_by_id(candidates) if _is_official_lab(i) and i.id not in existing_ids),
        key=_sort_key_desc,
        reverse=True,
    )
    has_official_lab = any(_is_official_lab(item) for item in result)

    if not has_official_lab and eligible_labs and eff.max_official > 0 and eff.max_news > 0:
        best_lab = eligible_labs[0]
        news_count = sum(1 for item in result if _is_news(item))
        if len(result) < eff.max_items and news_count < eff.max_news:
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

    # Cap total at eff.max_items while preserving the single official lab slot when possible
    while len(result) > eff.max_items:
        official_count = sum(1 for item in result if _is_official_lab(item))
        droppable = [
            item for item in result if not (_is_official_lab(item) and official_count <= MIN_OFFICIAL_LAB)
        ]
        pool_to_drop = droppable if droppable else result
        victim = min(pool_to_drop, key=_sort_key_desc)
        result = [item for item in result if item.id != victim.id]

    return result


def fallback_selection(
    candidates: list[NewsItem],
    max_items: int | None = None,
    *,
    quota: Quota = DAILY,
) -> Selection:
    """Deterministic selection honoring lower/upper bounds and official lab priority."""
    eff = replace(quota, max_items=max_items) if max_items is not None else quota
    if eff.max_items <= 0 or not candidates:
        return Selection(selected_ids=[], clusters=[], already_sent_ids=[])

    min_repos = min(MIN_REPOS, eff.max_repos)
    min_news = min(MIN_NEWS, eff.max_news)

    unique = _dedup_by_id(candidates)
    chosen: list[NewsItem] = []
    chosen_ids: set[str] = set()
    repo_count = 0
    rising_count = 0
    news_count = 0
    official_lab_count = 0

    def _can_add(item: NewsItem) -> bool:
        if item.id in chosen_ids or len(chosen) >= eff.max_items:
            return False
        if _is_repo(item):
            if repo_count >= eff.max_repos:
                return False
            if item.pool == "rising_repo" and rising_count >= eff.max_rising:
                return False
            return True
        if news_count >= eff.max_news:
            return False
        if _is_official_lab(item) and official_lab_count >= eff.max_official:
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
    if official_labs and eff.max_official > 0:
        _add(official_labs[0])

    # 2. Meet repo lower bound
    for item in repos:
        if repo_count >= min_repos or len(chosen) >= eff.max_items:
            break
        _add(item)

    # 3. Meet news lower bound
    for item in news:
        if news_count >= min_news or len(chosen) >= eff.max_items:
            break
        _add(item)

    # 4. Fill remaining slots up to eff.max_items respecting all upper bounds
    for item in sorted_all:
        if len(chosen) >= eff.max_items:
            break
        _add(item)

    return Selection(
        selected_ids=[item.id for item in chosen],
        clusters=[],
        already_sent_ids=[],
    )
