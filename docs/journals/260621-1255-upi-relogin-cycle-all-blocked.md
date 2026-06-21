# UPI QR auto re-login cycle khi approve loop all-blocked

**Date:** 2026-06-21 · **Branch:** dev/plmmedia79 · **Plan:** `plans/260621-1218-upi-relogin-cycle-all-blocked/`

## Mục tiêu

Khi `run_upi_qr_probe()` chạy xong approve loop mà **tất cả attempts `result=="blocked"`** (Stripe reject vì proxy-IP/billing/risk), trước đây job kết thúc `error` ngay. Thêm **outer cycle loop**: re-login + checkout/billing/token mới + approve lại, tối đa `max_outer_cycles` (setting UI, default 2, range [1,5]). `=1` = behavior cũ 100%.

## Cách làm (Approach B — extract coroutine)

- Tách thân Step 1–6 + QR render của `run_upi_qr_probe` thành **module-level `_run_one_cycle(...) -> _CycleResult`**; `run_upi_qr_probe` thành outer loop mỏng. Boundary hoist-vs-reset tường minh: accumulate (3 list attempts + `backend_exception_count` + sticky `fatal_approve_error`) ở outer; reset-mỗi-cycle (token/checkout/qr/amount/`consecutive_backend_exception`) là local của `_run_one_cycle`.
- Trigger STRICT qua pure helper `_all_blocked_in_cycle(attempts, cycle)` — chỉ retry khi cycle có ≥1 approve VÀ tất cả `"blocked"`. Mọi attempt tag `["cycle"]`.
- Safety: clamp `[1,5]` runtime, `INTER_CYCLE_COOLDOWN=10s`, budget-guard per-cycle (manager scale `job_timeout = base × max_cycles`), proxy rotation **best-effort** (vẫn retry kể cả không xoay được IP — billing+token+cs_live vẫn mới).
- Mask proxy mutable (`_register_proxy_mask`) để creds proxy cycle 2+ không leak log. `proxy_used` + token export = cycle login-OK gần nhất.
- 4-lớp validate `upi.max_outer_cycles`: Pydantic + manager setter + DB type-validator (`db/repositories.py` allowlist + branch) + runtime clamp. UI: input settings + badge `↻ N/M` (chỉ hiện khi `cycle_count>1`).

## Test (TDD, repo dùng `test/check_*.py`)

6 check script mới + 2 cập nhật. Toàn bộ UPI suite PASS (12 file). E2E harness (`check_upi_relogin_cycle_e2e.py`) patch tại SOURCE module (lazy-import) + module-level, call-counter assert chống pass-giả; cover 10 scenario: regression(=1), retry(=2), happy, mixed-no-retry, retry-same-proxy, mask, proxy_used, budget-guard.

## Code review — 2 bug nhánh cycle>1 (đã fix + cover)

- **H1 stale QR:** matches aggregation đọc 3 list dùng chung → cycle 2 bắt nhầm QR/cs_live cycle-1 (chết) trong khi checkout_session/token là cycle 2. Fix: filter `attempt["cycle"] == cycle`. (e2e t09 — reviewer lưu ý ban đầu chưa test cover.)
- **H2 cycle>1 login fail:** báo nhầm "confirm thất bại" + mất token cycle-1. Fix: nhánh `not last.login_ok` trong error-determination + track `last_good_token/session/proxy`. RT C9 ghi "token cycle trước đã chết" thực ra nhầm `cs_live` (chết) với `access_token` (độc lập, vẫn export được entitlement) → refine không đảo intent. (e2e t10.)

## Known follow-up (chưa fix)

- **M1:** `job._active_proxy_line` không sync khi proxy xoay cycle 2+ → `mark_dead` có thể mark nhầm line cycle-1. Cần runner trả raw line qua `_CycleResult`/`UpiQrResult`. Low blast-radius, chỉ multi-cycle rotation.
- **L1:** proxy xoay cycle 2+ không health-re-probe (accepted, best-effort Q3).

## Lesson

Extract coroutine làm boundary hoist/reset rõ, nhưng nguồn dữ liệu **dùng chung cross-cycle** (3 list attempts) vẫn rò: QR aggregation đọc cả cycle trước. Bài học — khi share list để accumulate, mọi điểm *đọc* phải scope theo cycle, không chỉ điểm *ghi*.
