# ai-news-digest

Bản tin AI & Software Engineering hằng ngày bằng tiếng Việt, tự động tổng hợp từ các nguồn kỹ thuật công khai và gửi về **Discord** trước 07:00 sáng (giờ Việt Nam) bằng **Python 3.12 + GitHub Actions + Gemini API (gói miễn phí)**.

## Tính năng chính

- **4 nguồn tin kỹ thuật miễn phí, ổn định:**
  - **GitHub:** repo mới nổi (tạo ≤ 30 ngày, ≥ 100 sao) và repo đang tăng sao nhanh dựa trên **snapshot sao hằng ngày** (lấy hiệu trong cửa sổ 12–72h, không giả mạo tốc độ tăng).
  - **Hugging Face:** các model đang trending (`/api/models?sort=trendingScore`).
  - **Hacker News:** bài thảo luận trong 48h, ≥ 80 điểm, lọc theo ranh giới từ khóa AI/SE.
  - **RSS các lab & blog kỹ thuật:** OpenAI, DeepMind, Hugging Face Blog, Mistral *(tạm dùng mirror cộng đồng)* và Simon Willison.
- **Tách 2 pha (`build` → `send`):** `build` thu thập, lọc trùng, chọn mục, tải nội dung thật, tóm tắt và lưu vào `data/outbox.json`; `send` chỉ đọc `outbox.json` và gửi từng message `pending`, cập nhật lịch sử ngay sau mỗi message thành công để chạy lại không gửi trùng.
- **Chống bịa thông tin (grounding & verification):**
  - LLM chỉ nhận và trả về `item_id` (URL luôn ánh xạ ngược từ dữ liệu gốc).
  - Chọn trước ~8–10 mục, tải README / model card / bài viết gốc (chặn SSRF qua từng bước redirect, giới hạn 2 MB / 4.000 ký tự), rồi mới tóm tắt bằng `gemini-3.5-flash-lite` (dự phòng `gemini-3.1-flash-lite`).
  - Kiểm tra bằng code: `evidence_quote` ≥ 20 ký tự phải là chuỗi con nguyên văn của nội dung gốc, đối chiếu số liệu (kể cả số thập phân kiểu Việt Nam), loại URL/link markdown/mention chèn vào tóm tắt.
- **Giám sát chủ động, không lỗi im lặng:**
  - Footer trạng thái từng nguồn (`GitHub ✓ · HN ✓ · HF ✓ · RSS ✓`), đếm số ngày lỡ.
  - Gửi cảnh báo riêng và workflow báo đỏ khi GitHub lỗi, mọi feed lab lỗi, ≥ 2 nguồn lỗi hoặc phải dùng fallback LLM.
  - Ngày không có tin mới vẫn gửi 1 dòng thông báo kèm trạng thái nguồn.
- **Chi phí 0 đồng:** dùng GitHub Actions (2 mốc cron `05:17` và `06:17` giờ VN để dự phòng trễ lịch; lần sau tự thoát nếu bản tin đã gửi), Gemini API free tier và Discord Webhook.

## Kiến trúc & luồng chạy

```text
GitHub Actions (05:17 / 06:17 giờ VN)
  └─ build: Thu thập (GitHub, HN, HF, RSS)
         → Chuẩn hóa URL & lọc trùng (30 ngày)
         → Xếp hạng trong từng pool & lưu candidates/
         → Gemini lượt 1: chọn ≤ 10 mục & gom trùng theo sự kiện
         → Tải nội dung gốc (SSRF-safe)
         → Gemini lượt 2: tóm tắt tiếng Việt & kiểm tra trích dẫn/số liệu
         → Dựng payload Discord an toàn & ghi data/outbox.json
  └─ commit data/
  └─ send:  Gửi từng message pending (?wait=true), lưu outbox & history sau mỗi message
  └─ commit data/ (if: always())
  └─ check: Thoát mã lỗi nếu degraded
```

## Cấu trúc thư mục

