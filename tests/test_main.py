from datetime import UTC, date, datetime
from pathlib import Path

import httpx
import pytest

from src import main as main_mod
from src.collectors import github as gh_mod
from src.models import Outbox, OutboxMessage
from src.state import Store


@pytest.fixture(autouse=True)
def _no_github_sleep(monkeypatch):
    monkeypatch.setattr(gh_mod, "_TOPIC_SLEEP_SECONDS", 0.0)


def _mock_all_sources(discord_calls: list[httpx.Request]) -> httpx.MockTransport:
    hn_json = Path("tests/fixtures/hn_search.json").read_text(encoding="utf-8")
    hf_json = Path("tests/fixtures/hf_trending.json").read_text(encoding="utf-8")
    gh_json = Path("tests/fixtures/github_search.json").read_text(encoding="utf-8")
    rss_xml = Path("tests/fixtures/rss_simon.atom").read_text(encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if "discord.com" in host:
            discord_calls.append(request)
            return httpx.Response(200, json={"id": "1"})
        if "algolia.com" in host:
            return httpx.Response(200, text=hn_json, headers={"Content-Type": "application/json"})
        if "huggingface.co" in host and "/api/models" in request.url.path:
            return httpx.Response(200, text=hf_json, headers={"Content-Type": "application/json"})
        if "api.github.com" in host:
            return httpx.Response(200, text=gh_json, headers={"Content-Type": "application/json"})
        return httpx.Response(200, text=rss_xml, headers={"Content-Type": "application/xml"})

    return httpx.MockTransport(handler)


def _dir_digest(path: Path) -> dict[str, bytes]:
    if not path.exists():
        return {}
    return {
        str(p.relative_to(path)): p.read_bytes()
        for p in sorted(path.rglob("*"))
        if p.is_file()
    }


def test_a9_dry_run_no_webhook_no_data_change(tmp_path, monkeypatch, capsys):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    before = _dir_digest(data_dir)
    discord_calls: list[httpx.Request] = []
    monkeypatch.setattr(main_mod, "_now", lambda: datetime(2026, 12, 27, 22, 17, tzinfo=UTC))

    code = main_mod.main(
        ["run", "--dry-run", "--no-llm", "--data-dir", str(data_dir)],
        env={"DISCORD_WEBHOOK_URL": "https://discord.com/api/webhooks/1/tok"},
        transport=_mock_all_sources(discord_calls),
    )
    out = capsys.readouterr().out
    assert code == 0
    assert discord_calls == []
    assert _dir_digest(data_dir) == before
    assert out.strip() != ""


def test_dry_run_previews_even_when_today_done(tmp_path, monkeypatch, capsys):
    data_dir = tmp_path / "data"
    now = datetime(2026, 12, 27, 22, 17, tzinfo=UTC)
    store = Store(data_dir)
    store.save_outbox(
        Outbox(
            run_date=date(2026, 12, 28),
            messages=[
                OutboxMessage(
                    index=0,
                    kind="digest",
                    payload={"embeds": [], "allowed_mentions": {"parse": []}},
                    item_ids=["a"],
                    history=[],
                    status="sent",
                    sent_at=now,
                )
            ],
        )
    )
    before = _dir_digest(data_dir)
    discord_calls: list[httpx.Request] = []
    monkeypatch.setattr(main_mod, "_now", lambda: now)

    code = main_mod.main(
        ["run", "--dry-run", "--no-llm", "--data-dir", str(data_dir)],
        env={"DISCORD_WEBHOOK_URL": "https://discord.com/api/webhooks/1/tok"},
        transport=_mock_all_sources(discord_calls),
    )
    out = capsys.readouterr().out
    assert code == 0
    assert discord_calls == []
    assert _dir_digest(data_dir) == before
    assert "DRY-RUN" in out or "28/12/2026" in out or "Bản tin" in out


def test_check_exit_codes(tmp_path, monkeypatch):
    now = datetime(2026, 12, 27, 22, 17, tzinfo=UTC)
    monkeypatch.setattr(main_mod, "_now", lambda: now)
    data_dir = tmp_path / "data"
    store = Store(data_dir)

    store.save_outbox(Outbox(run_date=date(2026, 12, 28), degraded=False, messages=[]))
    assert main_mod.main(["check", "--data-dir", str(data_dir)], env={}) == 0

    store.save_outbox(Outbox(run_date=date(2026, 12, 28), degraded=True, reasons=["boom"], messages=[]))
    assert main_mod.main(["check", "--data-dir", str(data_dir)], env={}) == 1

    # Old day degraded should not fail today's check
    store.save_outbox(Outbox(run_date=date(2026, 12, 27), degraded=True, reasons=["old"], messages=[]))
    assert main_mod.main(["check", "--data-dir", str(data_dir)], env={}) == 0


def test_send_exit_code_on_failure(tmp_path, monkeypatch):
    now = datetime(2026, 12, 27, 22, 17, tzinfo=UTC)
    monkeypatch.setattr(main_mod, "_now", lambda: now)
    data_dir = tmp_path / "data"
    store = Store(data_dir)
    store.save_outbox(
        Outbox(
            run_date=date(2026, 12, 28),
            messages=[
                OutboxMessage(
                    index=0,
                    kind="digest",
                    payload={"embeds": [{"title": "t", "description": "d"}], "allowed_mentions": {"parse": []}},
                    item_ids=["a"],
                    history=[],
                    status="pending",
                )
            ],
        )
    )

    def fail_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="discord down")

    code = main_mod.main(
        ["send", "--data-dir", str(data_dir)],
        env={"DISCORD_WEBHOOK_URL": "https://discord.com/api/webhooks/1/tok"},
        transport=httpx.MockTransport(fail_handler),
    )
    assert code == 1


