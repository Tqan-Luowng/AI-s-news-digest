from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path

import httpx

from src.build import BuildReport, build
from src.config import Secrets, Settings, load_secrets, load_settings, local_date
from src.http import Http, setup_logging
from src.llm import GeminiLlm, Llm
from src.models import Outbox
from src.notifier import Notifier
from src.send import send_pending
from src.state import Store


def _resolve_llm(
    cfg: Settings,
    secrets: Secrets,
    *,
    no_llm: bool,
    dry_run: bool,
) -> tuple[Llm | None, bool]:
    if no_llm:
        return None, False
    if secrets.gemini_api_key:
        return (
            GeminiLlm(
                secrets.gemini_api_key,
                cfg.llm.model,
                cfg.llm.fallback_model,
            ),
            False,
        )
    # Missing GEMINI_API_KEY on a real run (without --no-llm) degrades the digest.
    return None, not dry_run


def _now() -> datetime:
    return datetime.now(UTC)


def _write_github_output(env: Mapping[str, str], did_work: bool) -> None:
    out_path = env.get("GITHUB_OUTPUT")
    if not out_path:
        return
    value = "true" if did_work else "false"
    with Path(out_path).open("a", encoding="utf-8") as fh:
        fh.write(f"did_work={value}\n")


def _print_preview(outbox: Outbox) -> None:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    print(f"=== DRY-RUN PREVIEW · {outbox.run_date.isoformat()} (degraded={outbox.degraded}) ===")
    if outbox.reasons:
        print("Reasons: " + "; ".join(outbox.reasons))
    for msg in outbox.messages:
        print(f"\n--- Message {msg.index} [{msg.kind}] ---")
        for embed in msg.payload.get("embeds", []):
            title = embed.get("title", "")
            desc = embed.get("description", "")
            footer = embed.get("footer", {}).get("text", "")
            if title:
                print(title)
            if desc:
                print(desc)
            if footer:
                print(f"[{footer}]")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ai-news-digest")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--config", type=Path, default=Path("config/sources.yaml"))
        p.add_argument("--data-dir", type=Path, default=Path("data"))

    p_build = sub.add_parser("build")
    add_common(p_build)
    p_build.add_argument("--no-llm", action="store_true")
    p_build.add_argument("--mode", choices=("daily", "rebuild", "more"), default="daily")
    p_build.add_argument("--request-id", default=None)

    p_send = sub.add_parser("send")
    add_common(p_send)

    p_check = sub.add_parser("check")
    add_common(p_check)

    p_run = sub.add_parser("run")
    add_common(p_run)
    p_run.add_argument("--dry-run", action="store_true")
    p_run.add_argument("--no-llm", action="store_true")
    p_run.add_argument("--mode", choices=("daily", "rebuild", "more"), default="daily")
    p_run.add_argument("--request-id", default=None)

    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    transport: httpx.BaseTransport | None = None,
) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    eff_env = os.environ if env is None else env

    cfg = load_settings(args.config)
    secrets = load_secrets(eff_env)
    secret_values = [
        s
        for s in (
            secrets.discord_webhook_url,
            secrets.gemini_api_key,
            secrets.github_token,
        )
        if s
    ]
    setup_logging(secret_values)

    host_headers = (
        {"api.github.com": {"Authorization": f"Bearer {secrets.github_token}"}}
        if secrets.github_token
        else None
    )
    http = Http(
        secrets=secret_values,
        transport=transport,
        host_headers=host_headers,
    )
    now = _now()
    run_date = local_date(now, cfg.timezone)

    if args.command == "check":
        store = Store(args.data_dir, readonly=True)
        outbox = store.load_outbox()
        if outbox is not None and outbox.run_date == run_date and outbox.degraded:
            return 1
        return 0

    if args.command == "send":
        if not secrets.discord_webhook_url:
            print("DISCORD_WEBHOOK_URL is required for send.", file=sys.stderr)
            return 1
        store = Store(args.data_dir, readonly=False)
        notifier = Notifier(secrets.discord_webhook_url, http)
        send_report = send_pending(store, notifier, run_date, now)
        if send_report.failed:
            print(f"Send failed: {send_report.error}", file=sys.stderr)
            return 1
        return 0

    def _resolve_request_id() -> str | None:
        raw = getattr(args, "request_id", None)
        if raw is None:
            raw = eff_env.get("GITHUB_RUN_ID")
        if raw is None:
            return None
        cleaned = str(raw).strip()
        return cleaned or None

    if args.command == "build":
        store = Store(args.data_dir, readonly=False)
        llm, llm_fallback = _resolve_llm(
            cfg, secrets, no_llm=args.no_llm, dry_run=False
        )
        report = build(
            cfg,
            secrets,
            store,
            http,
            now,
            llm=llm,
            llm_fallback=llm_fallback,
            mode=args.mode,
            request_id=_resolve_request_id(),
        )
        _write_github_output(eff_env, did_work=not report.skipped)
        return 0

    if args.command == "run":
        if args.dry_run:
            store = Store(args.data_dir, readonly=True)
            llm, llm_fallback = _resolve_llm(
                cfg, secrets, no_llm=args.no_llm, dry_run=True
            )
            report = build(
                cfg,
                secrets,
                store,
                http,
                now,
                llm=llm,
                llm_fallback=llm_fallback,
                ignore_existing=True,
                mode=args.mode,
                request_id=_resolve_request_id(),
            )
            if report.outbox is not None:
                _print_preview(report.outbox)
            return 0

        store = Store(args.data_dir, readonly=False)
        llm, llm_fallback = _resolve_llm(
            cfg, secrets, no_llm=args.no_llm, dry_run=False
        )
        report = build(
            cfg,
            secrets,
            store,
            http,
            now,
            llm=llm,
            llm_fallback=llm_fallback,
            mode=args.mode,
            request_id=_resolve_request_id(),
        )
        _write_github_output(eff_env, did_work=not report.skipped)
        if report.skipped:
            return 0
        if not secrets.discord_webhook_url:
            print("DISCORD_WEBHOOK_URL is required for run.", file=sys.stderr)
            return 1
        notifier = Notifier(secrets.discord_webhook_url, http)
        send_report = send_pending(store, notifier, run_date, now)
        if send_report.failed:
            print(f"Send failed: {send_report.error}", file=sys.stderr)
            return 1
        outbox = store.load_outbox()
        if outbox is not None and outbox.run_date == run_date and outbox.degraded:
            return 1
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
