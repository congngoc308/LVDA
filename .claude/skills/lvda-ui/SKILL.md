---
name: lvda-ui
description: Rules for creating or editing LVDA frontend UI (frontend/src: pages, components, index.css). Use whenever changing or adding a screen, panel, table, banner, button, toast or label in LVDA, including when porting a claude.ai/design bundle. Keeps the UI plain and in the house style, not generic AI-looking.
---

# LVDA UI

LVDA là công cụ làm việc cho người dữ liệu. Giao diện phải trung tính, gọn, đọc nhanh. Mỗi phần tử thêm vào phải có lý do người dùng cần, không để trang trí.

## Trước khi thêm bất kỳ phần tử nào

Tự hỏi: người dùng có cần thứ này để làm việc không? Nếu bỏ đi có mất thông tin nào không? Nếu không cần, đừng thêm.

## Không làm

Các điều này người dùng đã góp ý trực tiếp, nên tuyệt đối không lặp lại:

- **Không đặt con số ngay sau một nhãn chữ**: tiêu đề, tab, bộ lọc, tiêu đề nhóm, nút, link ("xem tất cả"), nút mở rộng ("Giả định"). Ví dụ đã bị bỏ: "Nguồn dữ liệu 6", "Tất cả 5", "PROD 2", "xem tất cả 14", "Lịch sử 5", "Link chia sẻ 0", "Thành viên 1", "Nhật ký 8", "Giả định 2", "Liên kết 3", số kết quả trên tab lớp ở trang Dữ liệu. Chỉ hiện số khi người dùng yêu cầu, hoặc khi chính con số là nội dung (giá trị câu trả lời, số dòng đã chép, phần trăm tiến độ). Trước khi xong việc, tìm `{...length}` hoặc `text-dim">{n}` đặt sau nhãn và xóa.
- **Ghi chú giải thích không nằm thành đoạn văn trên trang.** Đặt vào dấu `?` cạnh tiêu đề (mẫu `Help` trong `frontend/src/pages/Settings.tsx`). Không thêm dòng kiểu "Áp cho riêng database X".
- **Không thêm tùy chọn "nâng cao", công tắc hay cài đặt** chưa được yêu cầu. Ví dụ đã bỏ: nút "Tùy chọn nâng cao" và ô "Lùi mốc" ở bước chọn bảng.
- **Không viết ghi chú dài** trong banner hay cảnh báo. Một câu nêu sự việc, nếu cần thì thêm một hành động. Ví dụ đã bỏ: "chỉ làm mới toàn bộ, và chỉ chép được khi dưới 200.000 dòng".
- **Không lặp một thông tin** ở nhiều chỗ (banner + toast + pill cùng nói một chuyện). Một sự kiện, một thông báo.
- **Không dùng từ tối nghĩa hoặc dịch sát tiếng Anh.** "Sao chép lần đầu" bị đọc thành copy-paste, đã đổi thành "Đồng bộ lần đầu". Giữ thống nhất các từ: nguồn, bảng, đồng bộ, lần chạy, mốc.
- **Không dùng dấu "·" để ngăn các mục** (kiểu "Lần 0 · LLM viết · Vàng", "gemini-2.5-flash · 7.100 ms"). Viết thành câu bằng dấu phẩy, dấu hai chấm hoặc ngoặc đơn ("Lần 0: LLM viết, Vàng"), hoặc tách thành hai span có khoảng cách. Tên database cũng vậy: "Olist (Thương mại điện tử)". Trước khi xong việc, tìm `·` trong `frontend/src` và `backend/lvda`.
- **Không thêm hoạt ảnh, hiệu ứng hay icon trang trí** ngoài những gì đã có trong thiết kế người dùng đưa.
- **Không dùng emoji, gradient, hay văn quảng cáo** ("Tuyệt vời", "nhanh chóng", "chỉ với một bước").
- **Không hard-code màu hex.** Dùng token của theme.
- **Không tự thêm tính năng.** Thiếu yêu cầu thì làm phương án đơn giản nhất và nói rõ phần đã bỏ qua.

## Cách làm

**Dùng lại thứ đã có.** Đọc component gần nhất trước khi viết mới. `frontend/src/components/ui.tsx` có sẵn:
- `Button`: `variant` là `primary | secondary | ghost | danger`, `size` là `sm | md`.
- `Pill` (tone: neutral, accent, good, warn, bad, held), `ErrorNote`, `Modal`, `cx`, `timeAgo`, `fmtDate`.

**Token màu** (định nghĩa trong `frontend/src/index.css`):
- Nền: `bg-paper` (trang), `bg-surface` (thẻ), `bg-sunk`, `bg-raised`, `bg-hover`, `bg-hover-soft`.
- Viền: `border-line`, `border-line-soft`, `border-line-strong`, `border-edge`.
- Chữ: `text-ink`, `text-ink-2`, `text-muted`, `text-faint`, `text-dim`.
- Trạng thái: `accent` (xanh dương), `good`, `warn`, `bad`, `teal`, và các biến `*-soft` tương ứng.
- Font: sans cho chữ, mono cho tên bảng, cột, số. Dùng class `num` cho mọi số liệu (tabular).

**Cỡ chữ đang dùng:** thân 13px, thông tin phụ 12 đến 12.5px, tiêu đề trang 20px, tiêu đề mục 17px. Thông tin phụ dùng `text-muted`.

**Bảng và danh sách:** hàng gọn, ngăn cách bằng `border-line-soft`. Tên dài thì truncate và có `title` để xem đầy đủ. Kiểm tra ở chiều rộng 900px và 1280px.

**Khi người dùng đưa design từ claude.ai/design:** port bố cục và hành vi, đổi màu sang token, bỏ phần runtime của bundle. Sau khi xong, liệt kê những chỗ khác với bản thiết kế.

**Vietnamese copy:** câu ngắn, có chủ ngữ rõ, không viết hoa thừa. Nút là động từ: "Kiểm tra lại", "Hủy đồng bộ", "Xóa khỏi LVDA".

## Kiểm tra trước khi báo xong

1. `cd frontend && npx tsc --noEmit -p . && npx vite build`
2. Chụp màn hình thật bằng headless Chrome (port 9333) hoặc skill `webapp-testing`, rồi xem ảnh. Kiểm tra: chữ không tràn hay bị cắt, các trạng thái trống, đang tải và lỗi đều hiển thị đúng.
3. Báo rõ đã kiểm tra gì và chưa kiểm tra gì. Ví dụ: "chưa xem trên trình duyệt của bạn".
