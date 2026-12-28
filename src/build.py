from __future__ import annotations

import logging
import socket
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Literal

from src.checks import check_summary, filter_known
from src.collectors import github, hackernews, huggingface, rss
from src.config import Secrets, Settings, local_date
from src.content import fetch_docs
from src.dedup import drop_sent, merge_duplicates
from src.health import evaluate, missed_days
from src.http import Http
from src.llm import Llm, LlmError
from src.models import (
    CollectResult,
    DigestEntry,
    Health,
    HistoryEntry,
    NewsItem,
    Outbox,
    OutboxMessage,
    RunMode,
    Source,
    SourceStatus,
    Summary,
)
from src.rank import (
    Quota,
    apply_quotas,
    fallback_selection,
    quota_for_mode,
    rank_items,
    top_candidates,
)
from src.render import _safe_link_url, render_alert, render_digest, render_notice
from src.state import Store, digest_done, pending_messages

logger = logging.getLogger(__name__)

Collector = Callable[[Settings, Http, datetime], CollectResult]


@dataclass
class BuildReport:
    skipped: bool
    resumed: bool
    outbox: Outbox | None
    statuses: list[SourceStatus]


def _infer_source(fn: Callable[..., Any]) -> Source:
    hint = f"{getattr(fn, '__module__', '')} {getattr(fn, '__name__', '')}".lower()
    if "github" in hint:
        return "github"
    if "hackernews" in hint or "hn" in hint:
        return "hackernews"
    if "huggingface" in hint or "hf" in hint:
        return "huggingface"
    return "rss"


def _run_collector(
    fn: Callable[[], CollectResult],
    source_hint: Source,
) -> CollectResult:
    try:
        return fn()
    except Exception as exc:
        logger.warning("Collector %s failed: %s", source_hint, exc)
        return CollectResult(
            items=[],
            statuses=[
                SourceStatus(
                    source=source_hint,
                    state="error",
                    detail=str(exc) or exc.__class__.__name__,
                )
            ],
        )


def _match_entries_for_payload(
    payload: dict[str, Any],
    remaining: list[DigestEntry],
) -> tuple[list[DigestEntry], list[DigestEntry]]:
    blob = "\n".join(
        str(embed.get("description", ""))
        for embed in payload.get("embeds", [])
        if isinstance(embed, dict)
    )
    matched: list[DigestEntry] = []
    still_remaining: list[DigestEntry] = []
    for entry in remaining:
        safe_url = _safe_link_url(entry.item.canonical_url)
        token = f"]({safe_url})" if safe_url else entry.item.title.strip()
        if token and token in blob:
            matched.append(entry)
        else:
            still_remaining.append(entry)
    return matched, still_remaining


def _history_entry(entry: DigestEntry, run_date: date) -> HistoryEntry:
    return HistoryEntry(
        url=entry.item.canonical_url,
        related_urls=list(entry.item.related_urls),
        title=entry.item.title,
        source=entry.item.source,
        sent_date=run_date,
    )


def _build_outbox_messages(
    entries: list[DigestEntry],
    statuses: list[SourceStatus],
    alerts: list[str],
    *,
    now: datetime,
    tz: str,
    run_date: date,
    missed: int,
    mode: RunMode = "daily",
    alert_only: bool = False,
) -> list[OutboxMessage]:
    messages: list[OutboxMessage] = []
    idx = 0

    if alerts:
        messages.append(
            OutboxMessage(
                index=idx,
                kind="alert",
                payload=render_alert(alerts),
                item_ids=[],
                history=[],
            )
        )
        idx += 1

    if alert_only:
        if not messages:
            messages.append(
                OutboxMessage(
                    index=0,
                    kind="alert",
                    payload=render_alert(["LLM gặp sự cố; hủy bản tin thủ công."]),
                    item_ids=[],
                    history=[],
                )
            )
        return messages

    if not entries:
        messages.append(
            OutboxMessage(
                index=idx,
                kind="notice",
                payload=render_notice(
                    statuses, now=now, tz=tz, missed_days=missed, mode=mode
                ),
                item_ids=[],
                history=[],
            )
        )
        return messages

    payloads = render_digest(
        entries, statuses, now=now, tz=tz, missed_days=missed, mode=mode
    )
    remaining = list(entries)
    for pos, payload in enumerate(payloads):
        matched, remaining = _match_entries_for_payload(payload, remaining)
        if pos == len(payloads) - 1 and remaining:
            matched.extend(remaining)
            remaining = []
        messages.append(
            OutboxMessage(
                index=idx,
                kind="digest",
                payload=payload,
                item_ids=[e.item.id for e in matched],
                history=[_history_entry(e, run_date) for e in matched],
            )
        )
        idx += 1

    return messages


