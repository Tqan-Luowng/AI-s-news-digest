# Spike Notes & Endpoint Verification

Date: 2026-12-27  
Environment: Python 3.12.10 (`.venv`), Windows. `zoneinfo.ZoneInfo("Asia/Ho_Chi_Minh")` works (`tzdata` is installed transitively via `python-dateutil` -> `htmldate` -> `trafilatura`).

## 1. Pinned Dependencies

All exact versions specified in `docs/plan.md` exist on PyPI and installed cleanly on Python 3.12 without substitutions:

| File | Package | Version |
| --- | --- | --- |
| `requirements.txt` | `google-genai` | `3.12.0` |
| `requirements.txt` | `httpx` | `0.29.0` |
| `requirements.txt` | `pydantic` | `2.14.4` |
| `requirements.txt` | `feedparser` | `6.0.14` |
| `requirements.txt` | `pyyaml` | `6.0.5` |
| `requirements.txt` | `trafilatura` | `2.4.0` |
| `requirements-dev.txt` | `pytest` | `9.2.0` |

`respx` is not needed (tests use `httpx.MockTransport`).

## 2. RSS / Atom Feed URL Verification

| Feed | URL | Official? | HTTP Status | Content-Type | Format / Parse | Notes |
| --- | --- | --- | --- | --- | --- | --- |
| OpenAI | `https://openai.com/news/rss.xml` | Yes | 200 | `text/xml; charset=utf-8` | RSS 2.0, `bozo=False` | Also works: `https://openai.com/blog/rss.xml` (200) |
| DeepMind | `https://deepmind.google/blog/rss.xml` | Yes | 200 | `application/xml` | RSS 2.0, `bozo=False` | Also works: `https://deepmind.google/blog/feed/basic/` (200) and `https://blog.google/innovation-and-ai/models-and-research/google-deepmind/rss/` (200). `https://blog.google/technology/google-deepmind/rss/` timed out. Some items have empty `<description/>`. |
| Hugging Face Blog | `https://huggingface.co/blog/feed.xml` | Yes | 200 | `application/rss+xml; charset=utf-8` | RSS 2.0, `bozo=False` | Items have `<title>`, `<pubDate>`, `<link>`, `<guid>`; no `<description>`. |
| Mistral | `https://raw.githubusercontent.com/alan-turing-institute/ai-rss-feeds/refs/heads/main/feeds/mistral-news.xml` | No (community mirror) | 200 | `text/plain; charset=utf-8` | RSS 2.0, `bozo=False` | Mistral has no native RSS feed. Probed `https://mistral.ai/news/rss.xml` (timeout) and `https://mistral.ai/feed.xml` (connection closed unexpectedly). **Important:** community feed has 101 items and is **not sorted newest-first** (oldest entries first, recent entries out of order at the tail — collector must filter by date across all entries, not stop early). Marked `official: true` in `config/sources.yaml` per spec section 8.4 (4 lab feeds). |
| Simon Willison | `https://simonwillison.net/atom/everything/` | Yes (personal blog) | 200 | `application/xml; charset=utf-8` | Atom 1.0, `bozo=False` | `official: false` per spec section 8.4. |

## 3. API Endpoint Field Findings

### Hugging Face Trending Models
- Endpoint: `GET https://huggingface.co/api/models?sort=trendingScore&limit=5`
- Returned keys: `_id`, `createdAt`, `downloads`, `id`, `library_name`, `likes`, `modelId`, `pipeline_tag`, `private`, `tags`, `trendingScore`.
- **No description field** is returned; model description must be fetched from the model card (`README.md`) in the content-fetching step.
- Fixture: `tests/fixtures/hf_trending.json` (real, 5 items).

### Hacker News Algolia Search
- Endpoint: `GET https://hn.algolia.com/api/v1/search_by_date?tags=story&numericFilters=points>=80&hitsPerPage=10`
- Returned keys: `_highlightResult`, `_tags`, `author`, `children`, `created_at`, `created_at_i`, `num_comments`, `objectID`, `points`, `story_id`, `title`, `updated_at`, `url`.
- `url` may be missing on Ask HN / Show HN text posts (in this specific 10-hit sample, 0/10 were missing `url`, and `story_text` was absent for link posts). Collector must fall back to `https://news.ycombinator.com/item?id=<objectID>` when `url` is missing or empty.
- Fixture: `tests/fixtures/hn_search.json` (real, trimmed to 5 hits).

### GitHub REST API
- Search endpoint: `GET https://api.github.com/search/repositories?q=topic:llm+stars:>=100&sort=stars&order=desc&per_page=5`
- Repo endpoint: `GET https://api.github.com/repos/affaan-m/ECC` (`stargazers_count`: 330123 at recording time)
- README endpoint: `GET https://api.github.com/repos/affaan-m/ECC/readme` with `Accept: application/vnd.github.raw+json`
- Fixtures: `tests/fixtures/github_search.json` (real, 5 items), `tests/fixtures/github_repo.json` (real), `tests/fixtures/github_readme.md` (real, truncated to 4,000 chars).

### Discord 429 Rate Limit
- Fixture: `tests/fixtures/discord_429.json` — **SYNTHESIZED** based on Discord's documented 429 JSON response schema (`{"message": "You are being rate limited.", "retry_after": 1.5, "global": false}`). Not a live capture.

### Gemini API (`google-genai==3.12.0`)
- Live structured-output test with `gemini-3.5-flash-lite` and API choice (`generate_content` vs `interactions`): **unverified — waiting for GEMINI_API_KEY**.
