# LVDA: Lineage-Verified Data Agent

Agent hỏi đáp trên data warehouse bằng tiếng Việt. Agent viết SQL, rồi **một bộ kiểm tất định đối chiếu câu SQL đó với lineage cột,
định nghĩa chỉ số đã chứng nhận và chính câu hỏi** trước khi con số được hiện ra.

![Demo LVDA](docs/media/demo.gif)

Video đầy đủ 56 giây: [docs/media/demo.mp4](docs/media/demo.mp4). Quay bằng Playwright trên database Olist: hỏi doanh thu Tết, xem lineage, phát hiện và SQL trong phiếu kiểm, rồi hỏi tiếp theo tỉnh.

**Mục lục**
1. [Bài toán](#1-bài-toán)
2. [Dữ liệu](#2-dữ-liệu)
3. [Phương pháp](#3-phương-pháp)
4. [Thực nghiệm](#4-thực-nghiệm)
5. [Kết quả](#5-kết-quả)
6. [Hạn chế và hướng cải thiện](#6-hạn-chế-và-hướng-cải-thiện)
7. [Cài đặt và chạy](#7-cài-đặt-và-chạy)
8. [Tái tạo kết quả](#8-tái-tạo-kết-quả)
9. [Cấu trúc repository](#9-cấu-trúc-repository)
10. [Phần việc của tác giả](#10-phần-việc-của-tác-giả)

---

## 1. Bài toán

**Vấn đề.** Text-to-SQL thường sai theo kiểu *vẫn chạy được*. Model lấy nhầm cột đo, quên lọc đơn đã giao, join làm nhân dòng,
hay cộng số tồn kho qua mọi lần chụp. Câu SQL vẫn chạy và vẫn ra một con số trông hợp lý, nên người hỏi không biết nó sai.

Ví dụ thật trong log ngày 17/12/2026: hỏi tồn kho theo miền, model nối bảng tồn kho qua bảng niêm yết sản phẩm (mỗi sản phẩm
bày ở 4–5 cửa hàng). Tổng ba miền tháng 1/2024 ra **7,04 triệu**, trong khi tổng thật là **1,57 triệu**, gấp 4,47 lần. Bộ kiểm
bắt được lỗi này bằng luật V05 (nhân dòng do join).

**Mục tiêu.** Trả lời câu hỏi số liệu bằng tiếng Việt (có dấu, không dấu, viết tắt, hỏi tiếp) với ba yêu cầu:
1. **Đúng:** mọi con số phải đi qua bộ kiểm; câu có lỗi bị ẩn số hoặc không chạy.
2. **Giải thích được:** mỗi câu trả lời kèm phiếu kiểm (lineage, các lần thử, phát hiện, SQL, trace).
3. **Nhanh và rẻ:** câu khớp chỉ số chuẩn không gọi LLM viết SQL; LLM dùng model nhỏ trước.

**Phạm vi.**

| Trong phạm vi | Ngoài phạm vi |
|---|---|
| Câu hỏi số liệu, xu hướng, xếp hạng, so sánh kỳ trên Postgres | Dự báo, mô hình hóa thống kê |
| Câu hỏi tiếp trong một cuộc hội thoại, hỏi “vì sao”, hỏi định nghĩa, schema, lineage | Ghi dữ liệu vào nguồn (chỉ nhận role chỉ đọc) |
| Kiểm SQL người dùng dán vào, qua app, MCP hoặc CLI | Dialect khác Postgres (sqlglot hỗ trợ, catalog chưa có bộ đọc) |
| Nguồn ngoài Postgres, MySQL qua đồng bộ tăng dần | CDC đọc WAL/binlog |

## 2. Dữ liệu

| Bộ dữ liệu | Nguồn | Quy mô | Dùng để |
|---|---|---|---|
| **Olist (mặc định)** | Sinh tổng hợp theo lược đồ của [Brazilian E-Commerce Public Dataset by Olist](https://www.kaggle.com/datasets/olistbr/brazilian-ecommerce). Có bộ nạp CSV thật: `--olist-dir <thư mục>` | 9 bảng `raw` → view `stg_*` → 26 bảng/view ở `mart`; 12 chỉ số chuẩn | Hỏi đáp, bộ kiểm, đánh giá |
| **Bán lẻ đa kênh** | Sinh tổng hợp (`backend/lvda/seed/enterprise.py`) | 500 bảng, 4.081 cột, 10 miền, 237 join khai báo, 225 cột dữ liệu cá nhân, 20 bảng ngừng dùng | Thử catalog và lineage ở quy mô doanh nghiệp |
| **Database ngoài** | Postgres/MySQL người dùng kết nối, chép vào schema `src_<id>` | Tùy nguồn | Hỏi đáp trên dữ liệu không phải Olist, chưa có chỉ số chuẩn |

**Xử lý.** Lớp `mart` là các view SQL trong `backend/warehouse/mart/`. Catalog đọc định nghĩa view từ `pg_views`, phân tích
bằng sqlglot thành lineage cột rồi lưu snapshot. Cột dữ liệu cá nhân được đánh dấu trong catalog: không vào chỉ mục giá trị,
bị thay bằng bí danh khi viewer xem, và chỉ đi tới LLM dưới dạng tham số `:pN`.

**Quyền sử dụng.** Dữ liệu trong repo là dữ liệu tổng hợp, không có thông tin người thật. Bộ Olist gốc trên Kaggle dùng giấy phép
CC BY-NC-SA 4.0; repo không kèm bộ này, chỉ kèm bộ nạp.

**Tập đánh giá.** Mô tả ở [mục 4](#4-thực-nghiệm).

## 3. Phương pháp

### Ý tưởng chính

1. **Metric-first.** Câu khớp chỉ số đã chứng nhận (YAML có phiên bản, người ký) thì dựng SQL thẳng từ định nghĩa, không cần LLM
   viết SQL. Chỉ câu ad-hoc mới đi qua truy xuất và LLM.
2. **Kiểm tất định thay cho LLM-as-judge.** Bộ kiểm dùng sqlglot rút *dấu vân tay lineage* của câu SQL (cột đo, bộ lọc, join, cột
   thời gian, độ chi tiết), rồi áp 19 luật. Mỗi lần kiểm khoảng 12 ms, không tốn token, cùng câu SQL luôn ra cùng kết luận, và mỗi
   phát hiện nói rõ sai ở đâu, đủ để model sửa.
3. **Hiểu câu bằng câu hỏi đóng, không bằng luật bắt chữ.** Loại lượt, câu nối với lượt nào, dạng kết quả, kỳ có tương đối không:
   các quyết định này do JEV (TypeSafe) trả lời trong **một** lần gọi mỗi lượt, kèm xác suất đã hiệu chỉnh. Không có JEV thì dùng
   luật dự phòng. Code chỉ kiểm những gì kiểm được bằng cấu trúc (tên bảng, cột, khóa, kỳ trong SQL).
4. **Số liệu luôn từ SQL.** LLM không tự viết con số. Câu trả lời dựng từ bảng kết quả; Numeric Guard loại câu chữ có số không có
   trong kết quả.

### Pipeline của một câu hỏi

```
câu hỏi ──▶ Guards ──▶ Bộ nhớ hội thoại ∥ Phiếu hiểu JEV   (chạy song song)
                              │
                              ▼
            T1 loại lượt ──▶ trả lời bằng chữ (vì sao, giải thích, định nghĩa, schema, lineage)
                │ câu số liệu
                ▼
            M0 chuẩn hóa, tính kỳ ──▶ M1 cache ──▶ M2 định tuyến ──▶ M3 khớp chỉ số ──(khớp)──▶ SQL từ định nghĩa ─┐
                                                                         │ ad-hoc                               │
                                       M5 truy xuất 5 chỉ mục × (từ khóa, vector) ∥ M9a ví dụ                   │
                                       M6 chọn bảng ──▶ M7 đường join ∥ M8 giá trị, PII ∥ M9b xếp ví dụ          │
                                       M10 LLM viết SQL (JSON có kiểm) ──────────────────────────────────────────┤
                                                                                                                 ▼
                                       M11 kiểm 19 luật ──(Đỏ)──▶ sửa theo nguyên nhân ──▶ M11
                                            │ Xanh/Vàng, hoặc hết vòng sửa
                                            ▼
                                       M12 EXPLAIN + chạy chỉ đọc + đối chiếu ──▶ M13 đáp án, Numeric Guard ──▶ M14 outbox
```

| Thành phần | Chọn gì | Vì sao |
|---|---|---|
| Điều phối | LangGraph, nhánh song song bằng `Send`, không checkpointer | Rẽ nhánh tất định theo ý định, vùng tin cậy và phán quyết; bộ nhớ lưu có chủ đích thay vì ghi state sau mỗi bước |
| Bộ nhớ hội thoại | Thẻ lượt có cấu trúc, phiếu phân tích của hội thoại, một lần LLM viết lại câu hỏi tiếp | Câu hỏi tiếp phải giữ đúng bộ lọc và kỳ của lượt được nhắc tới; luật Q06 kiểm lại điều này trên SQL |
| Tiếng Việt | Aho-Corasick trên hai luồng có dấu/không dấu, MinHash LSH cho giá trị, ngữ pháp thời gian, lịch âm | Người dùng gõ không dấu và viết tắt; LLM hay tính sai ngày, nên code tính kỳ, LLM chỉ dịch cụm lạ sang cấu trúc |
| Truy xuất | 5 chỉ mục (bảng, cột, chỉ số, join, giá trị) × FTS/trigram và vector BGE-M3, gộp RRF, rerank khi sát điểm | Schema không phải văn bản; mỗi loại thẻ có cách tìm riêng. Bảng bị cấm lọc ngay trong truy vấn tìm kiếm |
| Đường join | Cây Steiner có trọng số ngữ cảnh, phát hiện fan-out và chasm trap | Chọn đường join ngắn nhất dễ đi qua bảng trung gian sai và làm nhân dòng |
| LLM | Một cổng cho Gemini, Groq, DeepSeek…; model yếu chạy trước, lỗi thì chuyển ngay model kế tiếp, gửi kép sau 6 s | Gói miễn phí hay 503 và hết hạn mức; mỗi lượt có trần 30 s |
| Embedding, rerank | BGE-M3 và bge-reranker-v2-m3, ONNX INT8 trên CPU | Không gửi schema ra ngoài, không tốn hạn mức |

Chi tiết từng module: [ARCHITECTURE.md](ARCHITECTURE.md) và báo cáo kiến trúc [docs/LVDA_Kien_truc_he_thong_v3.pdf](docs/LVDA_Kien_truc_he_thong_v3.pdf).

### 19 luật của bộ kiểm

| Nhóm | Luật |
|---|---|
| Lineage và định nghĩa (V01–V12) | định danh không tồn tại, sai cột đo, thiếu bộ lọc bắt buộc, bộ lọc khác định nghĩa, **nhân dòng do join**, sai hàm tổng hợp, sai khóa thực thể, sai cột thời gian, đường join chưa khai báo, lộ cột nhạy cảm, dùng đối tượng ngừng dùng, không phân tích được SQL |
| Đối chiếu câu hỏi (Q01–Q07) | lệch đối tượng, lệch số đo, thiếu hoặc sai kỳ, thiếu ngưỡng, suy thuộc tính từ dữ liệu cá nhân, câu hỏi tiếp đổi bộ lọc của câu trước, cộng trùng bảng ảnh chụp |

**Kết luận:** Xanh (khớp định nghĩa), Vàng (chưa có định nghĩa để so, tối đa cho câu ad-hoc), Đỏ (sai luật: đưa đi sửa; hết vòng sửa
vẫn Đỏ thì số bị ẩn sau lý do), Giữ lại (đụng dữ liệu cá nhân: không chạy).

## 4. Thực nghiệm

| Thí nghiệm | Dữ liệu | Cách chia | Chỉ số |
|---|---|---|---|
| **A. Bộ kiểm trên SQL có nhãn** | (a) 60 SQL đột biến từ SQL chuẩn của 12 chỉ số, kể cả 8 lỗi chung; (b) bản nháp đầu của agent; 60 SQL đúng | Toàn bộ là tập đánh giá; bộ kiểm không học từ dữ liệu | Recall, tỉ lệ báo nhầm, độ trễ p50/p95 |
| **B. Bộ kiểm so với LLM-as-judge** | 202 ca của A, mỗi bên chạy 3 lần | Như A | Recall, báo nhầm, tỉ lệ cùng kết luận qua 3 lần, chi phí |
| **C. Agent theo cấu hình A–D** | 116 câu hỏi tiếng Việt: 12 chỉ số × 9 mẫu câu, 9 câu ngoài phạm vi, 4 câu định nghĩa | Toàn bộ | Đúng / sai có cảnh báo / bị giữ / sai im lặng |
| **D. Hỏi đáp đầu-cuối với LLM thật** | Golden v0: 100 câu có nhãn trên Olist, chọn 50 câu rồi chia **dev 25 / test 25**; câu hỏi tiếp được tính thành lượt riêng (51 lượt ở dev) | Chỉ làm việc trên dev; **test giữ kín cho một lần đo cuối** | 4 tiêu chí chấm 1–5 (Correctness, Completeness, Relevance, Coherence) bằng LLM, đọc lại tay các lượt bị chấm thấp; đúng nối ngữ cảnh; p50/p95 |
| **E. Log hội thoại thật** | `backend/logs/trace.jsonl` + `app.qa_runs` | Không chia, dùng để tìm lỗi mới | Thời gian từng bước, số lần gọi model, loại lỗi |

Ở thí nghiệm D, agent chạy với vai viewer, không dùng cache, gửi `conversation_id` như app thật (không chỉ định trước lượt được
hỏi tiếp, để điểm bộ nhớ không bị cao giả).

## 5. Kết quả

### Bộ kiểm (thí nghiệm A, B)

| Phép đo | Kết quả |
|---|---|
| SQL sai bị bắt | **142/142**: (a) 60/60, (b) 82/82 |
| Báo nhầm trên SQL đúng | **0/60** |
| Thời gian kiểm | p50 **11,9 ms**, p95 17,4 ms, không gọi LLM |

| Bên kiểm | Recall | Báo nhầm | Cùng kết luận qua 3 lần | Chi phí mỗi ca |
|---|---|---|---|---|
| Bộ kiểm lineage | 100,0% | 0,0% | 100% | 0 USD |
| LLM chấm (mock-large) | 64,8% | 8,3% | 74,8% | 0,00063 USD |
| LLM chấm (mock-small) | 60,3% | 23,9% | 48,5% | 0,00004 USD |

### Hỏi đáp đầu-cuối với LLM thật (thí nghiệm D, tập dev, 14/12/2026)

| Phép đo | Kết quả |
|---|---|
| Lượt đạt cả 4 tiêu chí | **48/51** (lần chạy đầu: 39/51 về Correctness) |
| Câu hỏi tiếp nối đúng lượt | **26/26** |
| Điểm trung bình (1–5) | Correctness 4,92, Completeness 4,86, Relevance 4,98, Coherence 4,94 |
| Thời gian mỗi lượt | p50 **3,7 s**, p95 9,4 s (biểu đồ chọn sau khi số đã hiện, thêm 1,2–5,3 s) |

Báo cáo từng lượt: [backend/eval/golden_dev_ket_qua.html](backend/eval/golden_dev_ket_qua.html).

### Agent theo cấu hình (thí nghiệm C, model giả lập)

| Cấu hình | mock-small đúng | Sai im lặng |
|---|---|---|
| A. chỉ schema | 31,0% | 80/116 |
| B. + chỉ số và truy vấn mẫu | 57,8% | 49/116 |
| C. + nhãn của bộ kiểm | 56,9% | 0/116 |
| D. + tự sửa | 91,4% | 1/116 |

Bảng đầy đủ và cách đọc: [EVAL.md](EVAL.md).

### Ví dụ đầu ra

```
Hỏi:   giá trị đơn trung bình năm 2018
Đáp:   212,03 BRL                                   [Xanh, theo chỉ số aov]
       Giả định: chỉ tính đơn đã giao; mẫu số là số đơn, không phải số món
Phiếu: Lần 0: SQL chuẩn, Xanh

Hỏi:   thế xét theo phân bố miền thì s              (hỏi tiếp lượt #2: tồn kho theo tháng)
Đáp:   [Đỏ, số bị ẩn]  Câu SQL vẫn vi phạm luật kiểm định sau khi tự sửa nên con số dễ sai.
Phiếu: Lần 0: LLM viết, Đỏ V05
       V05 Nhân dòng do join: JOIN src_43.merch_fct_listing AS l ON p.id = l.product_id
```

## 6. Hạn chế và hướng cải thiện

| Hạn chế | Hệ quả | Hướng cải thiện |
|---|---|---|
| Lỗi ở thí nghiệm A do dự án tự sinh | 100% chỉ nói bộ kiểm bắt được **loại lỗi đã biết**, chưa nói gì về lỗi lạ của model thật | Gán nhãn tay các SQL sai lấy từ log thật |
| Thí nghiệm B, C dùng model giả lập | Hai bảng đó kiểm quy trình, chưa đo chất lượng model | Chạy lại với Gemini, Groq, DeepSeek |
| Tập dev nhỏ (25 câu) và đã dùng để sửa pipeline | Con số D lạc quan hơn thực tế | Chạy tập test một lần; mở rộng golden |
| Hết ngân sách 30 s khi LLM quá tải | Câu Đỏ có thể không kịp vòng sửa, chạy với số bị ẩn (log 17/12) | Ưu tiên vòng sửa cho lỗi nhân dòng; trần thời gian cho bước tìm giá trị |
| Câu hỏi tiếp có thể giữ bảng không chia được theo nhóm mới | Model đi đường vòng qua bảng trung gian, nhân dòng | Chỉ giữ bảng của câu trước khi bảng đó nối được tới nhóm mới |
| Luật Q07 bỏ sót khi SQL có lọc thời gian | Cộng nhiều lần chụp tồn kho trong một năm vẫn lọt | Báo lỗi khi khoảng lọc bao nhiều lần chụp mà không chọn một lần |
| Một dialect, đồng bộ tăng dần không thấy dòng bị xóa | Chỉ Postgres; bản sao có thể lệch | Bộ đọc catalog cho dialect khác; CDC |

## 7. Cài đặt và chạy

**Yêu cầu:** Docker Desktop. Chạy dev thêm Python 3.11 và Node 20.

```powershell
# Cách 1: toàn bộ trong Docker (lần đầu tự seed dữ liệu)
docker compose up -d --build           # db :5460, api :8020, web :5179, nguồn mẫu Postgres :5461
docker compose --profile mysql up -d   # tùy chọn: nguồn MySQL mẫu :3307

# Cách 2: chạy dev
docker compose up -d --wait db
cd backend
python -m venv .venv
.\.venv\Scripts\python -m pip install -e ".[mcp,dev]"
.\.venv\Scripts\python -m lvda.seed.bootstrap     # --reset, --olist-dir <csv Kaggle>, --no-enterprise
make models                                       # BGE-M3 + reranker ONNX INT8 (~1,1 GB) vào backend/models
.\.venv\Scripts\python -m uvicorn lvda.main:app --port 8020
cd ..\frontend; npm install; npm run dev
```

Mở http://localhost:5179, mật khẩu chung `lvda1234`:

| Email | Vai trò |
|---|---|
| `engineer@lvda.dev` | engineer: chứng nhận chỉ số, duyệt, cấu hình, cắm khóa LLM |
| `analyst@lvda.dev` | viewer: hỏi, kiểm SQL, xem dữ liệu (cột cá nhân bị che) |
| `guest@lvda.dev` | chưa có quyền, dùng để thử link chia sẻ |

**Cắm LLM:** engineer vào **Chỉ số & cấu hình → Luật, mô hình & giới hạn**, dán khóa Gemini, Groq hoặc DeepSeek (mã hóa Fernet,
chỉ hiện 4 ký tự cuối). Hoặc đặt `GEMINI_API_KEY`, `GROQ_API_KEY`, `DEEPSEEK_API_KEY` trong `.env`. Khóa JEV (tùy chọn) dán ở cùng
chỗ. Không có khóa LLM thì câu khớp chỉ số chuẩn và chế độ kiểm SQL vẫn chạy đầy đủ.

Các biến môi trường khác: [.env.example](.env.example). Trên Windows, nếu bootstrap báo `UnicodeEncodeError` thì đặt `PYTHONUTF8=1`.

**Tính năng khác:**
- **Kiểm SQL từ ngoài app:** `lvda verify --sql "…" --metric order_count` (thoát mã 1 khi Đỏ, dùng được trong CI); server MCP với
  5 tool `verify_sql`, `explain_sql_lineage`, `list_metrics`, `get_metric_definition`, `run_certified_metric`
  (`claude mcp add lvda -- <python> backend\mcp_server.py`).
- **Kết nối database:** dán chuỗi kết nối Postgres/MySQL, LVDA kiểm role chỉ đọc, chép vào `src_<id>`, đồng bộ tăng dần theo lịch.
- **Catalog và lineage cột** cho hàng trăm bảng; **chỉ số YAML** có phiên bản và chứng nhận; **chia sẻ** bằng link có hạn và
  nhật ký chỉ ghi thêm.
- Mô tả đầy đủ các màn hình: [docs/LVDA-chuc-nang-va-workflow.md](docs/LVDA-chuc-nang-va-workflow.md); trang giới thiệu ở
  http://localhost:5179/gioi-thieu.

## 8. Tái tạo kết quả

| Kết quả | Lệnh | Đầu ra |
|---|---|---|
| Test, lint, kiểu | `make check` (ruff, mypy, 479 test, ngưỡng phủ bộ kiểm 80%) | terminal |
| Thí nghiệm A, B, C | `make eval` (Windows: `.\scripts\eval.ps1`) | `backend/eval/results/*.md`, `app.eval_runs`, [EVAL.md](EVAL.md) |
| Thí nghiệm D | `cd backend; $env:PYTHONUTF8=1; python -m eval.dev_eval; python -m eval.dev_judge; python -m eval.dev_report` | `backend/eval/results/dev-latest.*`, `backend/eval/golden_dev_ket_qua.html` |
| Phân loại lượt và ý định | `python -m eval.routing_eval --days 7` | `backend/eval/results/routing-latest.json` |

Thí nghiệm A, B, C tất định (model giả lập có seed, dữ liệu tổng hợp có seed). Thí nghiệm D cần khóa LLM; kết quả dao động theo
model và lúc gọi, và bộ chấm nhớ kết quả trong `results/judge-cache.json`.

Test dùng chung database với app (:5460). Nếu dữ liệu dev đã bị sửa tay (ví dụ gỡ quyền của `analyst@lvda.dev`), chạy trên một
Postgres sạch sau `lvda.seed.bootstrap`, giống CI. CI (`.github/workflows/ci.yml`): gitleaks, ruff, mypy, bootstrap, pytest kèm
coverage, đánh giá, build frontend.

## 9. Cấu trúc repository

```
backend/
  lvda/
    rag/          pipeline LangGraph: graph.py, bộ nhớ hội thoại, phiếu hiểu JEV, M0–M14, ModelGateway, DecisionPort
    verifier/     guard, dấu vân tay lineage (sqlglot), 19 luật
    agent/        điều phối một lượt hỏi, soạn đáp án, biểu đồ, đường cũ dùng cho thí nghiệm C
    api/          FastAPI
    seed/         dữ liệu tổng hợp Olist và kho 500 bảng
    obs.py        trace từng lượt, ngân sách thời gian
  warehouse/      view mart, schema.yml
  metrics/        định nghĩa chỉ số YAML, Metric Skills
  eval/           tập đánh giá, script chạy, kết quả
  tests/          pytest
  mcp_server.py   server MCP
frontend/src/     React + Vite: pages/, components/, landing/ (trang giới thiệu), charts/
docs/             báo cáo kiến trúc, mô tả chức năng, media demo, file trạng thái giao diện
demo-warehouse/   script sinh kho mẫu
docker/, scripts/ image Postgres có pgvector, script chạy trên Windows
```

## 10. Phần việc của tác giả

Dự án cá nhân. Ý tưởng bộ phân tích SQL và đồ thị lineage bắt nguồn từ dự án nhóm P-116 Lineage AI (VinUni AI20K); LVDA
không dùng lại mã của dự án đó mà viết lại từ đầu thành một agent riêng. Tác giả làm toàn bộ phần trong repo này:
- thiết kế và cài đặt bộ kiểm 19 luật, dấu vân tay lineage, bộ sinh SQL đột biến và các thí nghiệm A–E;
- pipeline LangGraph M0–M14, bộ nhớ hội thoại, cổng LLM nhiều model, tích hợp JEV và ONNX;
- catalog, đồng bộ tăng dần, phân quyền, server MCP, CLI;
- giao diện React và trang giới thiệu;
- tập golden và việc gán nhãn.

Công cụ AI (Claude Code) được dùng để hỗ trợ viết mã và tài liệu; quyết định thiết kế và kiểm chứng kết quả do tác giả thực hiện.