def _select_and_summarize_with_llm(
    candidates: list[NewsItem],
    history: list[HistoryEntry],
    run_date: date,
    cfg: Settings,
    http: Http,
    llm: Llm,
    quota: Quota,
    *,
    allow_fallback: bool = True,
) -> tuple[list[DigestEntry], bool]:
    if not candidates:
        return [], False

    llm_failed = False
    recent_cutoff = run_date - timedelta(days=7)
    recent_titles = [h.title for h in history if h.sent_date >= recent_cutoff]

    select_failed = False
    try:
        selection = llm.select(candidates, recent_titles, quota=quota)
    except LlmError as exc:
        logger.warning("LLM select failed, falling back: %s", exc)
        if not allow_fallback:
            return [], True
        llm_failed = True
        select_failed = True
        selection = fallback_selection(candidates, quota=quota)

    if select_failed:
        by_id = {item.id: item for item in candidates}
        selected_items = [by_id[iid] for iid in selection.selected_ids if iid in by_id]
    else:
        item_map = {item.id: item.model_copy(deep=True) for item in candidates}
        already_sent = {iid for iid in selection.already_sent_ids if iid in item_map}
        merged_out: set[str] = set()

        for cluster in selection.clusters:
            if cluster.primary_id not in item_map:
                continue
            if cluster.primary_id in already_sent:
                for mid in cluster.member_ids:
                    if mid in item_map:
                        merged_out.add(mid)
                continue
            primary = item_map[cluster.primary_id]
            seen_urls = {primary.canonical_url, *primary.related_urls}
            for mid in cluster.member_ids:
                if mid == cluster.primary_id or mid not in item_map:
                    continue
                member = item_map[mid]
                for url in (member.canonical_url, *member.related_urls):
                    if url and url not in seen_urls:
                        seen_urls.add(url)
                        primary.related_urls.append(url)
                merged_out.add(mid)

        excluded = already_sent | merged_out
        seen_selected: set[str] = set()
        initial_selected: list[NewsItem] = []
        for iid in selection.selected_ids:
            if iid in item_map and iid not in excluded and iid not in seen_selected:
                seen_selected.add(iid)
                initial_selected.append(item_map[iid])

        eligible_candidates = [
            item_map[item.id] for item in candidates if item.id not in excluded
        ]
        selected_items = apply_quotas(
            initial_selected, eligible_candidates, quota=quota
        )

    if not selected_items:
        return [], llm_failed

    docs = fetch_docs(selected_items, http, resolver=socket.getaddrinfo)
    readable_docs = [docs[item.id] for item in selected_items if docs[item.id].readable]

    summary_by_id: dict[str, Summary] = {}
    summarize_failed = False
    if readable_docs:
        try:
            raw_summaries = llm.summarize(readable_docs)
            valid_ids = {d.item_id for d in readable_docs}
            for summary in filter_known(raw_summaries, valid_ids):
                summary_by_id[summary.item_id] = summary
        except LlmError as exc:
            logger.warning("LLM summarize failed, falling back: %s", exc)
            llm_failed = True
            summarize_failed = True

    entries: list[DigestEntry] = []
    for item in selected_items:
        doc = docs[item.id]
        if not doc.readable:
            entries.append(
                DigestEntry(item=item, summary_vi=None, why_vi=None, ai_summarized=False)
            )
        elif summarize_failed or item.id not in summary_by_id:
            entries.append(
                DigestEntry(
                    item=item,
                    summary_vi=item.description.strip() or None,
                    why_vi=None,
                    ai_summarized=False,
                )
            )
        else:
            checked = check_summary(summary_by_id[item.id], item, doc)
            entries.append(
                DigestEntry(
                    item=item,
                    summary_vi=checked.summary_vi,
                    why_vi=checked.why_vi,
                    ai_summarized=True,
                )
            )

    return entries, llm_failed


