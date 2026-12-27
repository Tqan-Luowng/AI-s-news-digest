from __future__ import annotations

import logging
import math
import re
import time
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from src.config import Settings, item_id
from src.dedup import _GITHUB_RESERVED, normalize_url
from src.http import Http, HttpError
from src.models import CollectResult, NewsItem, SourceStatus, StarPoint

logger = logging.getLogger(__name__)

_GH_SEARCH_URL = "https://api.github.com/search/repositories"
_GH_REPO_URL = "https://api.github.com/repos"
_TOPIC_SLEEP_SECONDS = 2.5
_MIN_SNAPSHOT_HOURS = 12.0
_MAX_SNAPSHOT_HOURS = 72.0
_WATCHLIST_PRUNE_DAYS = 14
_WATCHLIST_MIN_GROWTH = 30

_GITHUB_URL_RE = re.compile(
    r"https?://(?:www\.)?github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)(?:/[^\s<>\"')\]]*)?",
    re.IGNORECASE,
)


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("datetime must be timezone-aware")
    return dt.astimezone(UTC)


def _parse_iso(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None or dt.utcoffset() is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _extract_repo_from_url(url: str) -> str | None:
    cleaned = url.strip().rstrip(".,;:!?")
    if not cleaned:
        return None
    parts = urlsplit(cleaned)
    host = (parts.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if host != "github.com":
        return None
    segments = [seg for seg in parts.path.split("/") if seg]
    if len(segments) != 2:
        return None
    owner, repo = segments
    if owner.lower() in _GITHUB_RESERVED:
        return None
    if repo.lower().endswith(".git") and len(repo) > 4:
        repo = repo[:-4]
    return f"{owner}/{repo}"


def repos_from_items(items: Iterable[NewsItem]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()

    def _add(repo: str | None) -> None:
        if not repo:
            return
        lower = repo.lower()
        if lower not in seen:
            seen.add(lower)
            result.append(repo)

    for item in items:
        _add(_extract_repo_from_url(item.canonical_url))
        for rel in item.related_urls:
            _add(_extract_repo_from_url(rel))
        if item.description:
            for match in _GITHUB_URL_RE.finditer(item.description):
                _add(_extract_repo_from_url(match.group(0)))

    return result


def compute_delta_24h(
    points: list[StarPoint], stars_now: int, now: datetime
) -> float | None:
    now_utc = _as_utc(now)
    best_point: StarPoint | None = None
    best_age_hours: float | None = None

    for pt in points:
        pt_utc = _as_utc(pt.ts)
        age_hours = (now_utc - pt_utc).total_seconds() / 3600.0
        if _MIN_SNAPSHOT_HOURS <= age_hours <= _MAX_SNAPSHOT_HOURS:
            if best_age_hours is None or age_hours < best_age_hours:
                best_age_hours = age_hours
                best_point = pt

    if best_point is None or best_age_hours is None:
        return None

    delta = (stars_now - best_point.stars) * (24.0 / best_age_hours)
    if delta < 0:
        return 0.0
    return float(delta)


def _format_metrics(stars: int, delta_24h: float | None) -> str:
    if delta_24h is None:
        return f"⭐ {stars:,}"
    return f"⭐ {stars:,} · ≈+{round(delta_24h):,}/24h"


def _append_snapshot(
    snapshots: dict[str, list[StarPoint]],
    key: str,
    now_utc: datetime,
    stars: int,
) -> None:
    pts = snapshots.setdefault(key, [])
    if pts and _as_utc(pts[-1].ts) == now_utc:
        pts[-1] = StarPoint(ts=now_utc, stars=stars)
    else:
        pts.append(StarPoint(ts=now_utc, stars=stars))
        pts.sort(key=lambda p: _as_utc(p.ts))


def _growth_in_window(
    points: list[StarPoint], now_utc: datetime, days: int = _WATCHLIST_PRUNE_DAYS
) -> tuple[int, timedelta, datetime]:
    cutoff = now_utc - timedelta(days=days)
    recent = sorted(
        (pt for pt in points if _as_utc(pt.ts) >= cutoff),
        key=lambda pt: _as_utc(pt.ts),
    )
    if not recent:
        return 0, timedelta(0), datetime.min.replace(tzinfo=UTC)
    if len(recent) == 1:
        return 0, timedelta(0), _as_utc(recent[0].ts)
    span = _as_utc(recent[-1].ts) - _as_utc(recent[0].ts)
    return recent[-1].stars - recent[0].stars, span, _as_utc(recent[-1].ts)


def _prune_watchlist(
    snapshots: dict[str, list[StarPoint]],
    *,
    now_utc: datetime,
    configured_watch: set[str],
    watchlist_max: int,
) -> None:
    # Remove repos with negligible growth over a ~14-day window (13d accounts for
    # Store.save_snapshots pruning >14d and daily cron jitter; configured watch is protected).
    for key in list(snapshots.keys()):
        if key.lower() in configured_watch:
            continue
        growth, span, _ = _growth_in_window(snapshots[key], now_utc)
        if (
            span >= timedelta(days=_WATCHLIST_PRUNE_DAYS - 1)
            and growth < _WATCHLIST_MIN_GROWTH
        ):
            del snapshots[key]

    if len(snapshots) <= watchlist_max:
        return

    evictable: list[tuple[int, datetime, str]] = []
    for key, pts in snapshots.items():
        if key.lower() in configured_watch:
            continue
        growth, _, latest_ts = _growth_in_window(pts, now_utc)
        evictable.append((growth, latest_ts, key))

    evictable.sort(key=lambda item: (item[0], item[1], item[2]))
    to_remove = len(snapshots) - watchlist_max
    for _, _, key in evictable[:to_remove]:
        snapshots.pop(key, None)


def collect(
    cfg: Settings,
    http: Http,
    now: datetime,
    snapshots: dict[str, list[StarPoint]],
    hint_repos: Iterable[str] = (),
    *,
    sleep: Callable[[float], None] = time.sleep,
) -> CollectResult:
    try:
        now_utc = _as_utc(now)
    except ValueError:
        raise

    try:
        configured_watch = {repo.strip().lower() for repo in cfg.github.watch if repo.strip()}
        key_map: dict[str, str] = {k.lower(): k for k in snapshots}

        def _canonical_key(repo: str) -> str:
            lower = repo.lower()
            if lower in key_map:
                return key_map[lower]
            key_map[lower] = repo
            return repo

        # 1. Search new repos per topic
        created_after = (now_utc - timedelta(days=cfg.github.new_repo_days)).date().isoformat()
        new_repo_data: dict[str, dict[str, Any]] = {}
        topic_success = 0
        topic_errors: list[str] = []

        for idx, topic in enumerate(cfg.github.topics):
            if idx > 0:
                sleep(_TOPIC_SLEEP_SECONDS)
            query = (
                f"topic:{topic} created:>={created_after} "
                f"stars:>={cfg.github.new_repo_min_stars}"
            )
            try:
                data = http.get_json(
                    _GH_SEARCH_URL,
                    params={
                        "q": query,
                        "sort": "stars",
                        "order": "desc",
                        "per_page": 30,
                    },
                )
                if not isinstance(data, dict) or not isinstance(data.get("items"), list):
                    topic_errors.append(f"topic:{topic}: invalid response")
                    continue
                topic_success += 1
                for repo in data["items"]:
                    if not isinstance(repo, dict):
                        continue
                    full_name = str(repo.get("full_name") or "").strip()
                    if not full_name:
                        continue
                    lower = full_name.lower()
                    if lower not in new_repo_data:
                        new_repo_data[lower] = repo
            except Exception as exc:
                logger.warning("GitHub search topic:%s failed: %s", topic, exc)
                topic_errors.append(f"topic:{topic}: {exc}")

        items: list[NewsItem] = []
        prior_deltas: dict[str, float | None] = {}
        fresh_repos: dict[str, dict[str, Any]] = {}

        for lower, repo in new_repo_data.items():
            full_name = str(repo.get("full_name") or "").strip()
            key = _canonical_key(full_name)
            stars = int(repo.get("stargazers_count") or 0)
            prior_points = list(snapshots.get(key, []))
            delta = compute_delta_24h(prior_points, stars, now_utc)
            prior_deltas[lower] = delta
            fresh_repos[lower] = repo

            created_dt = _parse_iso(repo.get("created_at"))
            age_days = (
                max((now_utc - created_dt).total_seconds() / 86400.0, 1.0)
                if created_dt is not None
                else 1.0
            )
            raw_score = float(stars) / age_days
            canonical = normalize_url(
                str(repo.get("html_url") or f"https://github.com/{full_name}")
            )
            description = str(repo.get("description") or "").strip()

            items.append(
                NewsItem(
                    id=item_id(canonical),
                    canonical_url=canonical,
                    title=full_name,
                    source="github",
                    category="repo",
                    pool="new_repo",
                    description=description,
                    rank_score=raw_score,
                    metrics_label=_format_metrics(stars, delta),
                    published_at=created_dt,
                    is_official=False,
                )
            )
            _append_snapshot(snapshots, key, now_utc, stars)

        # 2. Fetch watchlist repos not already returned by search
        watchlist_names: list[str] = []
        seen_watch: set[str] = set()

        def _queue(name: str) -> None:
            cleaned = name.strip()
            if not cleaned:
                return
            lower = cleaned.lower()
            if lower in seen_watch:
                return
            seen_watch.add(lower)
            watchlist_names.append(_canonical_key(cleaned))

        for existing in list(snapshots.keys()):
            _queue(existing)
        for hint in hint_repos:
            _queue(hint)
        for pinned in cfg.github.watch:
            _queue(pinned)

        for key in watchlist_names:
            lower = key.lower()
            if lower in fresh_repos:
                continue
            try:
                repo = http.get_json(f"{_GH_REPO_URL}/{key}")
            except HttpError as exc:
                if "HTTP 404" in str(exc):
                    snapshots.pop(key, None)
                    continue
                logger.warning("GitHub repo %s fetch failed: %s", key, exc)
                continue
            except Exception as exc:
                logger.warning("GitHub repo %s fetch failed: %s", key, exc)
                continue

            if not isinstance(repo, dict):
                continue
            stars = int(repo.get("stargazers_count") or 0)
            prior_points = list(snapshots.get(key, []))
            delta = compute_delta_24h(prior_points, stars, now_utc)
            prior_deltas[lower] = delta
            fresh_repos[lower] = repo
            _append_snapshot(snapshots, key, now_utc, stars)

        # 3. Build rising_repo pool from all refreshed repos meeting threshold
        for lower, repo in fresh_repos.items():
            delta = prior_deltas.get(lower)
            if delta is None or delta < cfg.github.rising_min_delta:
                continue
            full_name = str(repo.get("full_name") or key_map.get(lower, lower)).strip()
            stars = int(repo.get("stargazers_count") or 0)
            created_dt = _parse_iso(repo.get("created_at"))
            canonical = normalize_url(
                str(repo.get("html_url") or f"https://github.com/{full_name}")
            )
            description = str(repo.get("description") or "").strip()
            raw_score = float(delta) / math.sqrt(max(stars, 100))

            items.append(
                NewsItem(
                    id=item_id(canonical),
                    canonical_url=canonical,
                    title=full_name,
                    source="github",
                    category="repo",
                    pool="rising_repo",
                    description=description,
                    rank_score=raw_score,
                    metrics_label=_format_metrics(stars, delta),
                    published_at=created_dt,
                    is_official=False,
                )
            )

        # 4. Prune & cap watchlist
        _prune_watchlist(
            snapshots,
            now_utc=now_utc,
            configured_watch=configured_watch,
            watchlist_max=cfg.github.watchlist_max,
        )

        # 5. Status: all searches failed or returned zero new repos -> error
        has_new = any(it.pool == "new_repo" for it in items)
        if topic_success == 0 or not has_new:
            detail = "; ".join(topic_errors) if topic_errors else "GitHub search returned no repositories"
            return CollectResult(
                items=items,
                statuses=[
                    SourceStatus(source="github", state="error", detail=detail)
                ],
            )

        detail = "; ".join(topic_errors) if topic_errors else ""
        return CollectResult(
            items=items,
            statuses=[SourceStatus(source="github", state="ok", detail=detail)],
        )
    except Exception as exc:
        logger.warning("GitHub collector failed: %s", exc)
        return CollectResult(
            items=[],
            statuses=[SourceStatus(source="github", state="error", detail=str(exc))],
        )
