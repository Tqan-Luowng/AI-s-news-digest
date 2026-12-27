from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

from src.http import Http, HttpError, redact


class SendError(Exception):
    """Raised when delivering a Discord webhook message fails."""


def _webhook_secrets(webhook_url: str) -> tuple[str, ...]:
    secrets = [webhook_url]
    path_parts = [p for p in urlparse(webhook_url).path.split("/") if p]
    if len(path_parts) >= 2:
        secrets.append(path_parts[-1])
    return tuple(secrets)


class Notifier:
    def __init__(self, webhook_url: str, http: Http) -> None:
        self._webhook_url = webhook_url
        self._http = http
        self._secrets = _webhook_secrets(webhook_url)

    def _safe_error(self, message: str) -> SendError:
        return SendError(redact(message, self._secrets))

    def send(self, payload: dict[str, Any]) -> None:
        """POST payload to Discord webhook with ?wait=true; only 2xx succeeds."""
        try:
            resp = self._http.post_json(
                self._webhook_url,
                payload,
                params={"wait": "true"},
            )
        except HttpError as exc:
            raise self._safe_error(str(exc)) from None
        except Exception as exc:
            raise self._safe_error(f"Discord webhook send failed: {exc}") from None

        if not (200 <= resp.status_code < 300):
            raise self._safe_error(
                f"Discord webhook returned HTTP {resp.status_code}"
            )
