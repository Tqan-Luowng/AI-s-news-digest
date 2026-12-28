from __future__ import annotations

import json
import logging
from datetime import date, datetime, timezone
from pathlib import Path

import httpx
import pytest

from src.http import Http, setup_logging
from src.models import Health, HistoryEntry, Outbox, OutboxMessage
from src.notifier import Notifier, SendError
from src.send import SendReport, send_pending
from src.state import Store

UTC = timezone.utc
TODAY = date(2026, 12, 28)
NOW = datetime(2026, 12, 28, 0, 17, tzinfo=UTC)
WEBHOOK = "https://discord.com/api/webhooks/123456789/super-secret-token"


def _msg(index: int, *, status: str = "pending", kind: str = "digest") -> OutboxMessage:
    return OutboxMessage(
        index=index,
        kind=kind,  # type: ignore[arg-type]
        payload={
            "embeds": [{"title": f"Msg {index}", "description": f"Body {index}", "color": 0x2563EB}],
            "allowed_mentions": {"parse": []},
        },
        item_ids=[f"item-{index}"],
        history=[
            HistoryEntry(
                url=f"https://example.com/{index}",
                title=f"Title {index}",
                source="hackernews",
                sent_date=TODAY,
            )
        ],
        status=status,  # type: ignore[arg-type]
    )


def test_posts_with_wait_true_and_exact_payload() -> None:
    captured: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        captured.append(req)
        return httpx.Response(200, json={"id": "999"})

    http = Http(secrets=[WEBHOOK], transport=httpx.MockTransport(handler), sleep=lambda _: None)
    notifier = Notifier(WEBHOOK, http)
    payload = {"embeds": [{"title": "Hi", "description": "World"}], "allowed_mentions": {"parse": []}}
    notifier.send(payload)

    assert len(captured) == 1
    req = captured[0]
    assert req.method == "POST"
    assert req.url.params.get("wait") == "true"
    assert json.loads(req.content) == payload


def test_429_retry_after_then_ok() -> None:
    calls = 0
    sleeps: list[float] = []

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(429, json={"message": "rate limited", "retry_after": 1.5, "global": False})
        return httpx.Response(200, json={"id": "1"})

    http = Http(secrets=[WEBHOOK], transport=httpx.MockTransport(handler), sleep=sleeps.append)
    Notifier(WEBHOOK, http).send({"embeds": [], "allowed_mentions": {"parse": []}})

    assert calls == 2
    assert sleeps == [1.5]


def test_5xx_raises_and_not_retried() -> None:
    calls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(500, text="internal error")

    http = Http(secrets=[WEBHOOK], transport=httpx.MockTransport(handler), sleep=lambda _: None)
    with pytest.raises(SendError) as exc_info:
        Notifier(WEBHOOK, http).send({"embeds": [], "allowed_mentions": {"parse": []}})

    assert calls == 1
    assert WEBHOOK not in str(exc_info.value)


def test_non_2xx_response_raises_send_error() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "https://example.com"})

    http = Http(secrets=[WEBHOOK], transport=httpx.MockTransport(handler), sleep=lambda _: None)
    with pytest.raises(SendError):
        Notifier(WEBHOOK, http).send({"embeds": [], "allowed_mentions": {"parse": []}})


def test_a6_resume_sends_only_missing(tmp_path: Path) -> None:
    store = Store(tmp_path)
    outbox = Outbox(
        run_date=TODAY,
        messages=[_msg(0), _msg(1), _msg(2)],
    )
    store.save_outbox(outbox)

    sent_payloads_run1: list[dict] = []

    def handler_fail_second(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        sent_payloads_run1.append(body)
        if len(sent_payloads_run1) == 2:
            return httpx.Response(500, text="boom")
        return httpx.Response(200, json={"id": str(len(sent_payloads_run1))})

    http1 = Http(secrets=[WEBHOOK], transport=httpx.MockTransport(handler_fail_second), sleep=lambda _: None)
    report1 = send_pending(store, Notifier(WEBHOOK, http1), TODAY, NOW)

    assert isinstance(report1, SendReport)
    assert report1.sent == 1
    assert report1.failed is True
    assert report1.error is not None

    saved1 = store.load_outbox()
    assert saved1 is not None
    assert [m.status for m in saved1.messages] == ["sent", "pending", "pending"]
    assert saved1.messages[0].sent_at == NOW
    assert [h.url for h in store.load_history()] == ["https://example.com/0"]
    assert store.load_health().last_completed_date is None

    # Second run succeeds -> sends ONLY messages 1 and 2 with exact stored payloads
    sent_payloads_run2: list[dict] = []

    def handler_ok(req: httpx.Request) -> httpx.Response:
        sent_payloads_run2.append(json.loads(req.content))
        return httpx.Response(200, json={"id": "ok"})

    http2 = Http(secrets=[WEBHOOK], transport=httpx.MockTransport(handler_ok), sleep=lambda _: None)
    report2 = send_pending(store, Notifier(WEBHOOK, http2), TODAY, NOW)

    assert report2.sent == 2
    assert report2.failed is False
    assert report2.error is None
    assert sent_payloads_run2 == [outbox.messages[1].payload, outbox.messages[2].payload]

    saved2 = store.load_outbox()
    assert saved2 is not None
    assert [m.status for m in saved2.messages] == ["sent", "sent", "sent"]
    assert [h.url for h in store.load_history()] == [
        "https://example.com/0",
        "https://example.com/1",
        "https://example.com/2",
    ]
    assert store.load_health().last_completed_date == TODAY


def test_completion_sets_last_completed_date(tmp_path: Path) -> None:
    store = Store(tmp_path)
    store.save_health(Health(last_completed_date=date(2026, 12, 27)))
    store.save_outbox(Outbox(run_date=TODAY, messages=[_msg(0)]))

    http = Http(
        secrets=[WEBHOOK],
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"id": "1"})),
        sleep=lambda _: None,
    )
    report = send_pending(store, Notifier(WEBHOOK, http), TODAY, NOW)

    assert report == SendReport(sent=1, failed=False, error=None)
    assert store.load_health().last_completed_date == TODAY


