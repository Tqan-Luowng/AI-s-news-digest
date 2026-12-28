from __future__ import annotations

from datetime import datetime, timezone

from src.models import DigestEntry, NewsItem, SourceStatus
from src.render import escape_markdown, render_alert, render_digest, render_notice

UTC = timezone.utc
NOW = datetime(2026, 12, 27, 23, 17, tzinfo=UTC)


def _statuses(hf_state: str = "ok") -> list[SourceStatus]:
    return [
        SourceStatus(source="github", state="ok"),
        SourceStatus(source="hackernews", state="ok"),
        SourceStatus(source="huggingface", state=hf_state),  # type: ignore[arg-type]
        SourceStatus(source="rss", state="ok"),
    ]


def _entry(
    item_id: str,
    *,
    category: str = "repo",
    title: str | None = None,
    url: str | None = None,
    metrics_label: str = "⭐ 1,240 · ≈+180/24h",
    summary_vi: str | None = "Tóm tắt ngắn gọn bằng tiếng Việt.",
    why_vi: str | None = "Hữu ích cho đội ngũ AI.",
    ai_summarized: bool = True,
    related_urls: list[str] | None = None,
) -> DigestEntry:
    pool = "new_repo" if category == "repo" else "hn"
    source = "github" if category == "repo" else "hackernews"
    item = NewsItem(
        id=item_id,
        canonical_url=url or f"https://github.com/org/{item_id}",
        title=title if title is not None else f"org/{item_id}",
        source=source,
        category=category,  # type: ignore[arg-type]
        pool=pool,  # type: ignore[arg-type]
        metrics_label=metrics_label,
        related_urls=related_urls or [],
    )
    return DigestEntry(
        item=item,
        summary_vi=summary_vi,
        why_vi=why_vi,
        ai_summarized=ai_summarized,
    )


def _msg_total_chars(payload: dict) -> int:
    total = 0
    for emb in payload["embeds"]:
        total += len(emb.get("title", ""))
        total += len(emb.get("description", ""))
        total += len(emb.get("footer", {}).get("text", ""))
    return total


def _all_text(payloads: list[dict]) -> str:
    parts: list[str] = []
    for p in payloads:
        for e in p["embeds"]:
            parts.append(e.get("title", ""))
            parts.append(e.get("description", ""))
            parts.append(e.get("footer", {}).get("text", ""))
    return "\n".join(parts)


def test_a8_limits() -> None:
    long_sum = "Câu tóm tắt dài về AI và kỹ thuật phần mềm. " * 25
    long_why = "Điểm đáng chú ý rất quan trọng cho kỹ sư. " * 10
    entries = [
        _entry(f"repo-{i}", category="repo", summary_vi=long_sum, why_vi=long_why)
        for i in range(5)
    ] + [
        _entry(f"news-{i}", category="news", url=f"https://example.com/{i}", summary_vi=long_sum, why_vi=long_why)
        for i in range(5)
    ]
    payloads = render_digest(entries, _statuses(), now=NOW, tz="Asia/Ho_Chi_Minh", missed_days=0)
    assert len(payloads) >= 2
    for p in payloads:
        assert p["allowed_mentions"] == {"parse": []}
        assert len(p["embeds"]) <= 10
        assert _msg_total_chars(p) <= 5500
        for emb in p["embeds"]:
            assert len(emb["title"]) <= 256
            assert len(emb["description"]) <= 3800


def test_a8_no_entry_split() -> None:
    entries = [
        _entry(f"r{i}", category="repo", summary_vi=f"UNIQUE-SUMMARY-{i} " + ("x " * 400), why_vi=f"UNIQUE-WHY-{i}")
        for i in range(5)
    ]
    payloads = render_digest(entries, _statuses(), now=NOW, tz="Asia/Ho_Chi_Minh", missed_days=0)
    embeds = [emb for p in payloads for emb in p["embeds"]]
    for i in range(5):
        marker_title = f"org/r{i}"
        marker_sum = f"UNIQUE-SUMMARY-{i}"
        marker_why = f"UNIQUE-WHY-{i}"
        matches = [
            emb
            for emb in embeds
            if marker_title in emb["description"]
            and marker_sum in emb["description"]
            and marker_why in emb["description"]
        ]
        assert len(matches) == 1


