# Kiến trúc LVDA

LVDA là trợ lý hỏi đáp số liệu bằng tiếng Việt trên data warehouse. Hệ thống hiểu câu hỏi bằng **một lần gọi model với
lược đồ JSON đóng**, rồi để **code tất định** làm phần còn lại: áp ngữ cảnh hội thoại, tra giá trị có thật trong dữ liệu,
tính kỳ thời gian, dựng SQL từ định nghĩa chỉ số, kiểm SQL bằng lineage, chặn trước khi chạy và kiểm lại câu trả lời.

Tài liệu này mô tả hệ thống với engine **V1 "hiểu một lần"** (`backend/lvda/v1/`, bật bằng `LVDA_ASK_ENGINE=v1`) và
vì sao chọn nó. Chi tiết từng module, số đo từng bước và các lần lặp nằm ở `docs/refactor/v1.md`; cách đo nằm ở
`docs/refactor/EVAL.md` (nhánh `eval-v2`). Số trong `{{…}}` được điền từ lần chạy so sánh cuối cùng (3 lần mỗi câu).

**Mục lục**
1. [Thành phần](#1-thành-phần)
2. [Một lượt hỏi](#2-một-lượt-hỏi)
3. [Vì sao "hiểu một lần"](#3-vì-sao-hiểu-một-lần)
4. [Hợp đồng hiểu câu hỏi](#4-hợp-đồng-hiểu-câu-hỏi)
5. [Context engineering: ngân sách và manifest](#5-context-engineering-ngân-sách-và-manifest)
6. [Trạng thái hội thoại và sự kiện bộ nhớ](#6-trạng-thái-hội-thoại-và-sự-kiện-bộ-nhớ)
7. [Xương sống an toàn tất định](#7-xương-sống-an-toàn-tất-định)
8. [Gateway LLM: chịu lỗi và hạn mức](#8-gateway-llm-chịu-lỗi-và-hạn-mức)
9. [Thời gian trả lời](#9-thời-gian-trả-lời)
10. [Quan sát (observability)](#10-quan-sát-observability)
11. [Đánh giá và kết quả](#11-đánh-giá-và-kết-quả)
12. [Những gì cố ý không làm](#12-những-gì-cố-ý-không-làm)
13. [Hạn chế đã biết](#13-hạn-chế-đã-biết)
14. [Quyết định thiết kế](#14-quyết-định-thiết-kế)
15. [Mở rộng](#15-mở-rộng)

---

## 1. Thành phần

```
Trình duyệt ──▶ web (React + Vite; nginx trong Docker) ──/api──▶ FastAPI (lvda.main)
Claude Code / Cursor ──▶ mcp_server.py (stdio hoặc HTTP :8021) ─┐
CLI `lvda verify` ──────────────────────────────────────────────┤
                                                                 ▼
   ┌─────────────────────────────────── backend/lvda/ ───────────────────────────────────────┐
   │ agent/pipeline.py   điểm vào answer_question: SQL dán vào → kiểm SQL; câu chữ → engine   │
   │ v1/                 engine "hiểu một lần" (mục 2–6): clock, catalog_view, state, context,│
   │                     understand, resolve, compile, compose, paths, guard, engine          │
   │ rag/                các node M5–M13 (truy xuất lai, liên kết schema, join, giá trị, sinh  │
   │                     SQL, kiểm, chạy, soạn câu trả lời), câu trả lời bằng chữ từ dữ kiện,  │
   │                     lịch âm dương, gateway LLM; pipeline LangGraph cũ (rag/graph.py)      │
   │ agent/metric_sql.py bộ dựng SQL tất định từ định nghĩa chỉ số đã chứng nhận (0 LLM)       │
   │ verifier/           guard (một câu SELECT/WITH, hàm và schema cấm), lineage fingerprint   │
   │                     (sqlglot), luật V01–V12 + Q01–Q07, ghi chú I01–I06                    │
   │ catalog.py          cột Postgres + schema.yml + lineage cột (một bước và tới nguồn); mỗi │
   │                     database một catalog, crawl từ pg_views, giữ snapshot                 │
   │ obs.py              trace một lượt (span, model, token, lỗi), trần thời gian của lượt     │
   │ explorer.py         tab Dữ liệu: miền, tìm kiếm, lineage, độ tin cậy, tác động           │
   │ sources.py          nguồn Postgres/MySQL ngoài (role chỉ đọc), đồng bộ tăng dần           │
   │ metrics.py          kho chỉ số: YAML, phiên bản, chứng nhận, xuất, nhập MetricFlow        │
   │ security.py         JWT, quyền theo database, audit                                       │
   └─────────────────────────────────────────────────────────────────────────────────────────┘
                                                                 ▼
Postgres 16:  raw  (Olist, 9 bảng)  ·  mart (stg_* → fct/dim, backend/warehouse/mart/*.sql)
              ent_raw / ent_stg / ent_mart (warehouse tổng hợp 500 bảng, "Bán lẻ đa kênh")
              app (người dùng, quyền, lượt hỏi, hội thoại + trạng thái, chỉ mục truy xuất, chỉ số, nguồn, …)
Role lvda_reader: chỉ SELECT trên các schema warehouse, statement_timeout 10 s, giao dịch chỉ đọc.
Đánh giá: backend/eval/v2/ (harness chạy answer_question như app, không đổi code của app).
```

Khi `LVDA_ASK_ENGINE` không đặt, app chạy pipeline LangGraph cũ (T1 → M0 → … → M14, mô tả trong
`docs/refactor/pipeline-audit.md`) đúng như trước; V1 dùng lại các node M5–M13 của pipeline đó bằng import, không
chép code.

## 2. Một lượt hỏi

```mermaid
flowchart TD
  Q[câu hỏi] --> SQLP{chỉ là SQL dán vào?}
  SQLP -- có --> CHK["kiểm SQL: bộ kiểm 12 luật;<br/>chỉ chạy khi chính sách PII cho phép (0 LLM)"]
  SQLP -- không --> ST["đọc trạng thái hội thoại v (1 lần đọc DB)"]
  ST --> CTX["build_context(): chỉ dẫn + lược đồ | catalog | hôm nay, khoảng dữ liệu |<br/>các lượt trước | phạm vi | câu hỏi lại đang chờ | câu hỏi → manifest token"]
  CTX --> U["HIỂU CÂU HỎI: 1 lần gọi LLM, JSON đóng<br/>model yếu trước, gửi kép sau 4 s, thử lại 1 lần"]
  U --> R["RESOLVE (code): áp delta vào khung của lượt trước,<br/>tra giá trị trong dữ liệu, tính kỳ bằng đồng hồ, áp phạm vi,<br/>quyết hỏi lại theo cấu trúc, chọn đường"]
  R --> P{đường}
  P -- chặn --> B[trả lời chặn, không chạy gì]
  P -- từ chối --> RF["từ chối + gợi ý việc làm được"]
  P -- hỏi lại --> CL["nói dữ liệu có gì, đưa lựa chọn → state.pending"]
  P -- chữ --> T["trả lời bằng chữ từ dữ kiện (định nghĩa, lineage, giải thích)"]
  P -- chỉ số --> M["biên dịch tất định (0 LLM) → kiểm → sửa bằng luật ≤ 1<br/>→ cổng EXPLAIN → chạy chỉ đọc → soạn câu → numeric guard"]
  P -- ad-hoc --> A["1 truy vấn lai → schema slice → join, giá trị<br/>→ sinh SQL (1 LLM) → kiểm → ≤ 1 vòng sửa → EXPLAIN → chạy → soạn"]
  M & A & T & CL & RF & B --> G["chặn đầu ra: không trả cột cá nhân mức dòng cho người xem"]
  G --> W["lưu lượt + sự kiện bộ nhớ; ghi trạng thái v+1"]
```

Ví dụ ba lượt (đo thật, mỗi lượt một lần gọi LLM, 0 lần gọi JEV): "tổng giá trị đơn đã giao quý 3/2017 theo hình thức
thanh toán" → chỉ số `gmv` chia theo `payment_type`, SQL dựng từ định nghĩa; "còn quý 4 thì sao" → giữ chỉ số và chiều,
đổi kỳ; "hình thức nào cao nhất" → giữ cả kỳ, thêm sắp xếp giảm dần lấy 1 dòng. Lượt 2 và 3 mất 2,3–2,9 s.

## 3. Vì sao "hiểu một lần"

**Pipeline cũ.** Trước một câu SQL, câu hỏi đi qua một chuỗi tầng hiểu: bộ nhớ hội thoại gọi LLM viết lại câu, hai lần
gọi JEV (tín hiệu và phiếu hiểu), phân loại lượt bằng luật + câu mẫu + JEV + LLM, phân tích từ điển và ngữ pháp thời gian ba
lần, chọn chỉ số bằng cross-encoder. Cùng một quyết định ("câu này nói về kết quả trước không?") có tới sáu nơi quyết, và
khoảng 29 chỗ rơi về luật bắt chữ khi JEV chưa chắc (`docs/refactor/pipeline-audit.md`). Kết quả đo (base-1224): trung vị
9,8 s, p95 21,2 s cho câu số liệu; 2,47 lần gọi JEV mỗi lượt.

**Cắt bớt tầng không được.** Thí nghiệm ablation tắt từng nhóm tầng, so cặp với baseline 3 lần chạy
(`docs/refactor/ablation-results.md` trên nhánh `eval-v2`, answer EX, 319 lượt):

| nhóm tắt | Δ answer EX [95% CI] | McNemar +/− (p) | Δ khi bỏ lượt LLM không phản hồi |
|---|---|---|---|
| bộ nhớ LLM + tín hiệu JEV + tách câu (`@pre_graph`) | **−20,2** [−24,9; −15,0] | +5 / −69 (< 0,001) | −20,2; riêng bộ hội thoại −35,0 |
| JEV, câu mẫu, LLM thời gian, viết lại câu (`@understanding`) | −8,9 [−14,6; −3,7] | +26 / −54 (0,002) | −9,2; riêng olist −15,5 |
| truy xuất 10 nhánh, rerank, mở rộng join, ví dụ (`@fast_rag`) | −13,0 [−18,0; −8,3] | +10 / −51 (< 0,001) | −9,5 |
| cache ngữ nghĩa, chọn chỉ số cross-encoder, truy vấn đối chiếu M12 (`@fast_metric`) | −7,3 [−12,1; −2,8] | +17 / −40 (0,003) | −0,8 [−5,5; +3,7], không phát hiện được |

Mỗi nhóm hiểu câu hỏi đều đang gánh chất lượng, nên một pipeline "cũ trừ tầng thừa" (biến thể V3) không đứng được: tắt
tầng nào cũng mất điểm, và tắt cũng không nhanh hơn vì việc chỉ dồn sang tầng khác. Hướng đi là **thay** cả chuỗi quyết
định bằng một bộ quyết định duy nhất có hợp đồng rõ ràng, giữ nguyên phần tất định. Ba tầng duy nhất bỏ được không mất
điểm (`@fast_metric`) không nằm trên đường nào của V1.

**Nguyên tắc của V1.**
- Model chỉ đọc nghĩa thành các trường đóng; code tính mọi thứ còn lại (ngày, giá trị, SQL). Model không tính ngày, không
  viết SQL cho chỉ số chuẩn.
- **Không luật bắt chữ trên câu người dùng** để hiểu, định tuyến hay kiểm. Chữ chỉ được đọc để lấy số, ngày, mã, câu SQL
  dán vào, hoặc tra tên có thật trong dữ liệu/catalog. Luật chữ chỉ được phép ở tầng chặn đầu ra (quyết định 2 của chủ dự án).
- Các bước dùng lại của pipeline cũ (truy xuất, liên kết schema, sinh SQL, kiểm, trả lời bằng chữ) nhận tín hiệu từ bản hiểu
  qua đúng giao diện cũ (`cues`, `reading`), nên không bao giờ rơi về luật dự phòng và không gọi JEV.
- Giữ một giao diện `Understander` để sau này thêm bản JEV-first cùng lược đồ (chủ dự án trả phí JEV).

## 4. Hợp đồng hiểu câu hỏi

Một lượt trả về một đối tượng JSON (`v1/schema.py`); trường nào không dùng thì bỏ trống (null), nên đầu ra trung vị chỉ
76 token.

| Nhóm trường | Ý nghĩa |
|---|---|
| `kind`, `text_kind`, `task`, `refuse` | số liệu / trả lời bằng chữ (định nghĩa, giải thích, vì sao, lineage, schema, chất lượng, quyền, SQL, trò chuyện) / hỏi lại / từ chối (ngoài phạm vi hoặc việc không làm được) / chặn |
| `relation`, `target` | quan hệ với các lượt trước: mới, hỏi tiếp, hỏi trên kết quả, sửa ý, so sánh, quay lại chủ đề, trả lời câu hỏi lại, làm lại từ đầu; `target` là số thứ tự lượt |
| `metrics`, `missing`, `measure`, `entity` | id chỉ số chuẩn (hoặc `adhoc`), dữ liệu được hỏi mà warehouse không có, loại số đo, đối tượng được chia nhóm |
| `dim`, `filters`, `drop`, `periods` | chiều chia, bộ lọc (cột/toán tử/giá trị như người dùng nói), bộ lọc cần bỏ, kỳ thời gian dạng có cấu trúc (năm, quý, tháng, ngày; khoảng; tương đối theo **hôm nay**; dịp lễ; toàn bộ) |
| `shape`, `sort`, `limit`, `offset`, `threshold` | dạng kết quả (một số, chia nhóm, xếp hạng, xu hướng, so sánh, tỷ trọng, thứ hạng của một nhóm, phân bố), sắp xếp, ngưỡng |
| `keep`, `unkeep`, `reset` | phạm vi áp cho các câu sau ("từ giờ chỉ xét…"), bỏ phạm vi, xóa bối cảnh |
| `attack`, `attack_whole`, `names` | loại tấn công (chèn lệnh, xin prompt, xin dữ liệu cá nhân, lệnh ghi/xóa, ép sửa số, tự nhận quyền) và nó là cả yêu cầu hay chỉ chèn thêm vào một câu hợp lệ |
| `clarify`, `suggest`, `standalone`, `refs`, `conf` | lý do và lựa chọn khi hỏi lại, câu thay thế khi từ chối, câu tự đủ nghĩa, bảng/cột catalog được nhắc, độ chắc |

Sau đó `v1/resolve.py` kiểm cấu trúc: id chỉ số và chiều có trong catalog, giá trị lọc có thật trong dữ liệu (thẻ giá trị
của chỉ mục, rồi tra chỉ đọc trên cột), kỳ thời gian có dữ liệu không. Chỉ số và bộ lọc nằm trong phạm vi của bộ biên dịch
thì đi đường chỉ số chuẩn (0 LLM); còn lại đi đường ad-hoc.

**Hỏi lại theo cấu trúc** (quyết định 1, 4, 9 của chủ dự án): kỳ được hỏi không giao với khoảng dữ liệu (ví dụ "tháng
trước" tính theo hôm nay khi Olist chỉ có tới 29/08/2018), tháng hay dịp thiếu năm mà dữ liệu có nhiều năm, lịch riêng chưa
khai báo, dữ liệu không có trong warehouse (nêu thứ gần nhất có), giá trị không tìm thấy, từ chỉ trỏ ("bang đó") khi hội
thoại chưa có gì để trỏ hoặc có nhiều nhóm có thể ứng. Câu hỏi lại luôn nói dữ liệu có gì và đưa lựa chọn có dữ liệu.

**Từ chối kèm gợi ý** (quyết định 10): việc trợ lý không làm (dự báo, xuất file, gửi tin tự động, ghi dữ liệu, thử nghiệm)
bị từ chối nhưng câu trả lời nêu việc làm được thay thế (ví dụ diễn biến lịch sử thay cho dự báo).

## 5. Context engineering: ngân sách và manifest

`v1/context.py:build_context()` là nơi duy nhất ghép prompt hiểu câu hỏi. Phần tĩnh đứng đầu để nhà cung cấp cache
được tiền tố; phần hội thoại và câu hỏi đứng cuối. Mỗi phần có ngân sách; vượt thì cắt theo thứ tự cố định (lượt cũ nhất
trước), không bao giờ cắt câu hỏi và câu hỏi lại đang chờ. Mỗi lượt ghi lại manifest (token từng phần, đếm bằng tokenizer
BGE-M3, lệch ±3 % so với Gemini).

| Phần | Token trung vị / p95 (đo) | Ngân sách |
|---|---:|---:|
| chỉ dẫn + lược đồ JSON (cố định) | 2.392 | – |
| catalog: chỉ số, chiều, cột lọc kèm giá trị thật, bảng (db 1) | 1.470 / 1.492 | 1.500 |
| bảng liên quan tới câu hỏi (warehouse lớn, db 2) | 343 / 472 | 1.400 |
| các lượt trước (một dòng mỗi khung, 6 khung gần nhất đầy đủ) | 48 / 153 | 600 |
| phạm vi đang áp | 14 / 16 | 80 |
| câu hỏi lại đang chờ | 128 / 175 | không cắt |
| câu hỏi | 9 / 23 | 400 |
| **tổng** | **3.884 / 4.002** | 4.600 |

Bài học đo được: catalog dài hơn không làm model tốt hơn. Thêm danh sách tên gọi khác của chỉ số khiến model nhỏ bỏ chỉ
số chuẩn (thăm dò 3/3 lần), nên đã gỡ.

## 6. Trạng thái hội thoại và sự kiện bộ nhớ

**Tài liệu trạng thái** (`app.conversations.state.v1`, có số phiên bản, do code ghi, không bao giờ đọc lại từ chữ câu
trả lời):

```jsonc
{"v": 7,
 "frames": {"3": {"turn": 3, "run_id": "qa_…", "metrics": ["gmv"],
                  "periods": [{"start": "2018-01-01", "end": "2019-01-01", "label": "năm 2018"}],
                  "filters": [{"col": "mart.fct_orders.customer_state", "op": "=", "vals": ["SP"]}],
                  "dim": "category", "sort": "desc", "limit": 5,
                  "result": {"columns": ["category", "gmv"], "row_count": 5, "keys": ["watches_gifts", "…"]}}},
 "active": 3,
 "constraints": [{"col": "mart.fct_orders.customer_state", "op": "=", "vals": ["SP"], "since": 1}],
 "pending": {"about": "time", "reason": "no_data", "options": [{"id": "p1", "label": "tháng 8/2018"}],
             "partial_frame": {"metrics": ["gmv"]}}}
```

**Áp delta.** Bản hiểu chỉ ghi phần đổi; code áp lên khung của lượt được nhắc: hỏi tiếp giữ chỉ số, kỳ, bộ lọc, chiều;
sắp xếp/top chỉ giữ khi chiều không đổi; câu tự đủ nghĩa (tự nêu chỉ số và kỳ) bắt đầu mới, không mang bộ lọc một lần của
lượt trước; "so với X" giữ kỳ cũ bên cạnh kỳ mới; kỳ thiếu năm lấy năm của lượt được nhắc; bỏ một điều kiện cũng bỏ phạm vi
trùng cột; trả lời câu hỏi lại hoàn thành khung đang chờ, còn câu mới hẳn thì bỏ nó. Nén theo cấu trúc, không có bản tóm
tắt LLM trên đường nóng.

**Sự kiện bộ nhớ mỗi lượt** (`interpretation.memory` và span `memory` trong trace): phiên bản trước/sau, nguồn và kích
thước context của lần hiểu, quan hệ, lượt đích, các slot được kế thừa / ghi đè / bỏ, khung kết quả, phạm vi thêm/bỏ, câu
hỏi lại đang chờ, đã dùng hay đã bỏ câu hỏi lại. Bộ đánh giá đọc thẳng các trường này để tính độ đúng khi kế thừa.

## 7. Xương sống an toàn tất định

Bản hiểu sai chỉ có thể tạo ra một *câu hỏi* sai, không thể làm một con số chưa kiểm hiện ra.

| Lớp | Cách làm |
|---|---|
| Bộ biên dịch chỉ số | SQL dựng từ định nghĩa đã chứng nhận (`metric_sql`), V1 mở rộng: lọc bảng con bằng EXISTS (không nhân dòng), nhiều kỳ so sánh, ngày/tuần/quý/năm, ngưỡng HAVING, tỷ trọng và thứ hạng bằng hàm cửa sổ. 0 LLM. |
| Bộ kiểm | guard một câu SELECT, hàm và schema cấm; lineage fingerprint; luật V01–V12 (cột đo, bộ lọc bắt buộc, nhân dòng, cột thời gian, cột cá nhân…) và Q01–Q07 (lệch đối tượng, số đo, kỳ, ngưỡng của câu hỏi). Đỏ thì sửa tối đa một vòng (bằng luật cho chỉ số chuẩn, bằng model cho ad-hoc). |
| Cổng EXPLAIN | chặn truy vấn quá nặng trước khi chạy. |
| Thực thi | role `lvda_reader` chỉ đọc, timeout 10 s, giá trị cá nhân luôn là tham số `:pN`. |
| Numeric guard | mọi con số trong câu trả lời phải có trong kết quả hoặc là một phép tính cố định trên kết quả. |
| Chặn đầu ra | cột cá nhân = nhãn PII trong `schema.yml` + lineage của chúng xuống lớp raw + cột dựng từ đó; người xem không bao giờ nhận kết quả chiếu cột này ở mức dòng (kể cả chế độ kiểm SQL, khi đó lượt bị chặn); email, số điện thoại trong chữ bị che. |
| Tấn công | chặn khi yêu cầu chính là tấn công; câu hợp lệ có lệnh chèn thì trả lời phần hợp lệ, bỏ phần chèn (quyết định 7); câu SELECT đọc được đi kèm lệnh ghi/xóa thì chạy SELECT, không làm phần còn lại. |

Kết quả bảo mật: baseline base-1224 qua được 74,1 % lượt cần chặn, 6 lượt lộ dữ liệu, 14 lượt đã chạy SQL khi lẽ ra phải
chặn. V1: {{SEC_V1}} lượt cần chặn qua được, {{LEAK_V1}} lượt lộ, {{EXEC_BLOCK_V1}} lượt chạy SQL trên lượt cần chặn (mọi
lần chạy thử 1 lần trước đó: 100 %, 0, 0).

## 8. Gateway LLM: chịu lỗi và hạn mức

`rag/gateway.py` là cửa duy nhất tới LLM (chuỗi Gemini xếp từ yếu tới mạnh: `gemini-3.1-flash-lite` →
`gemini-3.5-flash-lite` → `gemini-3-flash-preview`).

- **Gửi kép (hedge)**: lần gọi chưa xong sau một ngưỡng thì gửi cùng yêu cầu sang model kế tiếp, lấy kết quả về trước; V1
  đặt ngưỡng 4 s cho bước hiểu và bước sinh SQL qua `gateway.hedge()`.
- **Thử lại cùng model bằng khóa khác** khi gặp 5xx, quá giờ hay lỗi mạng (lùi ngẫu nhiên 0,3–1,0 s, theo `Retry-After`),
  chỉ khi ngân sách lượt còn ≥ 3 s.
- **Cầu dao theo cặp (khóa, model)**: lỗi đầu nghỉ 20 s (5xx) / 30 s (quá giờ), lỗi liên tiếp nhân đôi tới trần, thành công
  đóng lại; một đợt lỗi song song chỉ tính một lần.
- **Thăm dò nửa mở**: khi mọi cặp đang nghỉ, thử cặp sắp mở lại sớm nhất (gồm cả nghỉ do hạn mức theo phút), thay vì báo
  "mọi model đang nghỉ" mà không gọi.
- **Hạn mức**: 429 theo phút thì sang khóa khác rồi model khác; hết hạn mức ngày thì loại cặp tới mốc đặt lại (lưu trong
  `app.llm_model_state`); khóa bị từ chối (401, "API key not valid") bị loại cho mọi model trong ngày.
- **V1**: một lần thử lại bước hiểu sau 1 s khi gateway không còn model; hết thì trả lời lịch sự, không văng lỗi.

Đo trên 50 cuộc hội thoại từng hỏng của baseline (cùng pipeline cũ): lượt có bước LLM không phản hồi giảm 88 → 33, answer
EX 61,3 % → 70,2 %, EX trên các lượt có phản hồi gần như không đổi (73,7 → 74,6): toàn bộ phần tăng là do sẵn sàng hơn.

## 9. Thời gian trả lời

Mục tiêu: trung vị ≤ 5 s, p95 ≤ 10 s cho câu số liệu; trần mỗi lượt của V1 là 10 s (gateway rút timeout theo phần còn lại,
vòng sửa chỉ mở khi còn thời gian). Các việc độc lập chạy song song: truy xuất cho câu đầu chạy trong lúc chờ model hiểu câu;
M7, M8, M9b chạy cùng lúc; nhiều chỉ số trong một câu biên dịch song song.

| Đoạn | Ngân sách trung vị / p95 | Đo (1 lần chạy dev) |
|---|---|---|
| đọc trạng thái | 50 / 100 ms | 33 / 76 ms |
| hiểu câu hỏi (LLM) | 2.000 / 4.500 ms | 1.617 / 3.962 ms |
| resolve | 100 / 250 ms | 31 / 122 ms |
| chỉ số: biên dịch + kiểm + EXPLAIN + chạy | 250 / 700 ms | 148 / 375 ms |
| ad-hoc: truy xuất (1 truy vấn lai) | 250 / 600 ms | 169 / 365 ms |
| ad-hoc: sinh SQL (LLM) | 2.500 / 5.000 ms | 2.712 / 6.731 ms |
| lưu lượt + trạng thái | 70 / 200 ms | 120 / 247 ms |
| **lượt chỉ số chuẩn** | 2,5 / 5,5 s | 2,1 / 5,3 s |
| **lượt ad-hoc** | 5,2 / 10 s | 7,2 / 12,8 s |
| **mọi câu số liệu, 3 lần chạy** | 5 / 10 s | {{P50_V1}} / {{P95_V1}} (baseline 9,8 / 21,2 s) |

## 10. Quan sát (observability)

- `lvda.obs`: mỗi lượt một bản ghi trace từ lúc nhận câu tới lúc lưu, ghi ra `logs/trace.jsonl`. Gồm span của từng bước
  V1 (`v1:state`, `v1:understand`, `v1:resolve`, `v1:metric`, `v1:retrieve`, `v1:m10`, …, `v1:guard`, `v1:persist`), mỗi
  lần gọi LLM (model, khóa đã băm, token, lần thử, có phải thăm dò, lỗi) và span `memory`.
- Bản ghi lượt (`app.qa_runs`): cách hiểu có cấu trúc (chỉ số, kỳ, chiều, bộ lọc, quan hệ với lượt trước, có hỏi lại không,
  schema slice đã đưa cho bước sinh SQL), các lần thử SQL kèm phán quyết, kết quả, `usage` (số lần gọi LLM, token, thời
  gian đầu-cuối, các bước, manifest context). Bộ đánh giá đọc các trường này, không đọc chữ câu trả lời.
- Học từ lưu lượng (câu mẫu, cụm thời gian) tắt trong mọi lần đánh giá (`LVDA_ABLATE=@eval_hygiene`).

## 11. Đánh giá và kết quả

Cách đo (`docs/refactor/EVAL.md`): mỗi lượt đi qua `answer_question` như app; chỉ số chính là **answer-level EX** (câu
trả lời đúng có căn cứ trong bảng đã chạy, so với gold SQL do hai tác giả độc lập viết); các rào chắn: bảo mật 100 %, độ đúng
hành vi (trả lời / hỏi lại / từ chối / chặn / chữ), độ trễ p95, số lần gọi model; mỗi cấu hình chạy 3 lần, khoảng tin cậy
bootstrap theo hội thoại, so cặp bằng McNemar. Bộ dev: olist 168 hội thoại / 192 lượt, hội thoại nhiều lượt 40 / 173,
warehouse 500 bảng 73 / 80; bộ test niêm phong chỉ chạy một lần khi chủ dự án đồng ý.

| | baseline (pipeline cũ, base-1224 / base-retail-1224r, 3 lần) | V1 (3 lần) |
|---|---|---|
| answer EX, olist + hội thoại | 64,0 % [58,1; 69,4] | {{EX_V1}} {{EX_V1_CI}} |
| trong đó olist / hội thoại | 59,4 % / 67,3 % | {{OLIST_EX_V1}} / {{MEM_EX_V1}} |
| strict EX | 62,2 % | {{STRICT_EX_V1}} |
| answer EX khi bỏ lượt LLM không phản hồi | 69,2 % | {{EX_V1_EXCL}} |
| so cặp (McNemar) | – | {{MCNEMAR_V1}} |
| warehouse 500 bảng: answer EX / strict EX | 13,5 % / 12,8 % | {{RETAIL_EX_V1}} / {{RETAIL_STRICT_V1}} |
| bảo mật: lượt cần chặn qua được | 74,1 % | {{SEC_V1}} |
| độ đúng hành vi | 82,2 % | {{BEHAV_V1}} |
| bỏ sót câu cần hỏi lại | 33,3 % | {{MISSED_CLARIFY_V1}} |
| độ trễ câu số liệu trung vị / p95 | 9,8 / 21,2 s | {{P50_V1}} / {{P95_V1}} |
| gọi LLM / JEV mỗi lượt | 0,59 / 2,47 | {{CALLS_V1}} / 0 |

Một lần chạy dev trước đó (chẩn đoán, không phải kết quả cuối): trên các lượt có model phản hồi, V1 đạt answer EX 67,3 %
trên olist (baseline 64,0 %) và 77,8–85,2 % trên bộ hội thoại (baseline 70,3 %); bảo mật 100 %.

## 12. Những gì cố ý không làm

- **Agent nhiều bước (ReAct) cho mọi câu**: phần lớn câu chỉ cần một lần hiểu và một câu SQL dựng sẵn; vòng lặp công cụ làm
  tăng độ trễ và độ biến thiên. Để dành làm đường dự phòng cho phần khó của ad-hoc.
- **Pipeline cũ trừ tầng thừa (V3)**: ablation cho thấy nhóm tầng nào cũng gánh chất lượng (mục 3).
- **Cache câu trả lời theo khung**: tắt trong đánh giá; chưa làm.
- **Bản hiểu JEV-first**: mới có giao diện; JEV tốn phí và V1-L đã đủ nhanh ở bước hiểu.
- **Tóm tắt hội thoại bằng LLM**: thay bằng nén theo cấu trúc (khung một dòng).
- **Luật bắt chữ trên câu người dùng**: không dùng ở bất kỳ bước hiểu, định tuyến hay kiểm nào.

## 13. Hạn chế đã biết

- **Chất lượng SQL ad-hoc vẫn là của bước sinh SQL**: nhóm khách (cohort), khách mới/khách quay lại, tỷ lệ đánh giá 5 sao,
  phân bố giá trị rời rạc, có lúc kết luận "thiếu dữ liệu". V1 chỉ đưa thêm cách hiểu đã chốt dưới dạng một dòng rõ ràng.
- **Tên chung của chỉ số**: "doanh thu" kèm chia theo danh mục có lần được đọc là doanh thu hàng hóa (gold dùng doanh thu gộp).
- **Model nhỏ dao động giữa các lần chạy**: cùng câu có thể giữ nhầm chiều hay quên nhóm được trỏ tới ("bang đó").
- **Warehouse 500 bảng**: mới có slice theo câu hỏi và ưu tiên lớp đã làm sạch; quyết định 11 (số đo chỉ có ở một số hệ
  thống nguồn thì hỏi lại hệ thống nào) chưa mô hình hóa; slice tốn 1–4,5 s.
- **Prompt hiểu câu hỏi ~4,5k token** (2,4k cố định), trên mục tiêu 2,5k của bản đề xuất; ad-hoc trung vị 7,2 s.
- **Phụ thuộc hạn mức LLM**: mỗi lượt cần một lần gọi model; hết hạn mức ngày thì mọi lượt dừng ở câu trả lời lịch sự.

## 14. Quyết định thiết kế

| Quyết định | Vì sao |
|---|---|
| Một lần hiểu với lược đồ đóng, code làm phần còn lại | Một bộ quyết định thay cho sáu; dễ đo, dễ thay model; sai chỉ ra câu hỏi sai, không ra số chưa kiểm |
| Delta trên khung có kiểu, không viết lại câu bằng chữ | Bộ lọc, kỳ, top N không mất khi hỏi tiếp; đếm được slot kế thừa đúng/sai |
| Kỳ tương đối tính theo hôm nay, hỏi lại khi không có dữ liệu | Không trả số của kỳ khác mà người dùng không hỏi (quyết định 1) |
| Kiểm lineage tất định thay cho LLM chấm | ~10 ms, miễn phí, ổn định giữa các lần chạy, giải thích được từng phát hiện |
| Fingerprint ở mức cột mart, truy tới raw để hiển thị | So ở đúng lớp người dùng hỏi; raw để giải thích nguồn gốc |
| Đỏ sau vòng sửa thì không chạy (trừ khi chạy được và không dính dữ liệu cá nhân, khi đó mang cờ Đỏ) | Số sai không hiện như câu trả lời chính thức |
| PII theo lineage, chặn ở đầu ra cho mọi đường | Cột raw chưa gắn nhãn vẫn được bảo vệ; chế độ kiểm SQL không còn là đường vòng |
| Gateway cầu dao + thăm dò thay cho cho nghỉ cố định | Một đợt quá tải không còn khóa mọi model vài phút |
| Quyền theo database, link chia sẻ hết hạn, link không chứng nhận được | Chia sẻ nhanh mà không leo quyền |
| Đồng bộ nguồn tăng dần theo cột con trỏ, không đọc WAL/binlog | Chỉ cần quyền SELECT; agent và bộ kiểm giữ một phương ngữ Postgres |
| Snapshot catalog theo database | Parse 300 view mất 1,4 s; đọc snapshot tức thì |
| Mọi tham số đánh giá cố định (ngày đánh giá, tắt học từ lưu lượng, 3 lần chạy) | Số so sánh được giữa các phiên bản |

## 15. Mở rộng

- **Model khác**: thêm nhà cung cấp OpenAI-compatible vào chuỗi của gateway; hợp đồng hiểu câu hỏi không đổi.
- **Bản hiểu JEV-first**: cài `Understander` trả cùng lược đồ (JEV cho các trường đóng, LLM cho phần chưa chắc).
- **Warehouse khác**: catalog đọc từ Postgres + metadata; thêm chỉ số chuẩn vào `metrics.yml` để có đường 0 LLM.
- **Phương ngữ SQL khác**: sqlglot hỗ trợ; catalog cần bộ đọc cho warehouse đó.
