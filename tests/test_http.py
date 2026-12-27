import gzip
import logging

import httpx
import pytest

from src.http import Http, HttpError, redact, setup_logging


def test_retries_5xx_then_ok():
    calls = []
    sleeps = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url)
        if len(calls) < 3:
            return httpx.Response(500, text="err")
        return httpx.Response(200, text="ok")

    http = Http(transport=httpx.MockTransport(handler), sleep=sleeps.append)
    resp = http.get("https://example.com/data")
    assert resp.status_code == 200
    assert resp.text == "ok"
    assert len(calls) == 3
    assert len(sleeps) == 2


def test_404_not_retried():
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(404, text="not found")

    http = Http(transport=httpx.MockTransport(handler), sleep=lambda _: None)
    with pytest.raises(HttpError):
        http.get("https://example.com/missing")
    assert calls == 1


def test_token_only_sent_to_github_api():
    seen_auth: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append((request.url.host, request.headers.get("authorization")))
        if request.url.host == "api.github.com" and request.url.path == "/redir":
            return httpx.Response(
                302, headers={"Location": "https://objects.githubusercontent.com/file"}
            )
        return httpx.Response(200, text="ok")

    http = Http(
        secrets=["ghp_secret"],
        host_headers={"api.github.com": {"Authorization": "Bearer ghp_secret"}},
        transport=httpx.MockTransport(handler),
        sleep=lambda _: None,
    )
    http.get("https://api.github.com/repos/a/b")
    http.get("https://example.com/other")
    http.get("https://evil-api.github.com/spoof")
    http.get("https://api.github.com/redir", follow_redirects=True)

    assert seen_auth == [
        ("api.github.com", "Bearer ghp_secret"),
        ("example.com", None),
        ("evil-api.github.com", None),
        ("api.github.com", "Bearer ghp_secret"),
        ("objects.githubusercontent.com", None),
    ]


def test_follow_redirects_false_returns_302():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "http://169.254.169.254/"})

    http = Http(transport=httpx.MockTransport(handler), sleep=lambda _: None)
    resp = http.get("https://public.example.com/", follow_redirects=False)
    assert resp.status_code == 302
    assert resp.headers["location"] == "http://169.254.169.254/"


def test_retry_after_too_long_raises():
    sleeps = []

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "3600"})

    http = Http(transport=httpx.MockTransport(handler), sleep=sleeps.append)
    with pytest.raises(HttpError):
        http.get("https://example.com/limited")
    assert sleeps == []


def test_retry_after_header():
    calls = 0
    sleeps = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(429, headers={"Retry-After": "2"})
        return httpx.Response(200, json={"ok": True})

    http = Http(transport=httpx.MockTransport(handler), sleep=sleeps.append)
    assert http.get_json("https://example.com/api") == {"ok": True}
    assert sleeps == [2.0]


def test_exhausted_raises():
    calls = 0
    sleeps = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(500, text="down")

    http = Http(transport=httpx.MockTransport(handler), sleep=sleeps.append)
    with pytest.raises(HttpError):
        http.get("https://example.com/down")
    assert calls == 4
    assert len(sleeps) == 3


def test_max_bytes():
    big_body = b"x" * 3_000_000

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=big_body)

    http = Http(transport=httpx.MockTransport(handler), sleep=lambda _: None)
    with pytest.raises(HttpError, match="too large"):
        http.get("https://example.com/huge", max_bytes=2_000_000)


def test_max_bytes_gzip_not_double_decompressed():
    plain = "Hello real compressed web content! " * 20
    compressed = gzip.compress(plain.encode("utf-8"))

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={
                "Content-Type": "text/plain; charset=utf-8",
                "Content-Encoding": "gzip",
                "Content-Length": str(len(compressed)),
            },
            content=compressed,
        )

    http = Http(transport=httpx.MockTransport(handler), sleep=lambda _: None)
    resp = http.get("https://example.com/gz", max_bytes=2_000_000)
    assert resp.text == plain
    assert "content-encoding" not in {k.lower() for k in resp.headers.keys()}
    assert int(resp.headers["content-length"]) == len(plain.encode("utf-8"))


def test_post_429_retry_after_body():
    calls = 0
    sleeps = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(
                429,
                json={"message": "You are being rate limited.", "retry_after": 1.5, "global": False},
            )
        return httpx.Response(200, json={"id": "123"})

    http = Http(transport=httpx.MockTransport(handler), sleep=sleeps.append)
    resp = http.post_json("https://discord.com/api/webhooks/1/tok", {"content": "hi"}, params={"wait": "true"})
    assert resp.status_code == 200
    assert sleeps == [1.5]


def test_post_429_retry_after_too_long_raises():
    sleeps = []

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"retry_after": 120.0})

    http = Http(transport=httpx.MockTransport(handler), sleep=sleeps.append)
    with pytest.raises(HttpError):
        http.post_json("https://discord.com/api/webhooks/1/tok", {"content": "hi"})
    assert sleeps == []


def test_post_500_not_retried():
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(500, text="server error")

    http = Http(transport=httpx.MockTransport(handler), sleep=lambda _: None)
    with pytest.raises(HttpError):
        http.post_json("https://discord.com/api/webhooks/1/tok", {"content": "hi"})
    assert calls == 1


def test_post_read_timeout_not_retried():
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ReadTimeout("timed out", request=request)

    http = Http(transport=httpx.MockTransport(handler), sleep=lambda _: None)
    with pytest.raises(HttpError):
        http.post_json("https://discord.com/api/webhooks/1/tok", {"content": "hi"})
    assert calls == 1


def test_post_connect_error_retried():
    calls = 0
    sleeps = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ConnectError("conn reset", request=request)
        return httpx.Response(204)

    http = Http(transport=httpx.MockTransport(handler), sleep=sleeps.append)
    resp = http.post_json("https://discord.com/api/webhooks/1/tok", {"content": "hi"})
    assert resp.status_code == 204
    assert calls == 2
    assert len(sleeps) == 1


def test_redact():
    assert (
        redact(
            "x https://discord.com/api/webhooks/1/abc y",
            ["https://discord.com/api/webhooks/1/abc"],
        )
        == "x *** y"
    )
    assert redact("abc def", ["", "   "]) == "abc def"


def test_error_message_has_no_secret():
    secret = "https://discord.com/api/webhooks/1/supersecret"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text=f"failed at {secret}")

    http = Http(
        secrets=[secret],
        transport=httpx.MockTransport(handler),
        sleep=lambda _: None,
    )
    with pytest.raises(HttpError) as exc_info:
        http.get(secret)
    assert secret not in exc_info.value.args[0]
    assert "***" in exc_info.value.args[0]


def test_log_filter(caplog):
    secret = "super-secret-webhook-token-xyz"
    setup_logging([secret])
    assert logging.getLogger("httpx").level == logging.WARNING
    with caplog.at_level(logging.WARNING):
        logging.getLogger("test.redaction").warning("leaked %s here", secret)
    assert secret not in caplog.text
    assert "***" in caplog.text
