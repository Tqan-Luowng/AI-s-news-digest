r"""Record shortened real API and RSS/Atom responses into tests/fixtures/.

Usage:
    .\.venv\Scripts\python.exe scripts/record_fixtures.py
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import feedparser
import httpx

FIXTURES_DIR = Path(__file__).resolve().parent.parent / "tests" / "fixtures"
TIMEOUT = 15.0
HEADERS = {"User-Agent": "ai-news-digest-fixture-recorder/1.0"}

RSS_FEEDS = {
    "rss_simon.atom": ("https://simonwillison.net/atom/everything/", "entry", 5, False),
    "rss_openai.xml": ("https://openai.com/news/rss.xml", "item", 5, False),
    "rss_deepmind.xml": ("https://deepmind.google/blog/rss.xml", "item", 5, False),
    "rss_hf_blog.xml": ("https://huggingface.co/blog/feed.xml", "item", 5, False),
    "rss_mistral.xml": (
        "https://raw.githubusercontent.com/alan-turing-institute/ai-rss-feeds/refs/heads/main/feeds/mistral-news.xml",
        "item",
        5,
        True,
    ),
}


def shorten_xml_feed(text: str, tag: str, keep: int, from_end: bool = False) -> str:
    """Keep only `keep` <tag>...</tag> elements while preserving XML declarations/namespaces."""
    pattern = re.compile(rf"<{tag}\b[^>]*>.*?</{tag}>", re.DOTALL)
    matches = list(pattern.finditer(text))
    if len(matches) <= keep:
        return text
    if from_end:
        first_drop = matches[0]
        last_drop = matches[-keep - 1]
    else:
        first_drop = matches[keep]
        last_drop = matches[-1]
    return text[: first_drop.start()] + text[last_drop.end() :]


def save_text(name: str, content: str) -> None:
    FIXTURES_DIR.mkdir(parents=True, exist_ok=True)
    path = FIXTURES_DIR / name
    path.write_text(content, encoding="utf-8")
    print(f"saved {name} ({len(content)} chars)")


def save_json(name: str, data: object) -> None:
    save_text(name, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def main() -> None:
    gh_headers = dict(HEADERS)
    gh_token = os.environ.get("GITHUB_TOKEN")
    if gh_token:
        gh_headers["Authorization"] = f"Bearer {gh_token}"

    with httpx.Client(timeout=TIMEOUT, follow_redirects=True, headers=HEADERS) as client:
        # 1. Hugging Face trending models
        r = client.get("https://huggingface.co/api/models", params={"sort": "trendingScore", "limit": 5})
        r.raise_for_status()
        hf_data = r.json()[:5]
        save_json("hf_trending.json", hf_data)
        if hf_data:
            print("  HF keys:", sorted(hf_data[0].keys()))

        # 2. Hacker News Algolia search (include a story with url and check for missing url)
        r = client.get(
            "https://hn.algolia.com/api/v1/search_by_date",
            params={"tags": "story", "numericFilters": "points>=80", "hitsPerPage": 10},
        )
        r.raise_for_status()
        hn_data = r.json()
        hits = hn_data.get("hits", [])
        hn_trimmed = {
            "hits": hits[:5],
            "nbHits": hn_data.get("nbHits"),
            "page": hn_data.get("page"),
            "hitsPerPage": 5,
            "query": hn_data.get("query", ""),
        }
        save_json("hn_search.json", hn_trimmed)
        if hits:
            print("  HN keys:", sorted(hits[0].keys()))
            missing_url = sum(1 for h in hits if not h.get("url"))
            print(f"  HN hits without url: {missing_url}/{len(hits)}")

        # 3. GitHub search, repo detail, and README
        r = client.get(
            "https://api.github.com/search/repositories",
            params={"q": "topic:llm stars:>=100", "sort": "stars", "order": "desc", "per_page": 5},
            headers=gh_headers,
        )
        r.raise_for_status()
        gh_search = r.json()
        items = gh_search.get("items", [])[:5]
        gh_search_trimmed = {
            "total_count": gh_search.get("total_count"),
            "incomplete_results": gh_search.get("incomplete_results"),
            "items": items,
        }
        save_json("github_search.json", gh_search_trimmed)

        repo_full = items[0]["full_name"] if items else "huggingface/transformers"
        r = client.get(f"https://api.github.com/repos/{repo_full}", headers=gh_headers)
        r.raise_for_status()
        save_json("github_repo.json", r.json())

        readme_headers = dict(gh_headers)
        readme_headers["Accept"] = "application/vnd.github.raw+json"
        r = client.get(f"https://api.github.com/repos/{repo_full}/readme", headers=readme_headers)
        r.raise_for_status()
        save_text("github_readme.md", r.text[:4000])

        # 4. RSS / Atom feeds
        for filename, (url, tag, keep, from_end) in RSS_FEEDS.items():
            r = client.get(url)
            r.raise_for_status()
            trimmed = shorten_xml_feed(r.text, tag, keep, from_end=from_end)
            parsed = feedparser.parse(trimmed)
            print(f"  {filename}: status={r.status_code} entries={len(parsed.entries)} bozo={parsed.bozo}")
            save_text(filename, trimmed)

    # 5. Synthesized Discord 429 body (documented schema)
    discord_429 = {
        "message": "You are being rate limited.",
        "retry_after": 1.5,
        "global": False,
    }
    save_json("discord_429.json", discord_429)


if __name__ == "__main__":
    main()
