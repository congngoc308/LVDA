# Verifier evaluation — run #9 (2026-12-08 15:23:42.610741+00:00)

- Caught: **60/60** broken SQL (recall 100.0%)
- False alarms: **0/60** correct SQL (0.0%)
- Check latency: p50 11.9 ms, p95 22.7 ms

| Source | Caught |
|---|---|
| mutation | 60/60 |

| Rule | Title | Caught |
|---|---|---|
| V01 | Định danh không tồn tại | 2/2 |
| V02 | Sai cột đo | 3/3 |
| V03 | Thiếu bộ lọc bắt buộc | 11/11 |
| V04 | Bộ lọc khác định nghĩa | 11/11 |
| V05 | Nhân dòng do join | 8/8 |
| V06 | Sai hàm tổng hợp | 7/7 |
| V07 | Sai khóa thực thể | 2/2 |
| V08 | Sai cột thời gian | 11/11 |
| V09 | Đường join chưa khai báo | 2/2 |
| V10 | Lộ cột nhạy cảm | 2/2 |
| V11 | Dùng đối tượng ngừng dùng | 1/1 |

## Misclassified cases (0)

