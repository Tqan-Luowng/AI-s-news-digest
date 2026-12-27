import socket

import httpx
import pytest

from src.content import MAX_BYTES, MAX_CHARS, MIN_READABLE, ContentDoc, fetch_docs, is_public_http_url
from src.http import Http
from src.models import NewsItem


def _public_resolver(host, port, type=0):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port or 80))]


def _private_resolver(host, port, type=0):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", port or 80))]


def _make_item(
    *,
    id: str = "item1",
    url: str = "https://example.com/post",
    title: str = "Example Post",
    source: str = "rss",
    description: str = "",
) -> NewsItem:
    return NewsItem(
        id=id,
        canonical_url=url,
        title=title,
        source=source,  # type: ignore[arg-type]
        category="repo" if source == "github" else "news",
        pool="new_repo" if source == "github" else "lab",
        description=description,
    )


@pytest.mark.parametrize(
    "u",
    [
        "file:///etc/passwd",
        "http://127.0.0.1/",
        "http://169.254.169.254/latest/meta-data",
        "http://[::1]/",
        "ftp://x/y",
        "http://0.0.0.0/",
        "http://10.0.0.1/",
        "http://192.168.1.1/",
        "http://100.64.0.1/",
    ],
)
def test_unsafe_urls_rejected(u):
    assert not is_public_http_url(u, resolver=_public_resolver)


def test_hostname_resolving_to_private_rejected():
    assert not is_public_http_url("https://internal.example.com/", resolver=_private_resolver)
    assert is_public_http_url("https://public.example.com/", resolver=_public_resolver)


def test_redirect_to_internal_is_refused():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "public.example.com":
            return httpx.Response(
                302,
                headers={"Location": "http://169.254.169.254/latest/meta-data"},
            )
        pytest.fail("Should never follow redirect to internal metadata IP")

    http = Http(transport=httpx.MockTransport(handler), sleep=lambda _: None)
    docs = fetch_docs(
        [_make_item(url="https://public.example.com/article")],
        http,
        resolver=_public_resolver,
    )
    doc = docs["item1"]
    assert isinstance(doc, ContentDoc)
    assert doc.readable is False
    assert doc.error


def test_too_many_redirects():
    def handler(request: httpx.Request) -> httpx.Response:
        hop = int(request.url.path.lstrip("/") or "0")
        return httpx.Response(302, headers={"Location": f"https://public.example.com/{hop + 1}"})

    http = Http(transport=httpx.MockTransport(handler), sleep=lambda _: None)
    docs = fetch_docs(
        [_make_item(url="https://public.example.com/0")],
        http,
        resolver=_public_resolver,
    )
    assert docs["item1"].readable is False
    assert docs["item1"].error and "redirect" in docs["item1"].error.lower()


def test_over_2mb_unreadable():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "text/plain"},
            content=b"a" * (MAX_BYTES + 100),
        )

    http = Http(transport=httpx.MockTransport(handler), sleep=lambda _: None)
    docs = fetch_docs(
        [_make_item(url="https://public.example.com/big.txt")],
        http,
        resolver=_public_resolver,
    )
    assert docs["item1"].readable is False
    assert docs["item1"].error


@pytest.mark.parametrize("ctype", ["application/pdf", "image/png"])
def test_pdf_and_image_unreadable(ctype):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"Content-Type": ctype}, content=b"%PDF-1.4" * 100)

    http = Http(transport=httpx.MockTransport(handler), sleep=lambda _: None)
    docs = fetch_docs(
        [_make_item(url="https://public.example.com/file")],
        http,
        resolver=_public_resolver,
    )
    assert docs["item1"].readable is False
    assert docs["item1"].error


def test_under_200_chars_not_readable():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "text/plain"},
            content=b"x" * (MIN_READABLE - 1),
        )

    http = Http(transport=httpx.MockTransport(handler), sleep=lambda _: None)
    docs = fetch_docs(
        [_make_item(url="https://public.example.com/short.txt")],
        http,
        resolver=_public_resolver,
    )
    assert docs["item1"].readable is False


def test_truncates_to_4000():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "text/plain"},
            content=b"a" * (MAX_CHARS + 1500),
        )

    http = Http(transport=httpx.MockTransport(handler), sleep=lambda _: None)
    docs = fetch_docs(
        [_make_item(url="https://public.example.com/long.txt")],
        http,
        resolver=_public_resolver,
    )
    assert docs["item1"].readable is True
    assert len(docs["item1"].text) == MAX_CHARS


def test_non_utf8_does_not_crash():
    raw = b"Valid intro text. " + b"\xff\xfe\x80\x81" + b" more words " * 30

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"Content-Type": "text/plain; charset=utf-8"}, content=raw)

    http = Http(transport=httpx.MockTransport(handler), sleep=lambda _: None)
    docs = fetch_docs(
        [_make_item(url="https://public.example.com/bin.txt")],
        http,
        resolver=_public_resolver,
    )
    assert docs["item1"].readable is True
    assert "Valid intro text." in docs["item1"].text


def test_fetch_error_is_contained_per_item():
    long_text = "This is a readable article body. " * 15

    def handler(request: httpx.Request) -> httpx.Response:
        if "bad" in request.url.path:
            return httpx.Response(500, text="boom")
        return httpx.Response(200, headers={"Content-Type": "text/plain"}, text=long_text)

    http = Http(transport=httpx.MockTransport(handler), sleep=lambda _: None, retries=0)
    docs = fetch_docs(
        [
            _make_item(id="bad", url="https://public.example.com/bad"),
            _make_item(id="good", url="https://public.example.com/good"),
        ],
        http,
        resolver=_public_resolver,
    )
    assert docs["bad"].readable is False
    assert docs["bad"].error
    assert docs["good"].readable is True
    assert "readable article body" in docs["good"].text


def test_hn_without_external_url_uses_description():
    def handler(request: httpx.Request) -> httpx.Response:
        pytest.fail("Should not make HTTP request for HN self-post")

    desc = "Discussion about building reliable compiler passes for agent workflows. " * 5
    item = _make_item(
        id="hn1",
        url="https://news.ycombinator.com/item?id=123456",
        source="hackernews",
        description=desc,
    )
    http = Http(transport=httpx.MockTransport(handler), sleep=lambda _: None)
    docs = fetch_docs([item], http, resolver=_public_resolver)
    assert docs["hn1"].readable is True
    assert "compiler passes" in docs["hn1"].text


def test_github_and_hf_routes():
    seen_urls = []
    long_md = "# Title\n\n" + ("Detailed documentation paragraph. " * 15)

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        return httpx.Response(200, headers={"Content-Type": "text/markdown"}, text=long_md)

    http = Http(transport=httpx.MockTransport(handler), sleep=lambda _: None)
    gh_item = _make_item(id="gh1", url="https://github.com/org/repo", source="github")
    hf_item = _make_item(
        id="hf1",
        url="https://huggingface.co/meta-models/Muse-1",
        title="meta-models/Muse-1",
        source="huggingface",
    )
    docs = fetch_docs([gh_item, hf_item], http, resolver=_public_resolver)
    assert docs["gh1"].readable is True
    assert docs["hf1"].readable is True
    assert "https://api.github.com/repos/org/repo/readme" in seen_urls
    assert "https://huggingface.co/meta-models/Muse-1/raw/main/README.md" in seen_urls