def decide_action(
    *,
    mode: RunMode,
    request_id: str | None,
    existing: Outbox | None,
    health: Health,
    run_date: date,
) -> tuple[Literal["skip", "resume", "build"], RunMode]:
    """Decide skip/resume/build and effective RunMode from today's outbox and health."""
    same_request = bool(
        request_id
        and existing is not None
        and existing.run_date == run_date
        and existing.request_id == request_id
    )
    if same_request and existing is not None:
        if pending_messages(existing, run_date):
            return ("resume", existing.mode)
        if digest_done(existing, run_date):
            return ("skip", existing.mode)

    daily_completed = health.last_completed_date == run_date
    same_day_daily = (
        existing is not None
        and existing.run_date == run_date
        and existing.mode == "daily"
    )

    if mode in ("rebuild", "more") and not daily_completed:
        if same_day_daily and pending_messages(existing, run_date):
            return ("resume", "daily")
        if same_day_daily and digest_done(existing, run_date):
            return ("skip", "daily")
        return ("build", "daily")

    if mode == "rebuild":
        return ("build", "rebuild")

    if mode == "more":
        if pending_messages(existing, run_date):
            assert existing is not None
            return ("resume", existing.mode)
        return ("build", "more")

    # mode == "daily"
    if daily_completed:
        return ("skip", "daily")
    if same_day_daily and digest_done(existing, run_date):
        return ("skip", "daily")
    if same_day_daily and pending_messages(existing, run_date):
        return ("resume", "daily")
    return ("build", "daily")


