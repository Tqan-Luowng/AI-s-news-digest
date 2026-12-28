from __future__ import annotations

import hashlib
from collections.abc import Mapping
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml
from pydantic import BaseModel, ConfigDict, Field


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LlmSettings(_StrictModel):
    model: str
    fallback_model: str


class GithubSettings(_StrictModel):
    new_repo_days: int
    new_repo_min_stars: int
    rising_min_delta: int
    watchlist_max: int
    topics: list[str]
    watch: list[str] = Field(default_factory=list)


class HackerNewsSettings(_StrictModel):
    min_points: int
    hours: int
    keywords: list[str]


class DigestSettings(_StrictModel):
    max_items: int
    dedup_days: int


class MoreSettings(_StrictModel):
    max_items: int = 5
    hn_min_points: int = 40
    lookback_hours: int = 96


class RssFeed(_StrictModel):
    name: str
    url: str
    official: bool


class RssSettings(_StrictModel):
    feeds: list[RssFeed]


class Settings(_StrictModel):
    timezone: str
    llm: LlmSettings
    github: GithubSettings
    hackernews: HackerNewsSettings
    digest: DigestSettings
    rss: RssSettings
    more: MoreSettings = Field(default_factory=MoreSettings)


class Secrets(BaseModel):
    discord_webhook_url: str | None = Field(default=None, repr=False)
    gemini_api_key: str | None = Field(default=None, repr=False)
    github_token: str | None = Field(default=None, repr=False)


def _clean_secret(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def load_settings(path: Path) -> Settings:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return Settings.model_validate(data)


def load_secrets(env: Mapping[str, str]) -> Secrets:
    return Secrets(
        discord_webhook_url=_clean_secret(env.get("DISCORD_WEBHOOK_URL")),
        gemini_api_key=_clean_secret(env.get("GEMINI_API_KEY")),
        github_token=_clean_secret(env.get("GITHUB_TOKEN")),
    )


def local_date(now: datetime, tz: str) -> date:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    return now.astimezone(ZoneInfo(tz)).date()


def item_id(canonical_url: str) -> str:
    return hashlib.sha256(canonical_url.encode("utf-8")).hexdigest()[:12]
