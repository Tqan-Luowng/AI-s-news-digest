from __future__ import annotations

import re
from datetime import datetime
from urllib.parse import urlparse

from src.config import local_date
from src.health import footer as health_footer
from src.models import DigestEntry, RunMode, SourceStatus

COLOR_REPO = 0x2563EB
COLOR_NEWS = 0x7C3AED
COLOR_ALERT = 0xDC2626

MAX_TITLE = 256
MAX_DESCRIPTION = 3800
MAX_MESSAGE_CHARS = 5500
MAX_EMBEDS = 10
MAX_FOOTER = 2048

_MD_SPECIAL = re.compile(r"([\\*_~`\[\]()|>])")
_SCHEME_RE = re.compile(r"\b(https?)(://)", re.IGNORECASE)
_DOMAIN_LABELS: dict[str, str] = {
    "news.ycombinator.com": "HN",
    "huggingface.co": "HF",
    "github.com": "GitHub",
}


def escape_markdown(text: str) -> str:
    """Neutralize Discord mentions, autolinks, code fences, and markdown formatting."""
    if not text:
        return ""
    escaped = _MD_SPECIAL.sub(r"\\\1", text)
    escaped = escaped.replace("@", "@\u200b")
    escaped = _SCHEME_RE.sub(lambda m: f"{m.group(1)}\u200b{m.group(2)}", escaped)
    return escaped


