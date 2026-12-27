r"""Manual smoke test for Gemini two-pass structured output.

Requires GEMINI_API_KEY in environment:
    .\.venv\Scripts\python.exe scripts/llm_smoke.py
"""

from __future__ import annotations

import json
import os
import sys

from src.content import ContentDoc
from src.llm import GeminiLlm
from src.models import NewsItem


def main() -> int:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        print("GEMINI_API_KEY is not set; skipping live Gemini smoke test.", file=sys.stderr)
        return 1

    candidates = [
        NewsItem(
            id="smoke-repo-1",
            canonical_url="https://github.com/example/fast-infer",
            title="example/fast-infer",
            source="github",
            category="repo",
            pool="new_repo",
            description="Lightweight inference runtime for quantized local LLMs on consumer GPUs.",
            metrics_label="⭐ 1,240",
        ),
        NewsItem(
            id="smoke-lab-1",
            canonical_url="https://openai.com/index/example-post",
            title="Safety evaluation update for autonomous agents",
            source="rss",
            category="news",
            pool="lab",
            description="New benchmark suite examining monitoring and containment for agent teams.",
            is_official=True,
        ),
        NewsItem(
            id="smoke-hn-1",
            canonical_url="https://example.org/compiler-blog",
            title="A practical guide to incremental compiler passes",
            source="hackernews",
            category="news",
            pool="hn",
            description="Notes on caching intermediate representations in modern compilers.",
            metrics_label="210 pts",
        ),
    ]
    docs = [
        ContentDoc(
            item_id="smoke-repo-1",
            title="example/fast-infer",
            text=(
                "fast-infer is a lightweight inference runtime designed for running quantized "
                "large language models on consumer GPUs. In our benchmarks it improves token "
                "throughput by 2.5x while keeping memory footprint below 8 GB on common laptops."
            ),
            readable=True,
        ),
        ContentDoc(
            item_id="smoke-lab-1",
            title="Safety evaluation update for autonomous agents",
            text=(
                "This report introduces a benchmark suite for evaluating monitoring, alignment, "
                "and containment behaviors in multi-agent workflows before deploying them in "
                "production environments."
            ),
            readable=True,
        ),
        ContentDoc(
            item_id="smoke-hn-1",
            title="A practical guide to incremental compiler passes",
            text=(
                "Incremental compilation reduces rebuild latency by caching intermediate "
                "representation artifacts and tracking fine-grained dependency edges across "
                "source modules during local development."
            ),
            readable=True,
        ),
    ]

    llm = GeminiLlm(
        api_key=api_key,
        model="gemini-3.5-flash-lite",
        fallback_model="gemini-3.1-flash-lite",
    )
    selection = llm.select(candidates, recent_titles=[])
    summaries = llm.summarize(docs)

    print("=== SELECT ===")
    print(json.dumps(selection.model_dump(), ensure_ascii=False, indent=2))
    print("=== SUMMARIZE ===")
    print(json.dumps([s.model_dump() for s in summaries], ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