def test_did_work_output(tmp_path, monkeypatch):
    now = datetime(2026, 12, 27, 22, 17, tzinfo=UTC)
    monkeypatch.setattr(main_mod, "_now", lambda: now)
    data_dir = tmp_path / "data"
    gh_out = tmp_path / "github_output.txt"
    discord_calls: list[httpx.Request] = []

    code1 = main_mod.main(
        ["build", "--no-llm", "--data-dir", str(data_dir)],
        env={"GITHUB_OUTPUT": str(gh_out)},
        transport=_mock_all_sources(discord_calls),
    )
    assert code1 == 0
    assert "did_work=true" in gh_out.read_text(encoding="utf-8")

    # Mark outbox sent, then re-run -> did_work=false
    store = Store(data_dir)
    ob = store.load_outbox()
    assert ob is not None
    for m in ob.messages:
        m.status = "sent"
        m.sent_at = now
    store.save_outbox(ob)

    gh_out.write_text("", encoding="utf-8")
    code2 = main_mod.main(
        ["build", "--no-llm", "--data-dir", str(data_dir)],
        env={"GITHUB_OUTPUT": str(gh_out)},
        transport=_mock_all_sources(discord_calls),
    )
    assert code2 == 0
    assert "did_work=false" in gh_out.read_text(encoding="utf-8")


def test_resumed_sets_did_work_true(tmp_path, monkeypatch):
    now = datetime(2026, 12, 27, 22, 17, tzinfo=UTC)
    monkeypatch.setattr(main_mod, "_now", lambda: now)
    data_dir = tmp_path / "data"
    store = Store(data_dir)
    store.save_outbox(
        Outbox(
            run_date=date(2026, 12, 28),
            messages=[
                OutboxMessage(
                    index=0,
                    kind="digest",
                    payload={"embeds": [], "allowed_mentions": {"parse": []}},
                    item_ids=["a"],
                    history=[],
                    status="pending",
                )
            ],
        )
    )
    gh_out = tmp_path / "github_output.txt"
    code = main_mod.main(
        ["build", "--no-llm", "--data-dir", str(data_dir)],
        env={"GITHUB_OUTPUT": str(gh_out)},
        transport=_mock_all_sources([]),
    )
    assert code == 0
    assert "did_work=true" in gh_out.read_text(encoding="utf-8")


def test_cli_rejects_unknown_mode():
    with pytest.raises(SystemExit) as exc:
        main_mod.main(["build", "--mode", "bogus"], env={})
    assert exc.value.code == 2


def test_cli_passes_mode_and_github_run_id_to_build(tmp_path, monkeypatch):
    captured: dict = {}

    def fake_build(*args, **kwargs):
        captured.update(kwargs)
        return main_mod.BuildReport(skipped=True, resumed=False, outbox=None, statuses=[])

    monkeypatch.setattr(main_mod, "build", fake_build)
    code = main_mod.main(
        ["build", "--no-llm", "--mode", "rebuild", "--data-dir", str(tmp_path / "data")],
        env={"GITHUB_RUN_ID": "998877"},
        transport=_mock_all_sources([]),
    )
    assert code == 0
    assert captured["mode"] == "rebuild"
    assert captured["request_id"] == "998877"


def test_cli_blank_github_run_id_becomes_none(tmp_path, monkeypatch):
    captured: dict = {}

    def fake_build(*args, **kwargs):
        captured.update(kwargs)
        return main_mod.BuildReport(skipped=True, resumed=False, outbox=None, statuses=[])

    monkeypatch.setattr(main_mod, "build", fake_build)
    code = main_mod.main(
        ["run", "--dry-run", "--no-llm", "--mode", "more", "--data-dir", str(tmp_path / "data")],
        env={"GITHUB_RUN_ID": "   "},
        transport=_mock_all_sources([]),
    )
    assert code == 0
    assert captured["mode"] == "more"
    assert captured["request_id"] is None