def test_old_day_pending_ignored(tmp_path: Path) -> None:
    store = Store(tmp_path)
    old_day = date(2026, 12, 27)
    store.save_outbox(Outbox(run_date=old_day, messages=[_msg(0)]))

    called = False

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200)

    http = Http(secrets=[WEBHOOK], transport=httpx.MockTransport(handler), sleep=lambda _: None)
    report = send_pending(store, Notifier(WEBHOOK, http), TODAY, NOW)

    assert called is False
    assert report == SendReport(sent=0, failed=False, error=None)
    assert store.load_health().last_completed_date is None


def test_a10_error_and_log_never_contain_webhook(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    setup_logging([WEBHOOK])
    store = Store(tmp_path)
    store.save_outbox(Outbox(run_date=TODAY, messages=[_msg(0)]))

    def handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"failed connecting to {WEBHOOK}")

    # Intentionally omit WEBHOOK from Http secrets to verify Notifier redacts independently
    http = Http(transport=httpx.MockTransport(handler), sleep=lambda _: None)
    with caplog.at_level(logging.DEBUG):
        report = send_pending(store, Notifier(WEBHOOK, http), TODAY, NOW)

    assert report.failed is True
    assert report.error is not None
    assert WEBHOOK not in report.error
    assert "super-secret-token" not in report.error
    assert WEBHOOK not in caplog.text
    assert "super-secret-token" not in caplog.text


def test_send_upserts_history_on_same_url_and_date(tmp_path: Path) -> None:
    store = Store(tmp_path)
    store.save_history(
        [
            HistoryEntry(
                url="https://example.com/a",
                related_urls=["https://news.ycombinator.com/item?id=1"],
                title="Old Title",
                source="hackernews",
                sent_date=TODAY,
            )
        ],
        NOW,
    )
    msg = OutboxMessage(
        index=0,
        kind="digest",
        payload={"embeds": [{"title": "Rebuild", "description": "Body"}], "allowed_mentions": {"parse": []}},
        item_ids=["a"],
        history=[
            HistoryEntry(
                url="https://example.com/a",
                related_urls=["https://huggingface.co/org/model"],
                title="Updated Title",
                source="rss",
                sent_date=TODAY,
            )
        ],
        status="pending",
    )
    store.save_outbox(Outbox(run_date=TODAY, mode="rebuild", messages=[msg]))

    http = Http(
        secrets=[WEBHOOK],
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"id": "1"})),
        sleep=lambda _: None,
    )
    report = send_pending(store, Notifier(WEBHOOK, http), TODAY, NOW)
    assert report == SendReport(sent=1, failed=False, error=None)

    saved = store.load_history()
    assert len(saved) == 1
    assert saved[0].url == "https://example.com/a"
    assert saved[0].title == "Updated Title"
    assert saved[0].related_urls == [
        "https://news.ycombinator.com/item?id=1",
        "https://huggingface.co/org/model",
    ]


def test_send_keeps_same_url_on_different_dates(tmp_path: Path) -> None:
    store = Store(tmp_path)
    yesterday = date(2026, 12, 27)
    store.save_history(
        [
            HistoryEntry(
                url="https://example.com/0",
                title="Yesterday",
                source="hackernews",
                sent_date=yesterday,
            )
        ],
        NOW,
    )
    store.save_outbox(Outbox(run_date=TODAY, mode="daily", messages=[_msg(0)]))

    http = Http(
        secrets=[WEBHOOK],
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"id": "1"})),
        sleep=lambda _: None,
    )
    send_pending(store, Notifier(WEBHOOK, http), TODAY, NOW)
    saved = store.load_history()
    assert len(saved) == 2
    assert {h.sent_date for h in saved} == {yesterday, TODAY}


def test_send_non_daily_does_not_modify_health_file(tmp_path: Path) -> None:
    for mode in ("more", "rebuild"):
        sub = tmp_path / mode
        store = Store(sub)
        store.save_health(Health(consecutive_failures={"github": 1}, last_completed_date=date(2026, 12, 27)))
        health_before = (sub / "health.json").read_bytes()
        store.save_outbox(Outbox(run_date=TODAY, mode=mode, messages=[_msg(0)]))  # type: ignore[arg-type]

        http = Http(
            secrets=[WEBHOOK],
            transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"id": "1"})),
            sleep=lambda _: None,
        )
        report = send_pending(store, Notifier(WEBHOOK, http), TODAY, NOW)
        assert report == SendReport(sent=1, failed=False, error=None)
        assert (sub / "health.json").read_bytes() == health_before
