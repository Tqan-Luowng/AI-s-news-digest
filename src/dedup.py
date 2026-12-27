from __future__ import annotations

from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from src.models import HistoryEntry, NewsItem, Pool

POOL_PRIORITY: dict[Pool, int] = {
    "rising_repo": 0,
    "new_repo": 1,
    "lab": 2,
    "hf": 3,
    "hn": 4,
}

_TRACKING_PARAMS = frozenset(
    {
        "ref",
        "ref_src",
        "ref_url",
        "source",
        "fbclid",
        "gclid",
        "mc_cid",
        "mc_eid",
        "igshid",
        "spm",
    }
)

_GITHUB_RESERVED = frozenset(
    {
        "about",
        "account",
        "apps",
        "blog",
        "collections",
        "contact",
        "customer-stories",
        "enterprise",
        "events",
        "explore",
        "features",
        "gist",
        "issues",
        "join",
        "login",
        "logout",
        "marketplace",
        "new",
        "notifications",
        "orgs",
        "organizations",
        "pricing",
        "pulls",
        "readme",
        "search",
        "security",
        "settings",
        "site",
        "sponsors",
        "stars",
        "team",
        "topics",
        "trending",
        "users",
    }
)

_HF_RESERVED = frozenset(
    {
        "api",
        "blog",
        "chat",
        "collections",
        "datasets",
        "docs",
        "enterprise",
        "inference",
        "join",
        "learn",
        "login",
        "logout",
        "models",
        "organizations",
        "papers",
        "posts",
        "pricing",
        "settings",
        "spaces",
        "support",
        "tasks",
    }
)


def normalize_url(url: str) -> str:
    raw = url.strip()
    if not raw:
        return ""
    parts = urlsplit(raw)
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    port = parts.port
    if port is not None and not (
        (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    ):
        netloc = f"{host}:{port}"
    else:
        netloc = host

    # Preserve userinfo if present
    if parts.username is not None:
        auth = parts.username
        if parts.password is not None:
            auth = f"{auth}:{parts.password}"
        netloc = f"{auth}@{netloc}"

    path = parts.path.rstrip("/")
    query_pairs = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not k.lower().startswith("utm_") and k.lower() not in _TRACKING_PARAMS
    ]
    query_pairs.sort()
    query = urlencode(query_pairs)

    bare_host = host[4:] if host.startswith("www.") else host
    segments = [seg for seg in path.split("/") if seg]
    if (
        scheme in ("http", "https")
        and bare_host == "github.com"
        and len(segments) == 2
        and segments[0].lower() not in _GITHUB_RESERVED
    ):
        owner, repo = segments
        if repo.lower().endswith(".git") and len(repo) > 4:
            repo = repo[:-4]
        scheme = "https"
        netloc = "github.com"
        path = f"/{owner}/{repo}"

    return urlunsplit((scheme, netloc, path, query, ""))


def _entity_key(norm_url: str, *, is_hf_source: bool = False) -> tuple[str, str] | None:
    if not norm_url:
        return None
    parts = urlsplit(norm_url)
    host = (parts.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    segments = [seg for seg in parts.path.split("/") if seg]

    if host == "github.com" and len(segments) == 2:
        owner, repo = segments
        if owner.lower() in _GITHUB_RESERVED:
            return None
        if repo.lower().endswith(".git") and len(repo) > 4:
            repo = repo[:-4]
        return ("gh", f"{owner.lower()}/{repo.lower()}")

    if host == "huggingface.co":
        if len(segments) == 2 and segments[0].lower() not in _HF_RESERVED:
            return ("hf", f"{segments[0].lower()}/{segments[1].lower()}")
        if (
            is_hf_source
            and len(segments) == 1
            and segments[0].lower() not in _HF_RESERVED
        ):
            return ("hf", segments[0].lower())

    return None


def _dedup_keys_for_url(url: str, *, is_hf_source: bool = False) -> set[tuple[str, str]]:
    norm = normalize_url(url)
    if not norm:
        return set()
    keys: set[tuple[str, str]] = {("url", norm)}
    entity = _entity_key(norm, is_hf_source=is_hf_source)
    if entity is not None:
        keys.add(entity)
    return keys


class _UnionFind:
    def __init__(self, n: int) -> None:
        self.parent = list(range(n))

    def find(self, x: int) -> int:
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            if ra < rb:
                self.parent[rb] = ra
            else:
                self.parent[ra] = rb


def merge_duplicates(items: list[NewsItem]) -> list[NewsItem]:
    if not items:
        return []

    uf = _UnionFind(len(items))
    key_owner: dict[tuple[str, str], int] = {}

    for idx, item in enumerate(items):
        keys = _dedup_keys_for_url(
            item.canonical_url, is_hf_source=(item.source == "huggingface")
        )
        for key in keys:
            prev = key_owner.get(key)
            if prev is None:
                key_owner[key] = idx
            else:
                uf.union(prev, idx)

    groups: dict[int, list[int]] = {}
    for idx in range(len(items)):
        root = uf.find(idx)
        groups.setdefault(root, []).append(idx)

    merged: list[NewsItem] = []
    for root in sorted(groups):
        member_indices = groups[root]
        winner_idx = min(
            member_indices,
            key=lambda i: (POOL_PRIORITY[items[i].pool], -items[i].rank_score, i),
        )
        winner = items[winner_idx]
        winner_norm = normalize_url(winner.canonical_url)
        winner_entity = _entity_key(
            winner_norm, is_hf_source=(winner.source == "huggingface")
        )

        related: list[str] = []
        seen_related: set[str] = {winner_norm}

        def _add_related(raw_url: str, *, is_hf_source: bool = False) -> None:
            norm = normalize_url(raw_url)
            if not norm or norm in seen_related:
                return
            if norm.lower() == winner_norm.lower():
                return
            if (
                winner_entity is not None
                and _entity_key(norm, is_hf_source=is_hf_source) == winner_entity
            ):
                return
            seen_related.add(norm)
            related.append(norm)

        for url in winner.related_urls:
            _add_related(url)

        for i in member_indices:
            if i == winner_idx:
                continue
            loser = items[i]
            _add_related(
                loser.canonical_url, is_hf_source=(loser.source == "huggingface")
            )
            for url in loser.related_urls:
                _add_related(url)

        merged.append(
            winner.model_copy(
                update={
                    "canonical_url": winner_norm,
                    "related_urls": related,
                }
            )
        )

    return merged


def drop_sent(
    items: list[NewsItem],
    history: list[HistoryEntry],
    now: datetime,
    days: int = 30,
) -> list[NewsItem]:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")

    cutoff = now.astimezone(UTC).date() - timedelta(days=days)
    sent_keys: set[tuple[str, str]] = set()
    for entry in history:
        if entry.sent_date >= cutoff:
            is_hf = entry.source == "huggingface"
            sent_keys.update(_dedup_keys_for_url(entry.url, is_hf_source=is_hf))
            for rel in entry.related_urls:
                sent_keys.update(_dedup_keys_for_url(rel))

    if not sent_keys:
        return list(items)

    kept: list[NewsItem] = []
    for item in items:
        is_hf = item.source == "huggingface"
        item_keys = _dedup_keys_for_url(item.canonical_url, is_hf_source=is_hf)
        for rel in item.related_urls:
            item_keys.update(_dedup_keys_for_url(rel))
        if item_keys.isdisjoint(sent_keys):
            kept.append(item)
    return kept
