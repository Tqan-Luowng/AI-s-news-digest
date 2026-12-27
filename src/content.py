from __future__ import annotations

import base64
import ipaddress
import re
import socket
from collections.abc import Callable
from typing import Any
from urllib.parse import urljoin, urlsplit

import trafilatura
from pydantic import BaseModel

from src.http import Http
from src.models import NewsItem

MAX_BYTES = 2_000_000
MAX_CHARS = 4000
MIN_READABLE = 200
MAX_REDIRECTS = 5
REDIRECT_STATUSES = {301, 302, 303, 307, 308}
ALLOWED_CONTENT_TYPES = {
    "text/html",
    "text/plain",
    "text/markdown",
    "application/xhtml+xml",
}
_GITHUB_ROOT_RE = re.compile(r"^/([^/]+)/([^/]+?)(?:\.git)?/?$")
_CHARSET_RE = re.compile(r"charset=([^\s;]+)", re.IGNORECASE)


class ContentDoc(BaseModel):
    item_id: str
    title: str
    text: str
    readable: bool
    error: str | None = None


class _FetchError(Exception):
    pass


def _is_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return _is_public_ip(ip.ipv4_mapped)
    return (
        ip.is_global
        and not ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_multicast
        and not ip.is_reserved
        and not ip.is_unspecified
    )


def is_public_http_url(
    url: str,
    resolver: Callable[..., Any] = socket.getaddrinfo,
) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False

    if parts.scheme.lower() not in {"http", "https"}:
        return False

    host = parts.hostname
    if not host or any(ch.isspace() for ch in host):
        return False

    bare_host = host.strip("[]")
    try:
        ip = ipaddress.ip_address(bare_host)
    except ValueError:
        pass
    else:
        return _is_public_ip(ip)

    port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
    try:
        infos = resolver(bare_host, port, type=socket.SOCK_STREAM)
    except OSError:
        return False

    if not infos:
        return False

    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            return False
        raw_ip = str(sockaddr[0]).split("%", 1)[0]
        try:
            ip = ipaddress.ip_address(raw_ip)
        except ValueError:
            return False
        if not _is_public_ip(ip):
            return False

    return True


def _parse_content_type(header: str) -> tuple[str, str]:
    media_type = header.split(";", 1)[0].strip().lower()
    match = _CHARSET_RE.search(header)
    charset = match.group(1).strip("\"'") if match else "utf-8"
    return media_type, charset


def _decode_bytes(data: bytes, charset: str) -> str:
    try:
        return data.decode(charset, errors="replace")
    except LookupError:
        return data.decode("utf-8", errors="replace")


def _safe_fetch_text(
    url: str,
    http: Http,
    resolver: Callable[..., Any],
    *,
    headers: dict[str, str] | None = None,
    allow_github_json: bool = False,
) -> str:
    current_url = url
    redirects = 0

    while True:
        if not is_public_http_url(current_url, resolver=resolver):
            raise _FetchError("unsafe or non-public URL rejected")

        resp = http.get(
            current_url,
            headers=headers,
            max_bytes=MAX_BYTES,
            follow_redirects=False,
        )

        if resp.status_code in REDIRECT_STATUSES and "location" in resp.headers:
            redirects += 1
            if redirects > MAX_REDIRECTS:
                raise _FetchError(f"too many redirects (>{MAX_REDIRECTS})")
            current_url = urljoin(current_url, resp.headers["location"])
            continue

        raw_ct = resp.headers.get("content-type", "")
        media_type, charset = _parse_content_type(raw_ct)

        if allow_github_json and media_type in {
            "application/json",
            "application/vnd.github+json",
            "application/vnd.github.raw+json",
        }:
            if media_type == "application/vnd.github.raw+json":
                return _decode_bytes(resp.content, charset)
            data = resp.json()
            if isinstance(data, dict) and isinstance(data.get("content"), str):
                decoded = base64.b64decode(data["content"], validate=False)
                return _decode_bytes(decoded, "utf-8")
            raise _FetchError("unexpected GitHub README JSON payload")

        if media_type not in ALLOWED_CONTENT_TYPES:
            raise _FetchError(f"unsupported content-type: {media_type or 'missing'}")

        text = _decode_bytes(resp.content, charset)
        if media_type in {"text/html", "application/xhtml+xml"}:
            extracted = trafilatura.extract(text)
            return extracted or ""
        return text


def _build_doc(item: NewsItem, raw_text: str) -> ContentDoc:
    text = raw_text.strip()[:MAX_CHARS]
    if len(text) < MIN_READABLE:
        return ContentDoc(
            item_id=item.id,
            title=item.title,
            text=text,
            readable=False,
            error=f"content too short ({len(text)} < {MIN_READABLE})",
        )
    return ContentDoc(item_id=item.id, title=item.title, text=text, readable=True)


def _fetch_one(
    item: NewsItem,
    http: Http,
    resolver: Callable[..., Any],
) -> ContentDoc:
    # HN self-post without external URL uses description directly
    if item.source == "hackernews" and item.canonical_url.startswith(
        "https://news.ycombinator.com/item?id="
    ):
        return _build_doc(item, item.description)

    if item.source == "github":
        parts = urlsplit(item.canonical_url)
        match = _GITHUB_ROOT_RE.match(parts.path)
        if (parts.hostname or "").lower() == "github.com" and match:
            owner, repo = match.group(1), match.group(2)
            readme_url = f"https://api.github.com/repos/{owner}/{repo}/readme"
            text = _safe_fetch_text(
                readme_url,
                http,
                resolver,
                headers={"Accept": "application/vnd.github.raw+json"},
                allow_github_json=True,
            )
            return _build_doc(item, text)

    if item.source == "huggingface":
        parts = urlsplit(item.canonical_url)
        model_id = parts.path.strip("/") or item.title.strip("/")
        if model_id:
            card_url = f"https://huggingface.co/{model_id}/raw/main/README.md"
            text = _safe_fetch_text(card_url, http, resolver)
            return _build_doc(item, text)

    text = _safe_fetch_text(item.canonical_url, http, resolver)
    return _build_doc(item, text)


def fetch_docs(
    items: list[NewsItem],
    http: Http,
    *,
    resolver: Callable[..., Any] = socket.getaddrinfo,
) -> dict[str, ContentDoc]:
    docs: dict[str, ContentDoc] = {}
    for item in items:
        try:
            docs[item.id] = _fetch_one(item, http, resolver)
        except Exception as exc:
            docs[item.id] = ContentDoc(
                item_id=item.id,
                title=item.title,
                text="",
                readable=False,
                error=str(exc) or exc.__class__.__name__,
            )
    return docs
