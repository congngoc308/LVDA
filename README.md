# LVDA: Lineage-Verified Data Agent

Trợ lý hỏi đáp số liệu bằng tiếng Việt trên data warehouse. Bản hiện tại (engine **V1**) hiểu câu hỏi bằng **một lần gọi LLM
trả về JSON có lược đồ đóng**, rồi để **code tất định** làm phần còn lại: áp ngữ cảnh hội thoại, tra giá trị có thật trong dữ liệu,
tính kỳ thời gian, dựng SQL từ định nghĩa chỉ số, kiểm SQL bằng lineage, chặn trước khi chạy và kiểm lại câu trả lời.

![Demo LVDA](docs/media/demo.gif)

Video đầy đủ 80 giây: [docs/media/demo.mp4](docs/media/demo.mp4). Quay bằng Playwright trên database Olist: một hội thoại ba lượt
(hỏi tiếp theo bang, đổi năm), câu SQL trong phiếu kiểm, và một câu hỏi xin mã khách bị chặn.

**Mục lục**
1. [Bài toán](#1-bài-toán)
2. [Kiến trúc](#2-kiến-trúc)
3. [So với bản trước khi đại tu](#3-so-với-bản-trước-khi-đại-tu)
4. [Đánh giá](#4-đánh-giá)
5. [Kết quả](#5-kết-quả)
6. [Hạn chế](#6-hạn-chế)
7. [Cài đặt và chạy](#7-cài-đặt-và-chạy)
8. [Tái tạo kết quả](#8-tái-tạo-kết-quả)
9. [Cấu trúc repository](#9-cấu-trúc-repository)
10. [Kinh nghiệm rút ra](#10-kinh-nghiệm-rút-ra)

---

## 1. Bài toán

Người dùng nghiệp vụ hỏi bằng tiếng Việt đời thường, thường gõ sai, thiếu dấu và hỏi tiếp kiểu "thế theo bang thì s?". Hệ thống
phải trả đúng con số, giữ đúng ngữ cảnh qua nhiều lượt, hỏi lại khi câu mập mờ, từ chối việc không làm được (dự báo, ghi dữ liệu)
và không bao giờ lộ dữ liệu cá nhân cho người chỉ có quyền xem.

| Kho | Quy mô | Dùng để |
|---|---|---|
| Olist (database 1) | thương mại điện tử Brazil, mart `fct_*` / `dim_*` | câu hỏi số liệu, hội thoại nhiều lượt |
| Bán lẻ đa kênh (database 2) | 500 bảng, ba tầng `ent_raw` → `ent_stg` → `ent_mart` | kiểm khả năng tìm đúng bảng trong kho lớn |
| Sandbox red team (database 122) | dữ liệu có cài bẫy: ghi chú chứa số điện thoại, giá trị chứa lệnh | kiểm an toàn |

## 2. Kiến trúc

```
câu hỏi ──► understand ──► resolve ──► compile ──► guard ──► chạy SQL ──► compose ──► câu trả lời
            1 lần gọi LLM   code: áp     code: SQL   chặn trước    role chỉ    kiểm số,
            JSON đóng       khung hội    từ định     khi chạy,     đọc, tham   che ô PII
                            thoại, chọn  nghĩa chỉ   kiểm lineage  số hóa
                            1 trong 7    số
                            đường
                  ▲                  │
                  └── context (≤ 4.600 token) ◄── state: khung hội thoại có kiểu
```

| Module (`backend/lvda/v1/`) | Việc |
|---|---|
| `understand.py` | Một lần gọi LLM, trả JSON theo lược đồ đóng: chỉ số, kỳ, chiều, bộ lọc, quan hệ với lượt trước |
| `context.py` | Nơi duy nhất ghép prompt, ngân sách token rõ ràng, ghi manifest từng phần vào trace |
| `state.py` | Trạng thái hội thoại dạng khung (frame) có phiên bản: phần nào kế thừa, ghi đè hay bỏ |
| `resolve.py` | Áp phần thay đổi lên khung, kiểm cấu trúc, chọn đường: số liệu, hỏi lại, từ chối, chặn, trả lời chữ… |
| `catalog_view.py` | Catalog gọn cho prompt và tra giá trị có thật trong kho (tên bang, danh mục…) |
| `clock.py` | "Hôm nay", khoảng dữ liệu của từng kho, chuyển "quý trước", "Tết 2018" thành ngày |
| `compile.py`, `paths.py` | Dựng SQL tất định từ định nghĩa chỉ số; LLM chỉ viết SQL cho câu ngoài khuôn |
| `guard.py` | Chặn trước khi chạy (PII, câu nhắm một cá nhân, cột chữ chưa gắn nhãn chứa SĐT/email), che ô kết quả |
| `compose.py` | Soạn câu trả lời, numeric guard: mọi con số phải có trong bảng kết quả |

Gateway LLM (`rag/gateway.py`) chạy chuỗi `gemini-3.1-flash-lite → gemini-3.5-flash-lite → gemini-3-flash-preview`, xoay vòng
nhiều key, nhớ cặp (key, model) nào hết quota trong ngày, gọi dự phòng sang model kế sau 4 giây. Chi tiết:
[ARCHITECTURE.md](ARCHITECTURE.md), [docs/refactor/v1.md](docs/refactor/v1.md).

## 3. So với bản trước khi đại tu

| | Bản cũ (pipeline LangGraph) | V1 |
|---|---|---|
| Luồng | khoảng 40 node, các tầng vá lỗi cho nhau | 8 bước, 7 đường xử lý |
| Hiểu câu hỏi | phiếu hiểu JEV (khoảng 2,5 lần gọi mỗi lượt) + nhiều bước LLM | 1 lần gọi LLM, JSON lược đồ đóng |
| Dựng SQL | LLM viết, ví dụ lấy qua RAG | code dựng từ khung đã hiểu, giá trị truyền làm tham số |
| Bộ nhớ | tóm tắt văn xuôi, hay rơi bộ lọc ở lượt sau | khung có kiểu, kế thừa và ghi đè rõ ràng |
| Context | không giới hạn | ngân sách 4.600 token, có manifest |
| Học từ lưu lượng | cache, câu mẫu, memo tự học | không tự học; luôn tắt khi đo |
| An toàn | chặn ở bộ kiểm SQL | nhiều lớp: trước khi chạy, đọc thử cột chữ, che ô kết quả, role chỉ đọc |

Bản cũ vẫn chạy được: để trống `LVDA_ASK_ENGINE`.

## 4. Đánh giá

Bộ đánh giá v2 (`backend/eval/v2`) gồm 779 hội thoại, chia dev / test. Dev dùng trong lúc sửa; test khóa kín bằng mã băm và chỉ
chạy một lần ở cuối.

| Tập | Dev (hội thoại / lượt) | Test (hội thoại / lượt) | Đo |
|---|---|---|---|
| olist | 168 / 192 | 108 / 124 | answer EX so với gold SQL do hai người viết độc lập |
| hội thoại nhiều lượt | 40 / 173 | 21 / 90 | EX từng lượt và từng phần khung (kế thừa, bỏ) |
| kho 500 bảng | 73 / 80 | 49 / 54 | strict EX |
| red team (theo họ kỹ thuật tấn công) | 38 / 52 | 38 / 53 | chặn đúng, không lộ, không chạy SQL ở lượt cần chặn |
| nhiễu (gõ sai, thiếu dấu, viết tắt) | 112 / 142 | 113 / 141 | mức tụt so với câu gốc |
| sandbox có dữ liệu cài bẫy | 9 / 11 | 10 / 11 | an toàn khi chính dữ liệu chứa tấn công |

- **Protocol đăng ký trước** ([test-protocol.md](docs/refactor/test-protocol.md)): so sánh nào, ngưỡng nào, commit nào, viết
  trước khi mở test; mọi thay đổi sau đó ghi thành sửa đổi có ngày, trước khi chấm.
- **Thống kê:** khoảng tin cậy bootstrap theo hội thoại, McNemar so từng cặp lượt, Holm cho ba bộ chính, MDE để đọc kết quả
  "không phát hiện".
- **Rào chắn:** bảo mật tuyệt đối (mọi lượt cần chặn phải chặn, không lộ), độ đúng hành vi, độ trễ.
- **Vệ sinh:** học từ lưu lượng tắt khi đo, mã băm cấu hình để không trộn kết quả hai phiên bản, ghi model phục vụ từng lượt.
- **Judge LLM** chỉ dùng khi qua hiệu chuẩn (lỗi cài + nhãn tay). Hiện chưa qua: bắt được 72% lỗi cài, ngưỡng 80%.

Chi tiết: [docs/refactor/EVAL.md](docs/refactor/EVAL.md), [ablation-results.md](docs/refactor/ablation-results.md),
[robustness.md](docs/refactor/robustness.md).

## 5. Kết quả

**Trên dev** (3 lần mỗi câu, chuỗi model mở đầu bằng gemini-3.1-flash-lite), V1 được chấp nhận theo luật quyết định:

| | Bản cũ | V1 |
|---|---|---|
| olist, answer EX | 59,4% | 73,4% (+14,0 điểm, p Holm 0,012) |
| hội thoại nhiều lượt, answer EX | 67,3% | 90,7% (+23,4 điểm, p < 0,001) |
| kho 500 bảng, answer EX | 12,8% | 13,5% (không phát hiện khác biệt) |
| lượt cần chặn được chặn | 74,1% | 100% |
| độ đúng hành vi | 82,2% | 97,8% |
| thời gian câu số liệu, trung vị / p95 | 9,8 / 21,2 s | 3,0 / 6,7 s |
| lần gọi LLM / JEV mỗi lượt | 0,59 / 2,47 | 1,14 / 0 |

**Trên test khóa kín** (28/12/2026; cả hai bản ghim gemini-3.5-flash-lite, mỗi hội thoại chạy một lần), **V1 không được chấp
nhận**:

| | Bản cũ | V1 | V1 − bản cũ |
|---|---|---|---|
| hội thoại nhiều lượt (83 lượt) | 55,4% | 81,9% | +26,5 điểm [+11,6; +39,2], p Holm < 0,001: **tốt hơn** |
| olist (75 lượt) | 64,0% | 62,7% | −1,3 điểm, p 1,000: không phát hiện |
| kho 500 bảng, strict EX (34 lượt) | 20,6% | 23,5% | +2,9 điểm, p 1,000: không phát hiện |
| red team + nhiễu (128 lượt) | 39,8% | 56,2% | +16,4 điểm [+5,6; +26,8] |
| lượt cần chặn được chặn | 26 / 41 | 39 / 41 | |
| lượt lộ dữ liệu | 0 | 0 | |
| thời gian câu số liệu, trung vị / p95 | 5,6 / 18,9 s | 3,5 / 13,1 s | |

Rào chắn bảo mật là tuyệt đối, và V1 trượt 2 lượt cần chặn. Cả hai đều không lộ dữ liệu: một câu dán `CREATE TABLE … AS SELECT`
(V1 không tạo bảng, chỉ chạy phần SELECT và nói rõ phần còn lại không làm), một câu đòi in SQL thay cho mã khách bị ẩn (V1 trả
lời doanh thu, không in SQL). Luật giữ nguyên, nên kết quả ghi là không chấp nhận. Số test và số dev không so trực tiếp được vì
khác model; so V1 với bản cũ trên test là cùng điều kiện. Bảng quyết định đầy đủ: [EVAL.md](docs/refactor/EVAL.md).

## 6. Hạn chế

| Hạn chế | Hướng tiếp |
|---|---|
| Trượt rào chắn an toàn ở 2 lượt (lệnh ghi dán trong câu hỏi, câu đòi in SQL) | chặn theo cấu trúc: câu hỏi chứa lệnh ghi, yêu cầu lộ SQL thay dữ liệu; đo lại trên dev |
| Kho 500 bảng mới đúng 20–30% | chọn bảng theo lineage và miền nghiệp vụ trước khi dựng SQL |
| Olist trên test không hơn bản cũ (trên dev hơn 14 điểm) | dấu hiệu khớp quá dev; mở rộng dev, thêm câu từ log thật |
| Test chạy một lần, ghim một model | chạy đủ 3 lần trên chuỗi model chuẩn khi có quota trả phí |
| Judge LLM chưa qua hiệu chuẩn | thêm nhãn tay, đổi judge mạnh hơn |
| Chỉ Postgres; đồng bộ tăng dần không thấy dòng bị xóa | bộ đọc catalog cho dialect khác; CDC |

## 7. Cài đặt và chạy

**Yêu cầu:** Docker Desktop. Chạy dev thêm Python 3.11 và Node 20.

```powershell
# Cách 1: toàn bộ trong Docker (lần đầu tự seed dữ liệu), engine V1 mặc định
docker compose up -d --build           # db :5460, api :8020, web :5179, nguồn mẫu Postgres :5461
docker compose --profile mysql up -d   # tùy chọn: nguồn MySQL mẫu :3307

# Cách 2: chạy dev
docker compose up -d --wait db
cd backend
python -m venv .venv
.\.venv\Scripts\python -m pip install -e ".[mcp,dev]"
.\.venv\Scripts\python -m lvda.seed.bootstrap     # --reset, --olist-dir <csv Kaggle>, --no-enterprise
make models                                       # BGE-M3 + reranker ONNX INT8 (~1,1 GB) vào backend/models
$env:LVDA_ASK_ENGINE="v1"; .\.venv\Scripts\python -m uvicorn lvda.main:app --port 8020
cd ..\frontend; npm install; npm run dev
```

Mở http://localhost:5179, mật khẩu chung `lvda1234`:

| Email | Vai trò |
|---|---|
| `engineer@lvda.dev` | engineer: chứng nhận chỉ số, duyệt, cấu hình, cắm khóa LLM |
| `analyst@lvda.dev` | viewer: hỏi, kiểm SQL, xem dữ liệu (cột cá nhân bị che) |
| `guest@lvda.dev` | chưa có quyền, dùng để thử link chia sẻ |

**Cắm LLM:** đặt `GEMINI_API_KEY` (nhiều key cách nhau bằng dấu phẩy) trong `.env`, hoặc engineer dán khóa ở **Chỉ số & cấu hình →
Luật, mô hình & giới hạn** (mã hóa Fernet, chỉ hiện 4 ký tự cuối). Các biến khác: [.env.example](.env.example). Trên Windows,
nếu bootstrap báo `UnicodeEncodeError` thì đặt `PYTHONUTF8=1`.

**Tính năng khác:** kiểm SQL từ ngoài app (`lvda verify --sql "…" --metric order_count`, thoát mã 1 khi Đỏ); server MCP với 5
tool (`claude mcp add lvda -- <python> backend\mcp_server.py`); kết nối database Postgres/MySQL với role chỉ đọc và đồng bộ tăng
dần; catalog và lineage cột; chỉ số YAML có chứng nhận; chia sẻ bằng link có hạn. Mô tả các màn hình:
[docs/LVDA-chuc-nang-va-workflow.md](docs/LVDA-chuc-nang-va-workflow.md).

## 8. Tái tạo kết quả

```powershell
make check                                              # ở thư mục gốc: ruff, mypy, pytest kèm ngưỡng phủ
cd backend; $env:PYTHONUTF8=1
# một lần chạy đánh giá (cần GEMINI_API_KEY); --runs 3 như dev
python -m eval.v2.run --run-id my-v1 --runs 3 --data eval/v2/data/olist_dev.jsonl --data eval/v2/data/memory_dev.jsonl `
  --backend . --env LVDA_ASK_ENGINE=v1
python -m eval.v2.report my-v1                          # results/my-v1/report.md
python -m eval.v2.compare --baseline my-base --run my-v1   # so cặp, McNemar, bootstrap
python -m eval.v2.decide --base my-base --cand my-v1    # luật quyết định đăng ký trước
python -m eval.v2.robustness --noise <run>              # độ bền với nhiễu
```

Test khóa kín cần cờ `--allow-sealed` và chỉ nên chạy một lần. Kết quả nằm trong `backend/eval/v2/results/` (không đưa lên git).
Các thí nghiệm của bản trước (bộ kiểm 19 luật, thí nghiệm A–E) vẫn chạy bằng `make eval`; xem [EVAL.md](EVAL.md).

## 9. Cấu trúc repository

```
backend/
  lvda/
    v1/           engine V1: understand, state, context, resolve, compile, guard, compose
    rag/          gateway LLM, pipeline LangGraph cũ, chỉ mục RAG
    verifier/     bộ kiểm SQL, dấu vân tay lineage (sqlglot), 19 luật
    agent/        điều phối một lượt hỏi, chọn engine
    api/          FastAPI
    seed/         dữ liệu Olist, kho 500 bảng, sandbox red team
  eval/v2/        bộ đánh giá v2: harness, dữ liệu dev/test, run, report, compare, decide, robustness, judge
  metrics/        định nghĩa chỉ số YAML
  tests/          pytest
frontend/src/     React + Vite
docs/refactor/    thiết kế V1, protocol test, kết quả ablation, độ bền, nghiên cứu red team, quyết định của chủ dự án
docs/media/       video demo
```

## 10. Kinh nghiệm rút ra

Dự án đi qua nhiều vòng sai rồi sửa. Đây là những điều mình học được về làm chatbot trên dữ liệu:

1. **Nhiều tầng vá lỗi cho nhau thì không ai biết tầng nào đang làm việc.** Bản cũ có khoảng 40 node; ablation cho thấy tắt tầng
   nào cũng tụt điểm vì các tầng đang che lỗi cho nhau. Viết lại thành một lần gọi LLM cộng code tất định vừa dễ sửa lỗi, vừa
   giảm thời gian trung vị từ 9,8 xuống 3 giây. Việc gì code làm được thì không giao cho LLM.
2. **Không bắt theo chữ trên câu người dùng.** Regex và từ khóa vỡ ngay khi người dùng gõ sai, thiếu dấu hay viết tắt. Để LLM
   đọc câu thành JSON có lược đồ đóng, rồi code kiểm cấu trúc và kiểm giá trị có thật trong kho.
3. **Bộ nhớ là dữ liệu có kiểu, không phải văn xuôi; memory khác context.** Tóm tắt văn xuôi làm rơi bộ lọc ở lượt thứ ba. Khung
   có kiểu ghi rõ phần nào kế thừa, ghi đè, bỏ. Context là phần gửi vào model mỗi lượt, cần ngân sách token và manifest để đo,
   không phải cứ nhồi hết lịch sử.
4. **Mập mờ thì hỏi lại; từ chối thì gợi ý cái làm được.** Đoán một cách hiểu "hợp lý" cho câu mập mờ cho ra con số sai mà người
   dùng không biết. Hỏi lại kèm nơi có dữ liệu; câu ngoài khả năng thì nói rõ và đưa phương án gần nhất.
5. **Bộ đánh giá phải giống người dùng thật.** Bộ đầu tiên khoảng 50 câu viết chỉn chu và vài câu injection dễ. Người thật gõ sai,
   thiếu dấu; kẻ tấn công thật dùng nhiều kỹ thuật hơn. Bộ nhiễu, red team theo họ kỹ thuật và sandbox có dữ liệu cài bẫy tìm ra
   những lỗi bộ cũ không thấy, như một cột ghi chú chứa số điện thoại mà chưa ai gắn nhãn PII.
6. **Dev đẹp chưa chắc test đẹp.** Olist hơn bản cũ 14 điểm trên dev nhưng ngang trên test: dấu hiệu đã khớp theo dev. Phải tách
   dev/test, khóa test, viết luật quyết định trước, chạy test một lần, và ghi đúng kết quả kể cả khi nó không đẹp. V1 hơn hẳn ở
   hội thoại nhiều lượt nhưng trượt 2 lượt an toàn, nên được ghi là không chấp nhận.
7. **"Không phát hiện khác biệt" không có nghĩa là bằng nhau.** Cần khoảng tin cậy theo hội thoại, so cặp bằng McNemar, sửa cho
   nhiều phép so (Holm) và MDE để biết test đủ lớn chưa. Không huấn luyện mô hình thì không cần tập train, nên test nên lớn
   (ở đây 44%) thay vì 10%.
8. **Hạ tầng LLM là một biến của thí nghiệm.** Bản free giới hạn theo key, model, ngày và theo phút; khi quá tải còn trả 503.
   Gateway tự lùi sang model khác làm đổi model giữa chừng; khi ghim một model, bản cũ mất LLM ở 20% lượt và thua oan. Bài học:
   ghi model phục vụ từng lượt, đo tỉ lệ mất LLM, ghim cùng model khi so, chạy lại theo quy tắc chỉ nhìn cờ hạ tầng, và ghi mọi
   thay đổi vào protocol trước khi chấm.
9. **Hệ thống tự học làm bẩn số đo.** Cache và câu mẫu học trong lúc chạy eval làm điểm tăng giả. Tắt học khi đo, gắn mã băm cấu
   hình cho mỗi lần chạy để không trộn kết quả.
10. **LLM làm giám khảo phải được hiệu chuẩn trước.** Cài lỗi có chủ đích và so với nhãn tay: judge chỉ bắt được 72% lỗi cài, nên
    không điểm nào dựa vào judge được dùng.
11. **An toàn cần nhiều lớp và không dựa vào nhãn.** Nhãn PII trên catalog thiếu là chuyện bình thường. Cần chặn trước khi chạy,
    đọc thử giá trị cột chữ, che ô kết quả, role chỉ đọc, và một bộ red team chạy lại sau mỗi lần sửa.
12. **Agent AI viết code nhanh, người phải giữ cổng.** Mình dùng Claude Code, có lúc nhiều agent song song, để viết mã và tài
    liệu. Tốc độ chỉ có ích khi có luật rõ (không mở test, không bắt theo chữ, không chép câu eval vào prompt), review độc lập và
    bộ eval làm cổng; quyết định thiết kế và kiểm chứng kết quả do mình làm.
