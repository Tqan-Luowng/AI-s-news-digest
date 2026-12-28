from __future__ import annotations

import calendar
import html
import logging
import re
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any

import feedparser

from src.config import Settings, item_id
from src.dedup import normalize_url
from src.http import Http
from src.models import CollectResult, NewsItem, SourceStatus

logger = logging.getLogger(__name__)

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_MAX_AGE_HOURS = 48


def _strip_html(raw: str) -> str:
    if not raw:
        return ""
    text = _TAG_RE.sub(" ", raw)
    text = html.unescape(text)
    return _WS_RE.sub(" ", text).strip()


def _parse_entry_datetime(entry: Any) -> datetime | None:
    for key in ("published_parsed", "updated_parsed"):
        struct = entry.get(key)
        if struct is not None:
            try:
                return datetime.fromtimestamp(calendar.timegm(struct), tz=UTC)
            except (TypeError, ValueError, OverflowError):
                pass
    for key in ("published", "updated"):
        raw = entry.get(key)
        if not raw or not isinstance(raw, str):
            continue
        try:
            dt = parsedate_to_datetime(raw)
        except (TypeError, ValueError):
            try:
                dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            except ValueError:
                continue
        if dt.tzinfo is None or dt.utcoffset() is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    return None


def _is_invalid_feed(text: str, parsed: Any) -> bool:
    stripped = text.lstrip().lower()
    if stripped.startswith("<!doctype html") or stripped.startswith("<html"):
        return True
    if not getattr(parsed, "version", ""):
        return True
    if getattr(parsed, "bozo", False) and not getattr(parsed, "entries", []):
        return True
    return False


def collect(
    cfg: Settings,
    http: Http,
    now: datetime,
    *,
    max_age_hours: int = _MAX_AGE_HOURS,
) -> CollectResult:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")

    try:
        now_utc = now.astimezone(UTC)
        cutoff = now_utc - timedelta(hours=max_age_hours)
        feeds = cfg.rss.feeds
        if not feeds:
            return CollectResult(
                items=[],
                statuses=[
                    SourceStatus(
                        source="rss",
                        state="empty",
                        detail="No RSS feeds configured",
                        feeds={},
                    )
                ],
            )

        items: list[NewsItem] = []
        feed_statuses: dict[str, str] = {}
        errors: list[str] = []

        for feed in feeds:
            try:
                text = http.get_text(feed.url)
                parsed = feedparser.parse(text)
                if _is_invalid_feed(text, parsed):
                    feed_statuses[feed.name] = "error"
                    errors.append(f"{feed.name}: invalid RSS/Atom feed")
                    continue

                feed_statuses[feed.name] = "ok"
                # Scan ALL entries; some feeds (e.g. Mistral mirror) are not sorted newest-first.
                for entry in parsed.entries:
                    published_at = _parse_entry_datetime(entry)
                    if published_at is None or published_at < cutoff:
                        continue
                    link = (entry.get("link") or "").strip()
                    if not link:
                        continue
                    canonical = normalize_url(link)
                    if not canonical:
                        continue
                    title = _strip_html(str(entry.get("title") or "")) or canonical
                    raw_desc = str(
                        entry.get("summary") or entry.get("description") or ""
                    )
                    description = _strip_html(raw_desc)
                    items.append(
                        NewsItem(
                            id=item_id(canonical),
                            canonical_url=canonical,
                            title=title,
                            source="rss",
                            category="news",
                            pool="lab",
                            description=description,
                            rank_score=0.0,
                            metrics_label="",
                            published_at=published_at,
                            is_official=feed.official,
                        )
                    )
            except Exception as exc:
                logger.warning("RSS feed %s failed: %s", feed.name, exc)
                feed_statuses[feed.name] = "error"
                errors.append(f"{feed.name}: {exc}")

        all_failed = all(state == "error" for state in feed_statuses.values())
        overall_state = "error" if all_failed else "ok"
        detail = "; ".join(errors) if errors else ""
        return CollectResult(
            items=items,
            statuses=[
                SourceStatus(
                    source="rss",
                    state=overall_state,
                    detail=detail,
                    feeds=feed_statuses,
                )
            ],
        )
    except Exception as exc:
        logger.warning("RSS collector failed: %s", exc)
        return CollectResult(
            items=[],
            statuses=[SourceStatus(source="rss", state="error", detail=str(exc))],
        )
