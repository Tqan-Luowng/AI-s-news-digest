# Nhật ký chạy thật 7 ngày (Soak Test — A11)

Mục tiêu nghiệm thu **A11**: chạy pipeline thật trong **7 ngày liên tiếp** trên GitHub Actions mà **không có lỗi im lặng** — mọi sự cố đều phải nhìn thấy được qua cảnh báo/footer ở Discord, workflow đỏ trên tab Actions, hoặc email thông báo lỗi từ GitHub.

> **Lưu ý đo G1:** giờ message đầu tới được lấy trực tiếp từ trường `sent_at` trong `data/outbox.json` (quy đổi sang giờ Việt Nam `Asia/Ho_Chi_Minh`, UTC+7).

## Điều kiện tiên quyết trước Ngày 1

- [ ] Đã tạo repo GitHub và đẩy mã nguồn lên nhánh mặc định.
- [ ] Đã cấu hình secret `DISCORD_WEBHOOK_URL` (kênh thử nghiệm trước, sau đó chuyển sang kênh thật).
- [ ] Đã cấu hình secret `GEMINI_API_KEY`.
- [ ] Đã chạy kiểm chứng `python scripts/llm_smoke.py` (cả hai lượt chọn & tóm tắt trả JSON hợp lệ).
- [ ] Đã hoàn tất Task 17: bật chế độ LLM trong `.github/workflows/daily.yml` (bỏ cờ `--no-llm`, truyền `GEMINI_API_KEY`).
- [ ] Đã chạy thử `workflow_dispatch` với `dry_run=true` và đọc duyệt bản xem trước.

## Bảng theo dõi 7 ngày

| Ngày (VN) | Cron thực chạy (05:17 / 06:17) | Giờ msg đầu (`sent_at`, đo G1 < 07:00) | Số mục | Trùng (G4) | Footer / Cảnh báo | Workflow (Xanh/Đỏ) | Ghi chú |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Ngày 1 — YYYY-MM-DD |  |  |  |  |  |  |  |
| Ngày 2 — YYYY-MM-DD |  |  |  |  |  |  |  |
| Ngày 3 — YYYY-MM-DD |  |  |  |  |  |  |  |
| Ngày 4 — YYYY-MM-DD |  |  |  |  |  |  |  |
| Ngày 5 — YYYY-MM-DD |  |  |  |  |  |  |  |
| Ngày 6 — YYYY-MM-DD |  |  |  |  |  |  |  |
| Ngày 7 — YYYY-MM-DD |  |  |  |  |  |  |  |

*Quy ước vận hành:* nếu tới 07:30 giờ VN chưa thấy bản tin, mở tab Actions để kiểm tra và chạy tay `workflow_dispatch` (`dry_run=false`).

## Tổng kết sau 7 ngày

- **Trạng thái A11:** `[ ] Đạt` / `[ ] Chưa đạt` (có lỗi im lặng? mô tả nếu có)
- **Tỷ lệ bản tin tới trước 07:00 (G1):** `_/7` ngày (`_%`)
- **Số ngày bị lỡ lịch (GitHub Actions không kích hoạt cron):** `_` ngày
- **Số mục trung bình mỗi bản tin (G2):** `_` mục (trùng phát hiện thủ công G4: `_` mục)
- **Ngưỡng GitHub cần rà soát và điều chỉnh (giả định ban đầu):**
  - `rising_min_delta` (hiện tại `30` sao/24h): _nhận xét từ dữ liệu thực tế_
  - `new_repo_min_stars` (hiện tại `100` sao cho repo tạo trong 30 ngày): _nhận xét từ dữ liệu thực tế_
  - `watchlist_max` (hiện tại `300` repo): _nhận xét từ dữ liệu thực tế_
- **Sự cố đáng chú ý (LLM fallback, RSS lỗi liên tiếp, rate limit GitHub, chia message Discord):**
  - _Ghi ngắn gọn nếu có_
- **Điều kiện chuyển sang v1.1 (bộ đánh giá chất lượng):** chỉ bắt đầu v1.1 khi đã hoàn tất đủ 7 ngày và có số đo nền ở trên (xem mục 16 của `docs/spec-v3.md`).
