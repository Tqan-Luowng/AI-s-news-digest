from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

Source = Literal["github", "hackernews", "huggingface", "rss"]
Pool = Literal["new_repo", "rising_repo", "hn", "hf", "lab"]
RunMode = Literal["daily", "rebuild", "more"]


class NewsItem(BaseModel):
    id: str
    canonical_url: str
    title: str
    source: Source
    category: Literal["repo", "news"]
    pool: Pool
    description: str = ""
    rank_score: float = 0.0
    metrics_label: str = ""
    published_at: datetime | None = None
    is_official: bool = False
    related_urls: list[str] = Field(default_factory=list)


class SourceStatus(BaseModel):
    source: Source
    state: Literal["ok", "empty", "error"]
    detail: str = ""
    feeds: dict[str, str] = Field(default_factory=dict)


class CollectResult(BaseModel):
    items: list[NewsItem]
    statuses: list[SourceStatus]


class Cluster(BaseModel):
    primary_id: str
    member_ids: list[str]


class Selection(BaseModel):
    selected_ids: list[str]
    clusters: list[Cluster] = Field(default_factory=list)
    already_sent_ids: list[str] = Field(default_factory=list)


class Summary(BaseModel):
    item_id: str
    summary_vi: str
    why_vi: str | None = None
    evidence_quote: str


class DigestEntry(BaseModel):
    item: NewsItem
    summary_vi: str | None
    why_vi: str | None
    ai_summarized: bool


class HistoryEntry(BaseModel):
    url: str
    related_urls: list[str] = Field(default_factory=list)
    title: str
    source: Source
    sent_date: date


class OutboxMessage(BaseModel):
    index: int
    kind: Literal["alert", "digest", "notice"]
    payload: dict[str, Any]
    item_ids: list[str]
    history: list[HistoryEntry]
    status: Literal["pending", "sent"] = "pending"
    sent_at: datetime | None = None


class Outbox(BaseModel):
    run_date: date
    degraded: bool = False
    reasons: list[str] = Field(default_factory=list)
    messages: list[OutboxMessage]
    mode: RunMode = "daily"
    request_id: str | None = None


class Health(BaseModel):
    consecutive_failures: dict[str, int] = Field(default_factory=dict)
    last_completed_date: date | None = None


class StarPoint(BaseModel):
    ts: datetime
    stars: int
