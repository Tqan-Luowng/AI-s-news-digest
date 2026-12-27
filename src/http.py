from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

MAX_RETRY_AFTER = 60.0
MAX_REDIRECTS = 10
REDIRECT_STATUSES = {301, 302, 303, 307, 308}


class HttpError(Exception):
    """Raised when an HTTP request fails after applying retry and size policies."""


def _normalize_secrets(secrets: Iterable[str]) -> tuple[str, ...]:
    cleaned = {s for s in secrets if s and s.strip()}
    return tuple(sorted(cleaned, key=len, reverse=True))


def redact(text: str, secrets: Iterable[str]) -> str:
    result = text
    for secret in _normalize_secrets(secrets):
        result = result.replace(secret, "***")
    return result


class _RedactingFilter(logging.Filter):
    def __init__(self, secrets: tuple[str, ...]) -> None:
        super().__init__()
        self._secrets = secrets

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            message = str(record.msg)
        redacted = redact(message, self._secrets)
        if redacted != message:
            record.msg = redacted
            record.args = ()
        return True


def setup_logging(secrets: Iterable[str]) -> None:
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    normalized = _normalize_secrets(secrets)
    filt = _RedactingFilter(normalized)

    root = logging.getLogger()
    root.filters = [f for f in root.filters if not isinstance(f, _RedactingFilter)]
    root.addFilter(filt)
    for handler in root.handlers:
        handler.filters = [f for f in handler.filters if not isinstance(f, _RedactingFilter)]
        handler.addFilter(filt)


def _parse_retry_after(raw: str | None) -> float | None:
    if not raw:
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return max(0.0, (dt - datetime.now(UTC)).total_seconds())


def _parse_json_retry_after(resp: httpx.Response) -> float | None:
    try:
        body = resp.json()
    except ValueError:
        return None
    if isinstance(body, dict) and "retry_after" in body:
        try:
            return float(body["retry_after"])
        except (TypeError, ValueError):
            return None
    return None