def _truncate_at_word(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    if limit == 1:
        return "…"
    cut = text[: limit - 1]
    space_idx = cut.rfind(" ")
    if space_idx > limit // 2:
        cut = cut[:space_idx]
    return cut.rstrip() + "…"


def _safe_link_url(url: str) -> str | None:
    stripped = url.strip()
    parsed = urlparse(stripped)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return None
    return stripped.replace(" ", "%20").replace("(", "%28").replace(")", "%29")


def _related_label(url: str) -> str | None:
    host = urlparse(url.strip()).netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    if not host:
        return None
    return _DOMAIN_LABELS.get(host, host)


def _format_related_line(related_urls: list[str]) -> str | None:
    labels: list[str] = []
    seen: set[str] = set()
    for url in related_urls:
        label = _related_label(url)
        if label and label not in seen:
            seen.add(label)
            labels.append(escape_markdown(label))
    if not labels:
        return None
    return f"Liên quan: {' · '.join(labels)}"


def _build_entry_text(entry: DigestEntry, *, summary_override: str | None = None, why_override: str | None = None) -> str:
    item = entry.item
    safe_title = escape_markdown(item.title.strip() or item.id)
    safe_url = _safe_link_url(item.canonical_url)
    title_part = f"[{safe_title}]({safe_url})" if safe_url else safe_title

    metrics = item.metrics_label.strip()
    header = f"{title_part} · {escape_markdown(metrics)}" if metrics else title_part

    lines = [header]

    raw_summary = entry.summary_vi if summary_override is None else summary_override
    if raw_summary and raw_summary.strip():
        summary_line = escape_markdown(raw_summary.strip())
        if not entry.ai_summarized:
            summary_line = f"{summary_line} *(chưa tóm tắt bằng AI)*"
        lines.append(summary_line)
    elif not entry.ai_summarized:
        lines.append("*(chưa tóm tắt bằng AI)*")

    raw_why = entry.why_vi if why_override is None else why_override
    if raw_why and raw_why.strip():
        lines.append(f"→ Đáng chú ý: {escape_markdown(raw_why.strip())}")

    related_line = _format_related_line(item.related_urls)
    if related_line:
        lines.append(related_line)

    return "\n".join(lines)


def _format_entry(entry: DigestEntry) -> str:
    block = _build_entry_text(entry)
    if len(block) <= MAX_DESCRIPTION:
        return block

    # Keep the entry intact inside a single embed by trimming summary/why if oversized
    why_text = entry.why_vi.strip() if entry.why_vi and entry.why_vi.strip() else None
    summary_text = entry.summary_vi.strip() if entry.summary_vi and entry.summary_vi.strip() else None

    if why_text and len(why_text) > 400:
        why_text = _truncate_at_word(why_text, 400)
        block = _build_entry_text(entry, summary_override=summary_text, why_override=why_text)
        if len(block) <= MAX_DESCRIPTION:
            return block

    if summary_text:
        base_len = len(_build_entry_text(entry, summary_override="", why_override=why_text))
        budget = max(0, MAX_DESCRIPTION - base_len - 16)
        trimmed_summary = _truncate_at_word(summary_text, budget) if budget > 0 else ""
        block = _build_entry_text(entry, summary_override=trimmed_summary, why_override=why_text)
        if len(block) <= MAX_DESCRIPTION:
            return block

    if why_text:
        block = _build_entry_text(entry, summary_override="", why_override=None)
        if len(block) <= MAX_DESCRIPTION:
            return block

    return _truncate_at_word(block, MAX_DESCRIPTION)


def _embed_size(embed: dict, extra_footer_len: int = 0) -> int:
    return (
        len(embed.get("title", ""))
        + len(embed.get("description", ""))
        + len(embed.get("footer", {}).get("text", ""))
        + extra_footer_len
    )


def _section_embeds(entries: list[DigestEntry], *, base_title: str, color: int) -> list[dict]:
    if not entries:
        return []

    chunks: list[str] = []
    current: list[str] = []
    current_len = 0

    for entry in entries:
        block = _format_entry(entry)
        sep_len = 2 if current else 0
        if current and current_len + sep_len + len(block) > MAX_DESCRIPTION:
            chunks.append("\n\n".join(current))
            current = [block]
            current_len = len(block)
        else:
            current.append(block)
            current_len += sep_len + len(block)

    if current:
        chunks.append("\n\n".join(current))

    embeds: list[dict] = []
    for idx, desc in enumerate(chunks):
        title = base_title if idx == 0 else _truncate_at_word(f"{base_title} (tiếp {idx + 1})", MAX_TITLE)
        embeds.append({"title": _truncate_at_word(title, MAX_TITLE), "description": desc, "color": color})
    return embeds


def _pack_messages(embeds: list[dict], footer_text: str) -> list[dict]:
    safe_footer = _truncate_at_word(footer_text, MAX_FOOTER)
    messages: list[dict] = []
    current_embeds: list[dict] = []
    current_chars = 0

    last_idx = len(embeds) - 1
    for idx, embed in enumerate(embeds):
        reserve = len(safe_footer) if idx == last_idx else 0
        emb_chars = _embed_size(embed, extra_footer_len=reserve)
        if current_embeds and (
            len(current_embeds) >= MAX_EMBEDS or current_chars + emb_chars > MAX_MESSAGE_CHARS
        ):
            messages.append({"embeds": current_embeds, "allowed_mentions": {"parse": []}})
            current_embeds = []
            current_chars = 0
        current_embeds.append(embed)
        current_chars += emb_chars

    if current_embeds:
        if safe_footer:
            current_embeds[-1]["footer"] = {"text": safe_footer}
        messages.append({"embeds": current_embeds, "allowed_mentions": {"parse": []}})

    return messages


def render_notice(
    statuses: list[SourceStatus],
    *,
    now: datetime,
    tz: str,
    missed_days: int,
    mode: RunMode = "daily",
) -> dict:
    """Render single-message notice when no new items are available."""
    date_str = local_date(now, tz).strftime("%d/%m/%Y")
    footer_text = _truncate_at_word(health_footer(statuses, missed_days), MAX_FOOTER)
    if mode == "more":
        title = f"Đọc thêm · {date_str}"
        description = "Hết bài mới đáng đọc."
    elif mode == "rebuild":
        title = f"Bản làm lại · {date_str}"
        description = "Hôm nay không có mục mới đáng chú ý."
    else:
        title = f"Bản tin AI & SE · {date_str}"
        description = "Hôm nay không có mục mới đáng chú ý."
    embed: dict = {
        "title": _truncate_at_word(title, MAX_TITLE),
        "description": description,
        "color": COLOR_NEWS,
    }
    if footer_text:
        embed["footer"] = {"text": footer_text}
    return {"embeds": [embed], "allowed_mentions": {"parse": []}}


def render_digest(
    entries: list[DigestEntry],
    statuses: list[SourceStatus],
    *,
    now: datetime,
    tz: str,
    missed_days: int,
    mode: RunMode = "daily",
) -> list[dict]:
    """Render digest entries into Discord webhook payloads respecting size limits."""
    if not entries:
        return [
            render_notice(
                statuses, now=now, tz=tz, missed_days=missed_days, mode=mode
            )
        ]

    date_str = local_date(now, tz).strftime("%d/%m/%Y")
    footer_text = health_footer(statuses, missed_days)

    if mode == "more":
        embeds = _section_embeds(
            entries,
            base_title=f"Đọc thêm · {date_str}",
            color=COLOR_NEWS,
        )
        return _pack_messages(embeds, footer_text)

    repo_entries = [e for e in entries if e.item.category == "repo"]
    news_entries = [e for e in entries if e.item.category != "repo"]

    if mode == "rebuild":
        repo_title = f"Bản làm lại · Repo GitHub · {date_str}"
        news_title = f"Bản làm lại · Model & tin AI · {date_str}"
    else:
        repo_title = f"Repo GitHub nổi bật · {date_str}"
        news_title = f"Model & tin AI nổi bật · {date_str}"

    embeds: list[dict] = []
    embeds.extend(_section_embeds(repo_entries, base_title=repo_title, color=COLOR_REPO))
    embeds.extend(_section_embeds(news_entries, base_title=news_title, color=COLOR_NEWS))

    return _pack_messages(embeds, footer_text)


def render_alert(lines: list[str]) -> dict:
    """Render standalone alert message sent before the digest when degraded or alerting."""
    safe_lines = [escape_markdown(line) for line in lines if line.strip()]
    description = "\n".join(safe_lines) or "Hệ thống phát hiện sự cố khi tạo bản tin."
    return {
        "embeds": [
            {
                "title": "Cảnh báo bản tin AI & SE",
                "description": _truncate_at_word(description, MAX_DESCRIPTION),
                "color": COLOR_ALERT,
            }
        ],
        "allowed_mentions": {"parse": []},
    }
