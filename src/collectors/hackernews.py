from __future__ import annotations

import html
import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from src.config import Settings, item_id
from src.dedup import normalize_url
from src.http import Http
from src.models import CollectResult, NewsItem, SourceStatus

logger = logging.getLogger(__name__)

_HN_SEARCH_URL = "https://hn.algolia.com/api/v1/search_by_date"
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def _strip_html(raw: str) -> str:
    if not raw:
        return ""
    text = _TAG_RE.sub(" ", raw)
    text = html.unescape(text)
    return _WS_RE.sub(" ", text).strip()


def _parse_created(hit: dict[str, Any]) -> datetime | None:
    raw_i = hit.get("created_at_i")
    if raw_i is not None:
        try:
            return datetime.fromtimestamp(int(raw_i), tz=UTC)
        except (TypeError, ValueError, OverflowError):
            pass
    raw_iso = hit.get("created_at")
    if isinstance(raw_iso, str) and raw_iso.strip():
        try:
            dt = datetime.fromisoformat(raw_iso.replace("Z", "+00:00"))
        except ValueError:
            return None
        if dt.tzinfo is None or dt.utcoffset() is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    return None


def _compile_keyword_patterns(keywords: list[str]) -> list[re.Pattern[str]]:
    return [
        re.compile(rf"(?<!\w){re.escape(kw)}(?!\w)", re.IGNORECASE)
        for kw in keywords
        if kw.strip()
    ]


def collect(
    cfg: Settings,
    http: Http,
    now: datetime,
    *,
    min_points: int | None = None,
    hours: int | None = None,
    hits_per_page: int = 100,
) -> CollectResult:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")

    eff_min_points = cfg.hackernews.min_points if min_points is None else min_points
    eff_hours = cfg.hackernews.hours if hours is None else hours

    try:
        now_utc = now.astimezone(UTC)
        cutoff = now_utc - timedelta(hours=eff_hours)
        params = {
            "tags": "story",
            "numericFilters": (
                f"points>={eff_min_points},"
                f"created_at_i>={int(cutoff.timestamp())}"
            ),
            "hitsPerPage": hits_per_page,
        }
        data = http.get_json(_HN_SEARCH_URL, params=params)
        if not isinstance(data, dict) or not isinstance(data.get("hits"), list):
            return CollectResult(
                items=[],
                statuses=[
                    SourceStatus(
                        source="hackernews",
                        state="error",
                        detail="Invalid HN API response",
                    )
                ],
            )

        patterns = _compile_keyword_patterns(cfg.hackernews.keywords)
        items: list[NewsItem] = []

        for hit in data["hits"]:
            if not isinstance(hit, dict):
                continue
            points = int(hit.get("points") or 0)
            if points < eff_min_points:
                continue
            published_at = _parse_created(hit)
            if published_at is None or published_at < cutoff:
                continue

            title = str(hit.get("title") or "").strip()
            description = _strip_html(str(hit.get("story_text") or ""))
            haystack = f"{title} {description}"
            if patterns and not any(pat.search(haystack) for pat in patterns):
                continue

            object_id = str(hit.get("objectID") or "").strip()
            hn_url = (
                f"https://news.ycombinator.com/item?id={object_id}"
                if object_id
                else ""
            )
            raw_url = str(hit.get("url") or "").strip()
            if raw_url:
                canonical = normalize_url(raw_url)
                if not canonical:
                    continue
                related_urls = [hn_url] if hn_url and hn_url != canonical else []
            else:
                if not hn_url:
                    continue
                canonical = hn_url
                related_urls = []

            num_comments = int(hit.get("num_comments") or 0)
            metrics_label = f"▲ {points:,} · 💬 {num_comments:,}"
            items.append(
                NewsItem(
                    id=item_id(canonical),
                    canonical_url=canonical,
                    title=title or canonical,
                    source="hackernews",
                    category="news",
                    pool="hn",
                    description=description,
                    rank_score=float(points),
                    metrics_label=metrics_label,
                    published_at=published_at,
                    is_official=False,
                    related_urls=related_urls,
                )
            )

        if not items:
            return CollectResult(
                items=[],
                statuses=[
                    SourceStatus(
                        source="hackernews",
                        state="error",
                        detail="No matching HN items",
                    )
                ],
            )
        return CollectResult(
            items=items,
            statuses=[SourceStatus(source="hackernews", state="ok")],
        )
    except Exception as exc:
        logger.warning("Hacker News collector failed: %s", exc)
        return CollectResult(
            items=[],
            statuses=[
                SourceStatus(source="hackernews", state="error", detail=str(exc))
            ],
        )
