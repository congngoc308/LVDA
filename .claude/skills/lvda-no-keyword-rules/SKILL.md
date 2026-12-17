---
name: lvda-no-keyword-rules
description: Rule for designing or proposing how LVDA understands a question, routes a turn, or checks an answer (backend/lvda/rag, agent, verifier). Use whenever you are about to suggest, design or write logic that decides intent, routing, time, entity, measure, follow-up or "is this answer wrong" — including when only chatting/proposing fixes. Forbids new keyword/regex matching on the user's wording as the deciding signal; use meaning-based signals (JEV, LLM) and structure-based checks (SQL AST, catalog, result, data probes) instead.
---

# Không bắt theo chữ của câu hỏi

Người dùng LVDA gõ bất định: không dấu, sai chính tả, viết tắt, tiếng Anh, nói vòng ("nam đâu?", "toàn nữ à", "số lạ thế").
Một luật bắt chữ ("tại sao", "sao không có", "bao nhiêu khách") chỉ khớp đúng cách nói mà người viết luật nghĩ ra, nên càng thêm mẫu càng overfit, và câu nói khác đi là trượt. Người dùng đã nhắc chuyện này nhiều lần.

## Không được

- Không đề xuất, thiết kế hay viết luật mới dùng regex, danh sách từ khóa hay so khớp chuỗi trên câu người dùng gõ để **quyết định** cách hiểu câu: loại lượt, nhánh xử lý, ý định, kỳ thời gian, đối tượng, số đo, câu nối tiếp, câu phản bác.
- Kể cả khi chỉ đang trò chuyện hay liệt kê hướng sửa: không đưa phương án kiểu "câu có chữ X thì đi nhánh Y". Nếu nhận ra mình vừa viết một phương án như vậy, thay bằng một phương án ở mục dưới.
- Không thêm mẫu vào các luật bắt chữ đã có để vá một câu cụ thể. Luật bắt chữ cũ trong code chỉ còn là đường dự phòng khi không có mô hình; không mở rộng chúng.

## Thay bằng

1. **Đọc theo nghĩa, bằng câu hỏi đóng.**
   - JEV: thêm một trường choice hay noul vào `rag/cues.py` (tín hiệu của câu) hoặc `rag/understand.py` (phiếu hiểu), kèm ngữ cảnh lượt trước khi có.
   - Bộ nhớ hội thoại (`rag/memory.py`) đã đọc quan hệ với lượt trước (refine, why, challenge, correct…): dùng kết quả đó, đừng đoán lại bằng chữ.
   - JEV chưa chắc thì mới nhờ LLM, trả lời theo schema đóng (Pydantic).
2. **Kiểm theo cấu trúc, không theo chữ.**
   - SQL (sqlglot): cột nào bị biến đổi, có lọc thời gian không, nhóm theo gì, có dùng cột cá nhân không.
   - Catalog: cột có tồn tại không, kiểu, PII, quan hệ khai báo.
   - Kết quả: rỗng, một nhóm duy nhất, trùng y hệt lượt trước.
   - Truy vấn kiểm trên dữ liệu thật: phân bố của biểu thức mà cách tính dựa vào.
3. **Không chắc thì hỏi lại**, kèm nút gợi ý. Không đoán bằng từ khóa.

## Dùng được chữ ở đâu

- Đọc giá trị có định dạng sau khi đã biết câu nói về nó: số, ngày, mã ("tháng 7/2025", "trên 10%" → con số 10).
- Khớp tên có trong dữ liệu hay catalog: tên bảng, tên cột, giá trị cột, tên chỉ số, tên dịp trong lịch. Đây là tra từ điển của chính dữ liệu, không phải đoán ý.
- Đường dự phòng khi không có JEV và LLM: giữ như cũ, không mở rộng.

## Ví dụ

- "tại sao ko có nam vậy" sau một bảng chia theo giới tính:
  - Sai: thêm regex `tại sao|sao không có` để đưa sang nhánh giải thích.
  - Đúng: bộ nhớ hội thoại đọc quan hệ "why" với lượt trước → nhánh giải thích. Thêm lớp chặn theo kết quả: chạy lại ra y hệt kết quả lượt trước thì giải thích chứ không đưa lại số cũ.
- "có bao nhiêu khách hàng trong tháng tết": JEV/LLM đọc mốc thời gian thành dạng có cấu trúc, code tính ngày theo lịch; câu có kỳ mà SQL không lọc thời gian thì bắt bằng AST (Q03), không bằng chữ "tháng".