```text
ai-news-digest/
├── .github/workflows/daily.yml   # Lịch cron 05:17 & 06:17 giờ VN + workflow_dispatch
├── config/sources.yaml           # Nguồn tin, từ khóa, ngưỡng lọc, model Gemini
├── data/                         # Trạng thái JSON (outbox, history, health, star_snapshots, candidates)
├── src/
│   ├── main.py                   # CLI: build, send, check, run
│   ├── build.py / send.py        # Hai pha tách rời
│   ├── collectors/               # github.py, hackernews.py, huggingface.py, rss.py
│   ├── dedup.py / rank.py        # Chuẩn hóa URL, gom trùng, xếp hạng & hạn mức
│   ├── content.py                # Tải README/model card/bài viết (chặn SSRF)
│   ├── llm.py / prompts.py       # Gemini 2 lượt (structured output) + fallback
│   ├── checks.py                 # Kiểm tra trích dẫn, số liệu, độ dài, link/mention
│   ├── render.py / notifier.py   # Dựng Embed Discord, chia gói & gửi webhook
│   ├── health.py / state.py      # Đánh giá sức khỏe nguồn & lưu JSON nguyên tử
│   └── http.py / config.py / models.py
├── scripts/
│   ├── llm_smoke.py              # Kiểm thử nhanh 2 lượt Gemini thật
│   └── record_fixtures.py        # Ghi mẫu phản hồi công khai cho test offline
├── tests/                        # Unit test offline (200 tests) + fixtures
└── docs/                         # spec-v3.md, plan.md, spikes.md, soak-log.md
```

## Cài đặt & chạy local (Python 3.12)

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt -r requirements-dev.txt
```

Sao chép `.env.example` thành `.env` (file `.env` đã nằm trong `.gitignore`, **không bao giờ commit**):

```env
DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/...
GEMINI_API_KEY=...
# Tùy chọn: tăng giới hạn GitHub Search API khi chạy local
GITHUB_TOKEN=...
```

### Các lệnh CLI chính

```powershell
# Xem trước bản tin không cần Gemini key (không gửi Discord, không ghi data/)
.\.venv\Scripts\python.exe -m src.main run --dry-run --no-llm

# Xem trước bản tin đầy đủ với Gemini thật (không gửi Discord, không ghi data/)
.\.venv\Scripts\python.exe -m src.main run --dry-run

# Chạy thật từng pha (hoặc gộp bằng `run`)
.\.venv\Scripts\python.exe -m src.main build
.\.venv\Scripts\python.exe -m src.main send
.\.venv\Scripts\python.exe -m src.main check

# Smoke test Gemini 2 lượt trên dữ liệu mẫu
$env:PYTHONPATH="."; .\.venv\Scripts\python.exe scripts/llm_smoke.py
```

## Triển khai tự động trên GitHub Actions

1. Tạo repo GitHub (**khuyến nghị để Private** nếu không muốn công khai lịch sử gửi trong `data/`).
2. Thêm 2 **Repository Secrets**:
   - `DISCORD_WEBHOOK_URL` — Webhook URL của kênh Discord nhận bản tin.
   - `GEMINI_API_KEY` — API key miễn phí từ Google AI Studio.
   *(Biến `GITHUB_TOKEN` do GitHub Actions tự cấp.)*
3. Đẩy code lên nhánh mặc định.
4. Vào tab **Actions → Daily AI News Digest → Run workflow**:
   - Chạy thử với `dry_run = true` trước để kiểm tra log.
   - Sau đó để hai mốc cron `17 22 * * *` và `17 23 * * *` UTC (`05:17` và `06:17` giờ VN) tự chạy mỗi sáng.

## Cấu hình (`config/sources.yaml`)

Mọi thông số lọc đều chỉnh trực tiếp trong [config/sources.yaml](config/sources.yaml):
- `llm.model` / `llm.fallback_model`: `gemini-3.5-flash-lite` / `gemini-3.1-flash-lite`
- `github`: `new_repo_days: 30`, `new_repo_min_stars: 100`, `rising_min_delta: 30`, `watchlist_max: 300`, `topics`, `watch`
- `hackernews`: `min_points: 80`, `hours: 48`, `keywords`
- `digest`: `max_items: 10`, `dedup_days: 30`
- `rss.feeds`: danh sách feed RSS/Atom và cờ `official`

## Kiểm thử

```powershell
.\.venv\Scripts\python.exe -m pytest -v
```

Toàn bộ test chạy 100% offline bằng fixture và `httpx.MockTransport`.

## Tài liệu liên quan

- [docs/spec-v3.md](docs/spec-v3.md) — Đặc tả thiết kế v3
- [docs/plan.md](docs/plan.md) — Kế hoạch triển khai chi tiết
- [docs/spikes.md](docs/spikes.md) — Ghi chép thử endpoint, feed RSS và dry-run Mốc 1
- [docs/soak-log.md](docs/soak-log.md) — Biểu mẫu theo dõi chạy thật 7 ngày