class Http:
    def __init__(
        self,
        *,
        secrets: Iterable[str] = (),
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        timeout: float = 15.0,
        retries: int = 3,
        host_headers: Mapping[str, Mapping[str, str]] | None = None,
    ) -> None:
        self._secrets = _normalize_secrets(secrets)
        self._sleep = sleep
        self._timeout = timeout
        self._retries = retries
        self._host_headers: dict[str, dict[str, str]] = {
            host.lower(): dict(hdrs) for host, hdrs in (host_headers or {}).items()
        }
        self._client = httpx.Client(
            transport=transport,
            timeout=timeout,
            follow_redirects=False,
        )

    def _error(self, message: str) -> HttpError:
        return HttpError(redact(message, self._secrets))

    def _headers_for(
        self, url: str, extra: Mapping[str, str] | None = None
    ) -> dict[str, str]:
        host = (httpx.URL(url).host or "").lower()
        merged: dict[str, str] = {}
        if host in self._host_headers:
            merged.update(self._host_headers[host])
        if extra:
            merged.update(extra)
        return merged

    def _check_delay(self, delay: float, url: str) -> float:
        if delay > MAX_RETRY_AFTER:
            raise self._error(
                f"Retry-After {delay}s exceeds max {MAX_RETRY_AFTER}s for {url}"
            )
        return max(0.0, delay)

    def _get_once(
        self,
        url: str,
        *,
        params: Mapping[str, Any] | None,
        headers: dict[str, str],
        max_bytes: int | None,
    ) -> httpx.Response:
        if max_bytes is None:
            return self._client.get(url, params=params, headers=headers)

        with self._client.stream("GET", url, params=params, headers=headers) as resp:
            content_length = resp.headers.get("content-length")
            if content_length is not None:
                try:
                    if int(content_length) > max_bytes:
                        raise self._error(f"Response too large for {url}")
                except ValueError:
                    pass
            chunks: list[bytes] = []
            total = 0
            for chunk in resp.iter_bytes():
                total += len(chunk)
                if total > max_bytes:
                    raise self._error(f"Response too large for {url}")
                chunks.append(chunk)
            clean_headers = httpx.Headers(
                [
                    (k, v)
                    for k, v in resp.headers.multi_items()
                    if k.lower() not in {"content-encoding", "content-length"}
                ]
            )
            return httpx.Response(
                status_code=resp.status_code,
                headers=clean_headers,
                content=b"".join(chunks),
                request=resp.request,
            )

    def get(
        self,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        max_bytes: int | None = None,
        follow_redirects: bool = True,
    ) -> httpx.Response:
        current_url = url
        current_params = params
        redirects = 0

        while True:
            req_headers = self._headers_for(current_url, headers)
            resp = self._get_with_retry(
                current_url,
                params=current_params,
                headers=req_headers,
                max_bytes=max_bytes,
            )
            if (
                follow_redirects
                and resp.status_code in REDIRECT_STATUSES
                and "location" in resp.headers
            ):
                redirects += 1
                if redirects > MAX_REDIRECTS:
                    raise self._error(f"Too many redirects for {url}")
                current_url = str(httpx.URL(current_url).join(resp.headers["location"]))
                current_params = None
                continue
            return resp

    def _get_with_retry(
        self,
        url: str,
        *,
        params: Mapping[str, Any] | None,
        headers: dict[str, str],
        max_bytes: int | None,
    ) -> httpx.Response:
        last_error: str = ""
        for attempt in range(self._retries + 1):
            try:
                resp = self._get_once(
                    url, params=params, headers=headers, max_bytes=max_bytes
                )
            except HttpError:
                raise
            except httpx.RequestError as exc:
                last_error = f"Request error for {url}: {exc}"
                if attempt < self._retries:
                    self._sleep(min(2.0**attempt, MAX_RETRY_AFTER))
                    continue
                raise self._error(last_error) from None

            if resp.status_code == 429 or 500 <= resp.status_code < 600:
                last_error = f"HTTP {resp.status_code} for {url}"
                if attempt < self._retries:
                    retry_after = _parse_retry_after(resp.headers.get("retry-after"))
                    delay = (
                        self._check_delay(retry_after, url)
                        if retry_after is not None
                        else min(2.0**attempt, MAX_RETRY_AFTER)
                    )
                    self._sleep(delay)
                    continue
                raise self._error(last_error)

            if resp.status_code >= 400:
                raise self._error(f"HTTP {resp.status_code} for {url}")

            return resp

        raise self._error(last_error or f"Request failed for {url}")

    def get_json(self, url: str, **kw: Any) -> Any:
        resp = self.get(url, **kw)
        try:
            return resp.json()
        except ValueError as exc:
            raise self._error(f"Invalid JSON from {url}: {exc}") from None

    def get_text(self, url: str, **kw: Any) -> str:
        return self.get(url, **kw).text

    def post_json(
        self,
        url: str,
        payload: dict[str, Any],
        *,
        params: Mapping[str, Any] | None = None,
    ) -> httpx.Response:
        req_headers = self._headers_for(url)
        last_error = ""
        for attempt in range(self._retries + 1):
            try:
                resp = self._client.post(
                    url, params=params, json=payload, headers=req_headers
                )
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                last_error = f"Connection error posting to {url}: {exc}"
                if attempt < self._retries:
                    self._sleep(min(2.0**attempt, MAX_RETRY_AFTER))
                    continue
                raise self._error(last_error) from None
            except httpx.RequestError as exc:
                raise self._error(f"Request error posting to {url}: {exc}") from None

            if resp.status_code == 429:
                last_error = f"HTTP 429 posting to {url}"
                if attempt < self._retries:
                    retry_after = _parse_retry_after(resp.headers.get("retry-after"))
                    if retry_after is None:
                        retry_after = _parse_json_retry_after(resp)
                    delay = (
                        self._check_delay(retry_after, url)
                        if retry_after is not None
                        else min(2.0**attempt, MAX_RETRY_AFTER)
                    )
                    self._sleep(delay)
                    continue
                raise self._error(last_error)

            if resp.status_code >= 400:
                raise self._error(f"HTTP {resp.status_code} posting to {url}")

            return resp

        raise self._error(last_error or f"POST failed for {url}")