def build(
    cfg: Settings,
    secrets: Secrets,
    store: Store,
    http: Http,
    now: datetime,
    *,
    llm: Llm | None,
    collectors: Sequence[Collector] | None = None,
    llm_fallback: bool = False,
    ignore_existing: bool = False,
    mode: RunMode = "daily",
    request_id: str | None = None,
) -> BuildReport:
    del secrets

    run_date = local_date(now, cfg.timezone)
    existing = store.load_outbox()
    health = store.load_health()

    if ignore_existing:
        effective_mode: RunMode = mode
    else:
        action, effective_mode = decide_action(
            mode=mode,
            request_id=request_id,
            existing=existing,
            health=health,
            run_date=run_date,
        )
        if action == "skip":
            return BuildReport(skipped=True, resumed=False, outbox=existing, statuses=[])
        if action == "resume":
            return BuildReport(skipped=False, resumed=True, outbox=existing, statuses=[])

    history = store.load_history()
    snapshots = store.load_snapshots()
    snapshots_dirty = False

    items: list[NewsItem] = []
    statuses: list[SourceStatus] = []

    if collectors is None:
        if effective_mode == "more":
            more_specs: tuple[tuple[Source, Callable[[], CollectResult]], ...] = (
                (
                    "rss",
                    lambda: rss.collect(
                        cfg, http, now, max_age_hours=cfg.more.lookback_hours
                    ),
                ),
                (
                    "hackernews",
                    lambda: hackernews.collect(
                        cfg,
                        http,
                        now,
                        min_points=cfg.more.hn_min_points,
                        hours=cfg.more.lookback_hours,
                        hits_per_page=500,
                    ),
                ),
            )
            for src, run_fn in more_specs:
                res = _run_collector(run_fn, src)
                items.extend(res.items)
                statuses.extend(res.statuses)
        else:
            non_gh_specs: tuple[tuple[Source, Collector], ...] = (
                ("rss", rss.collect),
                ("hackernews", hackernews.collect),
                ("huggingface", huggingface.collect),
            )
            for src, fn in non_gh_specs:
                res = _run_collector(lambda f=fn: f(cfg, http, now), src)
                items.extend(res.items)
                statuses.extend(res.statuses)

            hints = github.repos_from_items(items)
            gh_res = _run_collector(
                lambda: github.collect(cfg, http, now, snapshots, hint_repos=hints),
                "github",
            )
            items.extend(gh_res.items)
            statuses.extend(gh_res.statuses)
            snapshots_dirty = True
    else:
        for fn in collectors:
            src = _infer_source(fn)
            res = _run_collector(lambda f=fn: f(cfg, http, now), src)
            items.extend(res.items)
            statuses.extend(res.statuses)

    dedup_history = (
        [h for h in history if h.sent_date != run_date]
        if effective_mode == "rebuild"
        else history
    )

    merged = merge_duplicates(items)
    fresh = drop_sent(merged, dedup_history, now, days=cfg.digest.dedup_days)
    ranked = rank_items(fresh)
    candidates = top_candidates(ranked)

    if effective_mode == "daily":
        store.save_candidates(run_date, ranked)
        store.prune_candidates(run_date, days=30)

    quota = quota_for_mode(effective_mode, cfg)
    effective_llm_fallback = llm_fallback
    if llm is not None:
        entries, llm_err = _select_and_summarize_with_llm(
            candidates,
            dedup_history,
            run_date,
            cfg,
            http,
            llm,
            quota,
            allow_fallback=(effective_mode == "daily"),
        )
        effective_llm_fallback = effective_llm_fallback or llm_err
    elif effective_mode in ("rebuild", "more") and effective_llm_fallback:
        entries = []
    else:
        selection = fallback_selection(candidates, quota=quota)
        by_id = {item.id: item for item in candidates}
        selected_items = [by_id[iid] for iid in selection.selected_ids if iid in by_id]
        entries = [
            DigestEntry(
                item=item,
                summary_vi=item.description.strip() or None,
                why_vi=None,
                ai_summarized=False,
            )
            for item in selected_items
        ]

    official_feeds = {f.name for f in cfg.rss.feeds if f.official}
    health_report, new_health = evaluate(
        statuses,
        health,
        llm_fallback=effective_llm_fallback,
        official_feeds=official_feeds,
    )
    missed = missed_days(health, run_date)
    alert_only = effective_mode in ("rebuild", "more") and effective_llm_fallback
    alerts = list(health_report.alerts)
    reasons = list(health_report.reasons)
    if alert_only:
        manual_msg = "LLM gặp sự cố; hủy bản tin thủ công (không gửi bản dự phòng)."
        alerts = [
            manual_msg if "chế độ dự phòng" in line else line for line in alerts
        ]
        reasons = [
            manual_msg if "chế độ dự phòng" in line else line for line in reasons
        ]

    messages = _build_outbox_messages(
        entries,
        statuses,
        alerts,
        now=now,
        tz=cfg.timezone,
        run_date=run_date,
        missed=missed,
        mode=effective_mode,
        alert_only=alert_only,
    )
    outbox = Outbox(
        run_date=run_date,
        degraded=health_report.degraded,
        reasons=reasons,
        messages=messages,
        mode=effective_mode,
        request_id=request_id,
    )

    store.save_outbox(outbox)
    if effective_mode == "daily":
        store.save_health(new_health)
        if snapshots_dirty:
            store.save_snapshots(snapshots, now)

    return BuildReport(skipped=False, resumed=False, outbox=outbox, statuses=statuses)
