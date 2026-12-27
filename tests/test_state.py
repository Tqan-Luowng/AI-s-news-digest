import hashlib
import os
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from src.models import (
    Health,
    HistoryEntry,
    NewsItem,
    Outbox,
    OutboxMessage,
    StarPoint,
)
from src.state import StateError, Store, digest_done, pending_messages


def _tree_digest(root: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    if not root.exists():
        return result
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        if p.is_dir():
            result[rel] = "<DIR>"
        else:
            result[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    return result


def _sample_outbox(run_date: date, statuses: list[str]) -> Outbox:
    msgs = [
        OutboxMessage(
            index=i,
            kind="digest",
            payload={"embeds": [{"title": f"m{i}"}], "allowed_mentions": {"parse": []}},
            item_ids=[f"id{i}"],
            history=[
                HistoryEntry(
                    url=f"https://example.com/{i}",
                    title=f"Item {i}",
                    source="rss",
                    sent_date=run_date,
                )
            ],
            status=st,  # type: ignore[arg-type]
            sent_at=(
                datetime(2026, 12, 28, 0, 0, tzinfo=UTC) if st == "sent" else None
            ),
        )
        for i, st in enumerate(statuses)
    ]
    return Outbox(run_date=run_date, messages=msgs)


def _sample_item(i: int = 1) -> NewsItem:
    return NewsItem(
        id=f"abc00000000{i}",
        canonical_url=f"https://example.com/item-{i}",
        title=f"Item {i}",
        source="rss",
        category="news",
        pool="lab",
    )


def test_roundtrip_all(tmp_path):
    now = datetime(2026, 12, 28, 0, 0, tzinfo=UTC)
    store = Store(tmp_path)

    outbox = _sample_outbox(date(2026, 12, 28), ["pending", "sent"])
    store.save_outbox(outbox)
    assert store.load_outbox() == outbox

    history = [
        HistoryEntry(
            url="https://example.com/1",
            related_urls=["https://news.ycombinator.com/item?id=1"],
            title="One",
            source="rss",
            sent_date=date(2026, 12, 20),
        )
    ]
    store.save_history(history, now)
    assert store.load_history() == history

    health = Health(
        consecutive_failures={"rss:OpenAI": 2},
        last_completed_date=date(2026, 12, 27),
    )
    store.save_health(health)
    assert store.load_health() == health

    snapshots = {
        "owner/repo": [
            StarPoint(ts=now - timedelta(days=1), stars=100),
            StarPoint(ts=now, stars=150),
        ]
    }
    store.save_snapshots(snapshots, now)
    assert store.load_snapshots() == snapshots

    store.save_candidates(date(2026, 12, 28), [_sample_item(1), _sample_item(2)])
    cand_path = tmp_path / "candidates" / "2026-12-28.json"
    assert cand_path.exists()
    assert "Item 1" in cand_path.read_text(encoding="utf-8")


def test_atomic_write_keeps_old_on_failure(tmp_path, monkeypatch):
    store = Store(tmp_path)
    original = Health(consecutive_failures={"github": 1})
    store.save_health(original)
    health_file = tmp_path / "health.json"
    old_bytes = health_file.read_bytes()

    def boom(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError, match="disk full"):
        store.save_health(Health(consecutive_failures={"github": 99}))

    assert health_file.read_bytes() == old_bytes
    assert list(tmp_path.glob("*.tmp")) == []


def test_missing_files_are_empty(tmp_path):
    store = Store(tmp_path)
    assert store.load_outbox() is None
    assert store.load_history() == []
    assert store.load_health() == Health()
    assert store.load_snapshots() == {}


def test_corrupt_json_raises(tmp_path):
    (tmp_path / "history.json").write_text("{bad", encoding="utf-8")
    (tmp_path / "outbox.json").write_text("not json", encoding="utf-8")
    (tmp_path / "health.json").write_text("{bad", encoding="utf-8")
    (tmp_path / "star_snapshots.json").write_text("[", encoding="utf-8")

    store = Store(tmp_path)
    with pytest.raises(StateError):
        store.load_history()
    with pytest.raises(StateError):
        store.load_outbox()
    with pytest.raises(StateError):
        store.load_health()
    with pytest.raises(StateError):
        store.load_snapshots()


def test_invalid_schema_raises_state_error(tmp_path):
    (tmp_path / "history.json").write_text('{"oops": 1}', encoding="utf-8")
    (tmp_path / "health.json").write_text(
        '{"consecutive_failures": "not-a-dict"}', encoding="utf-8"
    )
    (tmp_path / "star_snapshots.json").write_text("[]", encoding="utf-8")
    (tmp_path / "outbox.json").write_text('{"run_date": "bad"}', encoding="utf-8")

    store = Store(tmp_path)
    with pytest.raises(StateError):
        store.load_history()
    with pytest.raises(StateError):
        store.load_health()
    with pytest.raises(StateError):
        store.load_snapshots()
    with pytest.raises(StateError):
        store.load_outbox()


def test_readonly_changes_nothing(tmp_path):
    now = datetime(2026, 12, 28, 0, 0, tzinfo=UTC)
    data_dir = tmp_path / "data"
    rw = Store(data_dir)
    rw.save_health(Health(consecutive_failures={"hn": 1}))
    rw.save_candidates(date(2026, 11, 1), [_sample_item(1)])  # old candidate

    before = _tree_digest(data_dir)
    ro = Store(data_dir, readonly=True)
    ro.save_outbox(_sample_outbox(date(2026, 12, 28), ["pending"]))
    ro.save_history(
        [
            HistoryEntry(
                url="https://example.com/a",
                title="A",
                source="rss",
                sent_date=date(2026, 12, 28),
            )
        ],
        now,
    )
    ro.save_health(Health(consecutive_failures={"hn": 9}))
    ro.save_snapshots({"o/r": [StarPoint(ts=now, stars=10)]}, now)
    ro.save_candidates(date(2026, 12, 28), [_sample_item(2)])
    ro.prune_candidates(date(2026, 12, 28), days=30)

    assert _tree_digest(data_dir) == before

    # Also on a directory that does not exist yet
    empty_dir = tmp_path / "nonexistent"
    ro_empty = Store(empty_dir, readonly=True)
    ro_empty.save_health(Health())
    ro_empty.prune_candidates(date(2026, 12, 28))
    assert not empty_dir.exists()


def test_prunes_by_age(tmp_path):
    now = datetime(2026, 12, 28, 6, 0, tzinfo=UTC)
    today = now.date()
    store = Store(tmp_path)

    # history: > 180 days dropped, 179 days kept
    h = [
        HistoryEntry(
            url="https://example.com/old",
            title="Old",
            source="rss",
            sent_date=today - timedelta(days=181),
        ),
        HistoryEntry(
            url="https://example.com/keep",
            title="Keep",
            source="rss",
            sent_date=today - timedelta(days=179),
        ),
    ]
    store.save_history(h, now)
    loaded_h = store.load_history()
    assert [e.url for e in loaded_h] == ["https://example.com/keep"]

    # snapshots: > 14 days dropped
    snaps = {
        "keep/repo": [
            StarPoint(ts=now - timedelta(days=15), stars=10),
            StarPoint(ts=now - timedelta(days=13), stars=20),
        ],
        "drop/repo": [
            StarPoint(ts=now - timedelta(days=15), stars=5),
        ],
    }
    store.save_snapshots(snaps, now)
    loaded_s = store.load_snapshots()
    assert list(loaded_s.keys()) == ["keep/repo"]
    assert len(loaded_s["keep/repo"]) == 1
    assert loaded_s["keep/repo"][0].stars == 20

    # candidates: > 30 days deleted, <= 30 days kept
    old_day = today - timedelta(days=31)
    keep_day = today - timedelta(days=29)
    store.save_candidates(old_day, [_sample_item(1)])
    store.save_candidates(keep_day, [_sample_item(2)])
    non_date_file = tmp_path / "candidates" / "notes.json"
    non_date_file.write_text("{}", encoding="utf-8")

    store.prune_candidates(today, days=30)
    assert not (tmp_path / "candidates" / f"{old_day.isoformat()}.json").exists()
    assert (tmp_path / "candidates" / f"{keep_day.isoformat()}.json").exists()
    assert non_date_file.exists()


def test_digest_done_and_pending():
    run_date = date(2026, 12, 28)
    old_date = date(2026, 12, 27)

    assert digest_done(None, run_date) is False
    assert pending_messages(None, run_date) == []

    all_sent = _sample_outbox(run_date, ["sent", "sent"])
    assert digest_done(all_sent, run_date) is True
    assert pending_messages(all_sent, run_date) == []

    partial = _sample_outbox(run_date, ["sent", "pending", "pending"])
    assert digest_done(partial, run_date) is False
    assert [m.index for m in pending_messages(partial, run_date)] == [1, 2]

    old_outbox = _sample_outbox(old_date, ["pending", "pending"])
    assert digest_done(old_outbox, run_date) is False
    assert pending_messages(old_outbox, run_date) == []

    old_done = _sample_outbox(old_date, ["sent"])
    assert digest_done(old_done, run_date) is False
    assert pending_messages(old_done, run_date) == []

    empty_msgs = Outbox(run_date=run_date, messages=[])
    assert digest_done(empty_msgs, run_date) is False
    assert pending_messages(empty_msgs, run_date) == []
