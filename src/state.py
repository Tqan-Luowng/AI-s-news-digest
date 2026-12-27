from __future__ import annotations

import json
import os
import tempfile
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter, ValidationError

from src.models import (
    Health,
    HistoryEntry,
    NewsItem,
    Outbox,
    OutboxMessage,
    StarPoint,
)

_HISTORY_ADAPTER = TypeAdapter(list[HistoryEntry])
_SNAPSHOTS_ADAPTER = TypeAdapter(dict[str, list[StarPoint]])
_ITEMS_ADAPTER = TypeAdapter(list[NewsItem])


class StateError(Exception):
    """Raised when an existing state file cannot be parsed or validated."""


def _require_aware(now: datetime) -> datetime:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    return now.astimezone(UTC)


class Store:
    def __init__(self, data_dir: Path, *, readonly: bool = False) -> None:
        self.data_dir = Path(data_dir)
        self.readonly = readonly

    @property
    def _outbox_path(self) -> Path:
        return self.data_dir / "outbox.json"

    @property
    def _history_path(self) -> Path:
        return self.data_dir / "history.json"

    @property
    def _health_path(self) -> Path:
        return self.data_dir / "health.json"

    @property
    def _snapshots_path(self) -> Path:
        return self.data_dir / "star_snapshots.json"

    @property
    def _candidates_dir(self) -> Path:
        return self.data_dir / "candidates"

    def _read_json(self, path: Path) -> Any:
        try:
            text = path.read_text(encoding="utf-8")
            return json.loads(text)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise StateError(f"Corrupt state file {path}: {exc}") from exc

    def _atomic_write_json(self, path: Path, payload: Any) -> None:
        if self.readonly:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        serialized = json.dumps(payload, ensure_ascii=False, indent=2)
        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=path.parent,
                prefix=f".{path.name}.",
                suffix=".tmp",
                delete=False,
            ) as tmp:
                tmp_path = tmp.name
                tmp.write(serialized)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp_path, path)
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def load_outbox(self) -> Outbox | None:
        if not self._outbox_path.exists():
            return None
        raw = self._read_json(self._outbox_path)
        try:
            return Outbox.model_validate(raw)
        except ValidationError as exc:
            raise StateError(f"Invalid outbox schema in {self._outbox_path}: {exc}") from exc

    def save_outbox(self, o: Outbox) -> None:
        self._atomic_write_json(self._outbox_path, o.model_dump(mode="json"))

    def load_history(self) -> list[HistoryEntry]:
        if not self._history_path.exists():
            return []
        raw = self._read_json(self._history_path)
        try:
            return _HISTORY_ADAPTER.validate_python(raw)
        except ValidationError as exc:
            raise StateError(
                f"Invalid history schema in {self._history_path}: {exc}"
            ) from exc

    def save_history(self, h: list[HistoryEntry], now: datetime) -> None:
        cutoff = _require_aware(now).date() - timedelta(days=180)
        kept = [entry for entry in h if entry.sent_date >= cutoff]
        self._atomic_write_json(
            self._history_path,
            _HISTORY_ADAPTER.dump_python(kept, mode="json"),
        )

    def load_health(self) -> Health:
        if not self._health_path.exists():
            return Health()
        raw = self._read_json(self._health_path)
        try:
            return Health.model_validate(raw)
        except ValidationError as exc:
            raise StateError(f"Invalid health schema in {self._health_path}: {exc}") from exc

    def save_health(self, h: Health) -> None:
        self._atomic_write_json(self._health_path, h.model_dump(mode="json"))

    def load_snapshots(self) -> dict[str, list[StarPoint]]:
        if not self._snapshots_path.exists():
            return {}
        raw = self._read_json(self._snapshots_path)
        try:
            return _SNAPSHOTS_ADAPTER.validate_python(raw)
        except ValidationError as exc:
            raise StateError(
                f"Invalid snapshots schema in {self._snapshots_path}: {exc}"
            ) from exc

    def save_snapshots(self, s: dict[str, list[StarPoint]], now: datetime) -> None:
        cutoff = _require_aware(now) - timedelta(days=14)
        pruned: dict[str, list[StarPoint]] = {}
        for repo, points in s.items():
            kept_points = [pt for pt in points if _require_aware(pt.ts) >= cutoff]
            if kept_points:
                pruned[repo] = kept_points
        self._atomic_write_json(
            self._snapshots_path,
            _SNAPSHOTS_ADAPTER.dump_python(pruned, mode="json"),
        )

    def save_candidates(self, day: date, items: list[NewsItem]) -> None:
        path = self._candidates_dir / f"{day.isoformat()}.json"
        self._atomic_write_json(
            path,
            _ITEMS_ADAPTER.dump_python(items, mode="json"),
        )

    def prune_candidates(self, today: date, days: int = 30) -> None:
        if self.readonly or not self._candidates_dir.exists():
            return
        cutoff = today - timedelta(days=days)
        for path in self._candidates_dir.glob("*.json"):
            try:
                file_day = date.fromisoformat(path.stem)
            except ValueError:
                continue
            if file_day < cutoff:
                path.unlink()


def digest_done(o: Outbox | None, run_date: date) -> bool:
    if o is None or o.run_date != run_date or not o.messages:
        return False
    return all(msg.status == "sent" for msg in o.messages)


def pending_messages(o: Outbox | None, run_date: date) -> list[OutboxMessage]:
    if o is None or o.run_date != run_date:
        return []
    return sorted(
        (msg for msg in o.messages if msg.status == "pending"),
        key=lambda msg: msg.index,
    )
