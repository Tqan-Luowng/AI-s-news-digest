# ai-news-digest

Daily Vietnamese AI & Software Engineering news digest delivered to Discord via GitHub Actions.

## Architecture

Two decoupled phases:
- `build`: collect (GitHub, Hacker News, Hugging Face trending, Lab RSS) -> normalize/dedup -> rank -> LLM select -> fetch content -> LLM summarize & verify -> write `data/outbox.json`.
- `send`: read `data/outbox.json` and send each `pending` message to Discord webhook, updating state and `data/history.json` after each successful send.

## Setup (Python 3.12)

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt -r requirements-dev.txt
```

Copy `.env.example` to `.env` for local runs (never commit `.env`).

## Testing

```powershell
.\.venv\Scripts\python.exe -m pytest -v
```

## Docs

- [docs/spec-v3.md](docs/spec-v3.md) — Design spec v3
- [docs/plan.md](docs/plan.md) — Implementation plan
- [docs/spikes.md](docs/spikes.md) — Endpoint probes, dependency pins, and spike notes