def test_oversized_single_entry_stays_within_limits() -> None:
    huge = _entry("huge", summary_vi="từ dài " * 1000, why_vi="lý do " * 200)
    payloads = render_digest([huge], _statuses(), now=NOW, tz="Asia/Ho_Chi_Minh", missed_days=0)
    assert len(payloads) == 1
    assert len(payloads[0]["embeds"]) == 1
    emb = payloads[0]["embeds"][0]
    assert len(emb["description"]) <= 3800
    assert _msg_total_chars(payloads[0]) <= 5500


def test_a8_overflow_makes_second_message() -> None:
    long_sum = "Nội dung rất dài. " * 100
    entries = [_entry(f"r{i}", category="repo", summary_vi=long_sum) for i in range(4)] + [
        _entry(f"n{i}", category="news", url=f"https://example.com/{i}", summary_vi=long_sum) for i in range(4)
    ]
    payloads = render_digest(entries, _statuses(), now=NOW, tz="Asia/Ho_Chi_Minh", missed_days=0)
    assert len(payloads) >= 2
    assert payloads[-1]["embeds"][-1].get("footer", {}).get("text")
    assert all(not emb.get("footer") for p in payloads[:-1] for emb in p["embeds"])


def test_review4_mentions_and_markdown_escaped() -> None:
    raw = "@everyone @here [x](http://e.com) `b` *bold*"
    esc = escape_markdown(raw)
    assert "@everyone" not in esc
    assert "@here" not in esc
    assert "[x](http://e.com)" not in esc
    assert "`b`" not in esc

    entry = _entry("evil", title=raw, summary_vi="Có @everyone và [click](https://bad.test) `code`")
    payloads = render_digest([entry], _statuses(), now=NOW, tz="Asia/Ho_Chi_Minh", missed_days=0)
    text = _all_text(payloads)
    assert "@everyone" not in text
    assert "@here" not in text
    assert "[x](http://e.com)" not in text
    assert "[click](https://bad.test)" not in text
    assert "`b`" not in text
    assert "`code`" not in text


def test_allowed_mentions_empty_parse() -> None:
    p = render_digest([_entry("a")], _statuses(), now=NOW, tz="Asia/Ho_Chi_Minh", missed_days=0)[0]
    assert p["allowed_mentions"] == {"parse": []}
    assert render_notice(_statuses(), now=NOW, tz="Asia/Ho_Chi_Minh", missed_days=0)["allowed_mentions"] == {"parse": []}
    assert render_alert(["boom"])["allowed_mentions"] == {"parse": []}


def test_no_why_line_when_none() -> None:
    entry = _entry("a", why_vi=None)
    text = _all_text(render_digest([entry], _statuses(), now=NOW, tz="Asia/Ho_Chi_Minh", missed_days=0))
    assert "Đáng chú ý" not in text


def test_unsummarized_label() -> None:
    entry = _entry("a", summary_vi="Mô tả gốc.", ai_summarized=False)
    text = _all_text(render_digest([entry], _statuses(), now=NOW, tz="Asia/Ho_Chi_Minh", missed_days=0))
    assert "chưa tóm tắt bằng AI" in text


def test_rate_label_only_when_present_in_metrics() -> None:
    e_no_rate = _entry("a", metrics_label="⭐ 1,240")
    e_with_rate = _entry("b", metrics_label="⭐ 1,240 · ≈+180/24h")
    t_no = _all_text(render_digest([e_no_rate], _statuses(), now=NOW, tz="Asia/Ho_Chi_Minh", missed_days=0))
    t_yes = _all_text(render_digest([e_with_rate], _statuses(), now=NOW, tz="Asia/Ho_Chi_Minh", missed_days=0))
    assert "/24h" not in t_no
    assert "≈+180/24h" in t_yes


def test_related_links_rendering() -> None:
    entry = _entry(
        "a",
        related_urls=[
            "https://news.ycombinator.com/item?id=123",
            "https://huggingface.co/org/model",
            "https://github.com/org/repo",
            "https://www.openai.com/blog/x",
        ],
    )
    text = _all_text(render_digest([entry], _statuses(), now=NOW, tz="Asia/Ho_Chi_Minh", missed_days=0))
    assert "Liên quan: HN · HF · GitHub · openai.com" in text


