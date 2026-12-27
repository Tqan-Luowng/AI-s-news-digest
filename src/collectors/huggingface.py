from __future__ import annotations

import logging
from datetime import UTC, datetime

from src.config import Settings, item_id
from src.http import Http
from src.models import CollectResult, NewsItem, SourceStatus

logger = logging.getLogger(__name__)

_HF_MODELS_URL = "https://huggingface.co/api/models"
_DEFAULT_LIMIT = 20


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


def collect(cfg: Settings, http: Http, now: datetime) -> CollectResult:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")

    try:
        del cfg, now
        data = http.get_json(
            _HF_MODELS_URL,
            params={"sort": "trendingScore", "limit": _DEFAULT_LIMIT},
        )
        if not isinstance(data, list) or not data:
            return CollectResult(
                items=[],
                statuses=[
                    SourceStatus(
                        source="huggingface",
                        state="error",
                        detail="Empty HF trending response",
                    )
                ],
            )

        items: list[NewsItem] = []
        total = len(data)
        for idx, model in enumerate(data):
            if not isinstance(model, dict):
                continue
            model_id = str(model.get("id") or model.get("modelId") or "").strip()
            if not model_id:
                continue
            canonical = f"https://huggingface.co/{model_id}"
            likes = int(model.get("likes") or 0)
            downloads = int(model.get("downloads") or 0)
            metrics_label = f"❤ {likes:,} · ↓ {downloads:,}"
            published_at = _parse_iso(model.get("createdAt"))
            items.append(
                NewsItem(
                    id=item_id(canonical),
                    canonical_url=canonical,
                    title=model_id,
                    source="huggingface",
                    category="news",
                    pool="hf",
                    description="",
                    rank_score=float(total - idx),
                    metrics_label=metrics_label,
                    published_at=published_at,
                    is_official=False,
                )
            )

        if not items:
            return CollectResult(
                items=[],
                statuses=[
                    SourceStatus(
                        source="huggingface",
                        state="error",
                        detail="No valid HF models",
                    )
                ],
            )
        return CollectResult(
            items=items,
            statuses=[SourceStatus(source="huggingface", state="ok")],
        )
    except Exception as exc:
        logger.warning("Hugging Face collector failed: %s", exc)
        return CollectResult(
            items=[],
            statuses=[
                SourceStatus(source="huggingface", state="error", detail=str(exc))
            ],
        )
