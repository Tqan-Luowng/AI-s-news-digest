from __future__ import annotations

import logging
import re
import unicodedata

from pydantic import BaseModel, Field

from src.content import ContentDoc
from src.models import NewsItem, Summary

logger = logging.getLogger(__name__)

MAX_SUMMARY_CHARS = 220
MAX_WHY_CHARS = 140
MIN_QUOTE_CHARS = 20

_MD_LINK_RE = re.compile(r"\[[^\]]*\]\([^)]*\)")
_URL_RE = re.compile(r"(?:https?://|discord://|www\.)\S+", re.IGNORECASE)
_DISCORD_MENTION_RE = re.compile(r"<[@#][!&]?\d+>")
_AT_MENTION_RE = re.compile(r"(?<!\w)@[A-Za-z0-9_.-]+")
_MD_SYNTAX_RE = re.compile(r"[*_`~>#]+")
_SPACE_RE = re.compile(r"\s+")
_NUMBER_RE = re.compile(r"\d+(?:[.,]\d+)*")


class CheckResult(BaseModel):
    summary_vi: str | None
    why_vi: str | None
    rejected: list[str] = Field(default_factory=list)


def normalize_text(s: str) -> str:
    text = unicodedata.normalize("NFKC", s)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = _MD_SYNTAX_RE.sub(" ", text)
    text = text.casefold()
    return _SPACE_RE.sub(" ", text).strip()


def _normalize_number_token(token: str) -> str:
    if "," not in token and "." not in token:
        return token

    has_comma = "," in token
    has_dot = "." in token

    if has_comma and has_dot:
        # The last separator is the decimal marker; the other is thousands.
        last_comma = token.rfind(",")
        last_dot = token.rfind(".")
        dec_sep = "," if last_comma > last_dot else "."
        thou_sep = "." if dec_sep == "," else ","
        cleaned = token.replace(thou_sep, "").replace(dec_sep, ".")
        return _strip_trailing_decimal_zeros(cleaned)

    sep = "," if has_comma else "."
    parts = token.split(sep)

    # Single separator: exact 3 trailing digits means thousands unless leading "0".
    if len(parts) == 2:
        left, right = parts
        if len(right) == 3 and left != "0":
            return left + right
        return _strip_trailing_decimal_zeros(f"{left}.{right}")

    # Multiple identical separators: if all groups after the first have length 3
    # and the leading group is not "0", treat as thousands separators.
    if parts[0] != "0" and all(len(p) == 3 for p in parts[1:]):
        return "".join(parts)

    # Otherwise keep dotted representation (e.g. version numbers like 3.12.0).
    return token.replace(",", ".")


def _strip_trailing_decimal_zeros(num: str) -> str:
    if "." not in num:
        return num
    left, right = num.split(".", 1)
    stripped = right.rstrip("0")
    return f"{left}.{stripped}" if stripped else left


def extract_numbers(s: str) -> set[str]:
    normalized = unicodedata.normalize("NFKC", s)
    return {_normalize_number_token(m.group(0)) for m in _NUMBER_RE.finditer(normalized)}


def _strip_links_and_mentions(s: str) -> str:
    text = _MD_LINK_RE.sub("", s)
    text = _URL_RE.sub("", text)
    text = _DISCORD_MENTION_RE.sub("", text)
    text = _AT_MENTION_RE.sub("", text)
    text = _SPACE_RE.sub(" ", text).strip()
    # Clean dangling space before basic punctuation left by removals
    text = re.sub(r"\s+([.,;:!?])", r"\1", text)
    return text.strip()


def _cut_at_word_boundary(s: str, max_len: int) -> str:
    text = s.strip()
    if len(text) <= max_len:
        return text
    prefix = text[:max_len]
    if not text[max_len].isspace():
        last_space = prefix.rfind(" ")
        if last_space > 0:
            prefix = prefix[:last_space]
    return prefix.rstrip()


def filter_known(summaries: list[Summary], valid_ids: set[str]) -> list[Summary]:
    kept: list[Summary] = []
    for summary in summaries:
        if summary.item_id not in valid_ids:
            logger.warning("Dropped summary with unknown item_id=%s", summary.item_id)
            continue
        kept.append(summary)
    return kept


def check_summary(s: Summary, item: NewsItem, doc: ContentDoc) -> CheckResult:
    rejected: list[str] = []

    summary_vi: str | None = s.summary_vi
    why_vi: str | None = s.why_vi

    cleaned_summary = _strip_links_and_mentions(summary_vi)
    if cleaned_summary != summary_vi.strip():
        reason = f"item={s.item_id}: removed URL/link/mention from summary_vi"
        logger.warning(reason)
        rejected.append(reason)
    summary_vi = cleaned_summary or None

    if why_vi is not None:
        cleaned_why = _strip_links_and_mentions(why_vi)
        if cleaned_why != why_vi.strip():
            reason = f"item={s.item_id}: removed URL/link/mention from why_vi"
            logger.warning(reason)
            rejected.append(reason)
        why_vi = cleaned_why or None

    # 1. Verify evidence quote for why_vi
    norm_quote = normalize_text(s.evidence_quote)
    norm_doc = normalize_text(doc.text)
    if why_vi is not None and (len(norm_quote) < MIN_QUOTE_CHARS or norm_quote not in norm_doc):
        reason = (
            f"item={s.item_id}: dropped why_vi (evidence_quote length={len(norm_quote)} "
            f"or not substring of content)"
        )
        logger.warning(reason)
        rejected.append(reason)
        why_vi = None

    # 2. Verify numbers against doc.text + trusted item title/metrics_label
    allowed_numbers = (
        extract_numbers(doc.text)
        | extract_numbers(item.title)
        | extract_numbers(item.metrics_label)
    )

    if summary_vi is not None:
        unknown_summary_nums = extract_numbers(summary_vi) - allowed_numbers
        if unknown_summary_nums:
            reason = (
                f"item={s.item_id}: summary_vi contains unknown numbers "
                f"{sorted(unknown_summary_nums)}; falling back to description"
            )
            logger.warning(reason)
            rejected.append(reason)
            fallback = _strip_links_and_mentions(item.description) if item.description else ""
            summary_vi = _cut_at_word_boundary(fallback, MAX_SUMMARY_CHARS) if fallback else None

    if why_vi is not None:
        unknown_why_nums = extract_numbers(why_vi) - allowed_numbers
        if unknown_why_nums:
            reason = (
                f"item={s.item_id}: dropped why_vi (unknown numbers "
                f"{sorted(unknown_why_nums)})"
            )
            logger.warning(reason)
            rejected.append(reason)
            why_vi = None

    # 3. Enforce max lengths at word boundaries
    if summary_vi is not None and len(summary_vi) > MAX_SUMMARY_CHARS:
        reason = f"item={s.item_id}: truncated summary_vi from {len(summary_vi)} to <={MAX_SUMMARY_CHARS}"
        logger.warning(reason)
        rejected.append(reason)
        summary_vi = _cut_at_word_boundary(summary_vi, MAX_SUMMARY_CHARS)

    if why_vi is not None and len(why_vi) > MAX_WHY_CHARS:
        reason = f"item={s.item_id}: truncated why_vi from {len(why_vi)} to <={MAX_WHY_CHARS}"
        logger.warning(reason)
        rejected.append(reason)
        why_vi = _cut_at_word_boundary(why_vi, MAX_WHY_CHARS)

    return CheckResult(summary_vi=summary_vi, why_vi=why_vi, rejected=rejected)