def test_header_date_is_vn() -> None:
    payloads = render_digest([_entry("a")], _statuses(), now=NOW, tz="Asia/Ho_Chi_Minh", missed_days=0)
    assert "28/12/2026" in payloads[0]["embeds"][0]["title"]


def test_colors_repo_and_news() -> None:
    entries = [
        _entry("r1", category="repo"),
        _entry("n1", category="news", url="https://example.com/n1"),
    ]
    payloads = render_digest(entries, _statuses(), now=NOW, tz="Asia/Ho_Chi_Minh", missed_days=0)
    embeds = [emb for p in payloads for emb in p["embeds"]]
    assert embeds[0]["color"] == 0x2563EB
    assert embeds[1]["color"] == 0x7C3AED


def test_footer_has_status_and_missed_days() -> None:
    payloads = render_digest([_entry("a")], _statuses(hf_state="error"), now=NOW, tz="Asia/Ho_Chi_Minh", missed_days=2)
    footer_text = payloads[-1]["embeds"][-1]["footer"]["text"]
    assert "GitHub ✓ · HN ✓ · HF ✗ · RSS ✓" in footer_text
    assert "Lỡ 2 ngày" in footer_text


def test_notice_when_no_entries() -> None:
    notice = render_notice(_statuses(), now=NOW, tz="Asia/Ho_Chi_Minh", missed_days=1)
    assert notice["allowed_mentions"] == {"parse": []}
    emb = notice["embeds"][0]
    assert "28/12/2026" in emb["title"]
    assert "không có mục mới" in emb["description"].lower()
    assert "Lỡ 1 ngày" in emb["footer"]["text"]

    # render_digest with empty entries returns [notice]
    digest_empty = render_digest([], _statuses(), now=NOW, tz="Asia/Ho_Chi_Minh", missed_days=1)
    assert digest_empty == [notice]


def test_alert_payload() -> None:
    alert = render_alert(["GitHub lỗi", "Kiểm tra @everyone `x`"])
    assert alert["allowed_mentions"] == {"parse": []}
    emb = alert["embeds"][0]
    assert "Cảnh báo" in emb["title"]
    assert "GitHub lỗi" in emb["description"]
    assert "@everyone" not in emb["description"]
    assert "`x`" not in emb["description"]


def test_render_digest_rebuild_titles() -> None:
    entries = [
        _entry("r1", category="repo"),
        _entry("n1", category="news", url="https://example.com/n1"),
    ]
    payloads = render_digest(
        entries, _statuses(), now=NOW, tz="Asia/Ho_Chi_Minh", missed_days=0, mode="rebuild"
    )
    titles = [e["title"] for p in payloads for e in p["embeds"]]
    assert titles == [
        "Bản làm lại · Repo GitHub · 28/12/2026",
        "Bản làm lại · Model & tin AI · 28/12/2026",
    ]


def test_render_digest_more_title() -> None:
    entries = [_entry("n1", category="news", url="https://example.com/n1")]
    payloads = render_digest(
        entries,
        [SourceStatus(source="hackernews", state="ok"), SourceStatus(source="rss", state="ok")],
        now=NOW,
        tz="Asia/Ho_Chi_Minh",
        missed_days=0,
        mode="more",
    )
    assert len(payloads) == 1
    assert payloads[0]["embeds"][0]["title"] == "Đọc thêm · 28/12/2026"
    assert payloads[0]["embeds"][0]["footer"]["text"] == "HN ✓ · RSS ✓"


def test_render_notice_more_copy() -> None:
    notice = render_notice(
        [SourceStatus(source="hackernews", state="ok"), SourceStatus(source="rss", state="ok")],
        now=NOW,
        tz="Asia/Ho_Chi_Minh",
        missed_days=0,
        mode="more",
    )
    emb = notice["embeds"][0]
    assert emb["title"] == "Đọc thêm · 28/12/2026"
    assert emb["description"] == "Hết bài mới đáng đọc."
