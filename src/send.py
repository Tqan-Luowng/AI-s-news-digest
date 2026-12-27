from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime

from src.notifier import Notifier, SendError
from src.state import Store, digest_done, pending_messages


@dataclass
class SendReport:
    sent: int
    failed: bool
    error: str | None


def send_pending(
    store: Store,
    notifier: Notifier,
    run_date: date,
    now: datetime,
) -> SendReport:
    """Send pending outbox messages for run_date sequentially, persisting after each."""
    outbox = store.load_outbox()
    if outbox is None or outbox.run_date != run_date:
        return SendReport(sent=0, failed=False, error=None)

    pending = pending_messages(outbox, run_date)
    history = store.load_history()
    sent_count = 0

    for msg in pending:
        try:
            notifier.send(msg.payload)
        except SendError as exc:
            return SendReport(sent=sent_count, failed=True, error=str(exc))

        msg.status = "sent"
        msg.sent_at = now
        history.extend(msg.history)
        store.save_outbox(outbox)
        store.save_history(history, now)
        sent_count += 1

    if digest_done(outbox, run_date):
        health = store.load_health()
        if health.last_completed_date != run_date:
            health.last_completed_date = run_date
            store.save_health(health)

    return SendReport(sent=sent_count, failed=False, error=None)
