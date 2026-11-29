# LVDA: thiết kế, chức năng và luồng xử lý

Tài liệu đọc hiểu dự án LVDA (Lineage-Verified Data Agent), bản MVP. Cập nhật 05/11/2026.

Gồm ba phần:
1. **Thiết kế hệ thống:** các thành phần, dữ liệu nằm ở đâu, vì sao thiết kế như vậy.
2. **Chức năng chính:** danh sách, ai dùng, phần nào thật, phần nào mô phỏng.
3. **Sơ đồ luồng:** mỗi chức năng một sơ đồ kèm các bước.

> Sơ đồ viết bằng Mermaid. GitHub hiển thị trực tiếp; trong VS Code cần extension "Markdown Preview Mermaid Support".

---

## 1. Thiết kế hệ thống

### 1.1. LVDA giải bài toán gì

Text-to-SQL thường sai theo kiểu **vẫn chạy được**: chọn nhầm cột đo, thiếu bộ lọc nghiệp vụ, join làm nhân dòng, đếm
sai khóa. Người hỏi nhận một con số trông hợp lý mà không biết nó sai.

LVDA đặt một **bộ kiểm tất định** giữa chỗ viết SQL và chỗ chạy SQL. Bộ kiểm rút **dấu vân tay lineage** của câu SQL
(cột đo, bộ lọc, join, cột thời gian, độ chi tiết) rồi so với **định nghĩa chỉ số đã chứng nhận** (YAML). Kết luận:

| Nhãn | Nghĩa | Hệ thống làm gì |
|---|---|---|
| Xanh | Khớp định nghĩa chuẩn | Chạy, đối chiếu với SQL chuẩn, hiển thị |
| Vàng | Có thể đúng nhưng cần xem lại (chưa có chỉ số chuẩn, lệch đối chiếu) | Hiển thị, gửi vào hàng đợi duyệt |
| Đỏ | Sai (sai cột đo, thiếu bộ lọc, join nhân dòng…) | Tự sửa tối đa 2 vòng; vẫn Đỏ thì không chạy, giữ lại chờ duyệt |

### 1.2. Kiến trúc tổng thể

```mermaid
flowchart TB
  subgraph Clients["Nơi gửi câu hỏi / SQL"]
    B["Trình duyệt<br/>React + Vite"]
    M["Claude Code, Cursor<br/>(MCP)"]
    C["CLI<br/>lvda verify"]
  end

  subgraph API["Backend FastAPI (lvda)"]
    SEC["security<br/>JWT, quyền theo database, nhật ký"]
    AG["agent<br/>nlu → retrieval → pipeline → answer"]
    LLM["llm<br/>model mô phỏng / client OpenAI"]
    VER["verifier<br/>guard + fingerprint + 12 luật"]
    MET["metrics<br/>YAML, phiên bản, chứng nhận"]
    CAT["catalog + explorer<br/>lineage cột, tìm kiếm"]
    DASH["dashboard<br/>card hệ thống, card theo tham số"]
    EVAL["evaluation<br/>benchmark, báo cáo"]
    SRC["sources<br/>kết nối + đồng bộ tăng dần"]
  end

  subgraph PG["Postgres 16 của LVDA"]
    RAW["raw + mart<br/>(Olist)"]
    ENT["ent_*<br/>(kho 500 bảng)"]
    COPY["src_&lt;id&gt;<br/>(bản sao nguồn ngoài)"]
    APP["app<br/>user, chỉ số, lượt hỏi, nhật ký…"]
  end

  EXT[("Postgres / MySQL<br/>của khách (role chỉ đọc)")]

  B -->|/api| SEC
  M --> VER
  M --> MET
  C --> VER
  SEC --> AG
  AG --> LLM
  AG --> VER
  VER --> MET
  VER --> CAT
  AG -->|lvda_reader, 10 s| RAW
  AG --> APP
  DASH --> VER
  CAT --> RAW
  CAT --> ENT
  CAT --> COPY
  SRC -->|đọc| EXT
  SRC -->|COPY / upsert| COPY
  EVAL --> VER
  EVAL --> AG
```

### 1.3. Các thành phần

| Thành phần | File chính | Vai trò | Thật hay mô phỏng |
|---|---|---|---|
| Web | `frontend/src` | App (Hỏi & kiểm, Dữ liệu, Đánh giá, Chia sẻ, Nguồn) và trang giới thiệu `/gioi-thieu` | Thật |
| API | `lvda/main.py`, `lvda/api/*` | REST cho web; xác thực, phân quyền | Thật |
| Hiểu câu hỏi | `agent/nlu.py` | Tìm chỉ số, thời gian, chiều chia, top N; từ chối câu ngoài phạm vi | **Mô phỏng** (dựa luật) |
| Tìm ngữ cảnh | `agent/retrieval.py` | BM25 trên bảng, cột, chỉ số, truy vấn mẫu | Thật |
| Viết và sửa SQL | `llm.py`, `agent/mock_llm.py` | Model viết SQL, nhận phát hiện để sửa | **Mô phỏng** (cố ý mắc lỗi) |
| Bộ kiểm | `verifier/guard.py`, `fingerprint.py`, `rules.py` | Chặn lệnh nguy hiểm, rút dấu vân tay, 12 luật V01–V12 + 6 ghi chú | Thật |
| Soạn câu trả lời | `agent/answer.py` | Viết câu tiếng Việt; chặn con số không có trong kết quả | Mô phỏng (phần viết), thật (phần chặn số) |
| Điều phối | `agent/pipeline.py` | Chạy 9 bước của một câu hỏi | Thật |
| Chỉ số | `metrics.py` | Lưu YAML, phiên bản, chứng nhận, xuất, nhập MetricFlow | Thật |
| Catalog | `catalog.py`, `explorer.py` | Parse view thành lineage cột, tìm kiếm, độ tin cậy, ảnh hưởng | Thật |
| Dashboard | `dashboard.py` | Card hệ thống, card lưu tham số, agent dựng card | Thật (phần lập kế hoạch card là mô phỏng) |
| Nguồn ngoài | `sources.py` | Kết nối role chỉ đọc, đồng bộ tăng dần, lịch chạy | Thật |
| Đánh giá | `evaluation.py`, `benchmark.py` | Tập lỗi, LLM chấm, agent theo cấu hình, báo cáo | Thật (bộ kiểm), mô phỏng (LLM chấm, agent) |
| Bảo mật | `security.py` | JWT, vai trò theo database, che PII, nhật ký | Thật |
| MCP, CLI | `mcp_server.py`, `cli.py` | Cho agent khác và CI gọi bộ kiểm | Thật |

### 1.4. Dữ liệu nằm ở đâu

| Schema | Nội dung |
|---|---|
| `raw` | 9 bảng theo lược đồ Olist (dữ liệu tổng hợp, hoặc nạp CSV Kaggle thật bằng `--olist-dir`) |
| `mart` | View `stg_*` → `fct_*` / `dim_*`; agent hỏi trên lớp này |
| `ent_raw`, `ent_stg`, `ent_mart` | Kho "Bán lẻ đa kênh" 500 bảng, tổng hợp, chỉ để thử catalog |
| `src_<id>` | Bản sao của từng nguồn ngoài đã kết nối |
| `app` | Người dùng, thành viên, link, nhật ký, chỉ số, lượt hỏi, các lần thử, đánh giá, snapshot catalog, dashboard, nguồn, lịch sử đồng bộ |

Role `lvda_reader`: chỉ SELECT trên các schema kho, giới hạn 10 giây mỗi câu, giao dịch chỉ đọc. Mọi SQL của agent và
người dùng chạy bằng role này.

### 1.5. Các quyết định thiết kế chính

| Quyết định | Lý do |
|---|---|
| Kiểm bằng luật tất định, không nhờ LLM chấm | Khoảng 12 ms, không tốn token, cùng câu SQL luôn cùng kết luận, giải thích được từng lỗi |
| Câu Đỏ sau 2 vòng sửa không bao giờ được chạy | Con số sai không được hiện như câu trả lời chính thức |
| Đối chiếu câu Xanh với SQL chuẩn | Bắt cả trường hợp qua được luật nhưng vẫn lệch số |
| Card dashboard lưu tham số, không lưu SQL | Card không thể trôi khỏi định nghĩa đã chứng nhận; chỉ số cũ hiện cảnh báo |
| Vai trò theo từng database; link mời có hạn, không cấp quyền chứng nhận | Chia sẻ nhanh mà không leo thang quyền |
| Che cột PII ở tầng API cho viewer | Bảo vệ cả khi người dùng tự viết SQL |
| Nguồn ngoài vào bằng đồng bộ tăng dần theo cột cursor | Chỉ cần role SELECT; agent và bộ kiểm chỉ phải hiểu một dialect Postgres |
| Chuỗi kết nối mã hóa Fernet, role có quyền ghi bị từ chối | Lộ metadata không lộ mật khẩu nguồn; LVDA không thể sửa nguồn |
| Model mô phỏng đặt sau đúng giao diện của model thật | Mọi đường LLM (thử lại, cache, chi phí) được chạy thử mà không cần API key |

---

## 2. Chức năng chính

| # | Chức năng | Ai dùng | Ở đâu | Thật hay mô phỏng |
|---|---|---|---|---|
| F1 | Đăng nhập, đăng ký, chọn database | Mọi người | `/login`, thanh trên cùng | Thật |
| F2 | Hỏi số liệu bằng tiếng Việt | Engineer, viewer | Hỏi & kiểm | Hiểu câu hỏi, viết/sửa SQL, viết câu trả lời: mô phỏng. Còn lại thật |
| F3 | Kiểm một câu SQL có sẵn | Engineer, viewer | Hỏi & kiểm (dán SQL) | Thật |
| F4 | Câu hỏi chưa có chỉ số chuẩn | Engineer, viewer | Hỏi & kiểm | Viết SQL mô phỏng; giới hạn Vàng và gửi duyệt thật |
| F5 | Phản hồi trên câu trả lời (CSV, báo sai) | Engineer, viewer | Cuối thẻ trả lời | Thật |
| F6 | Quản lý chỉ số đã chứng nhận | Engineer (viewer chỉ xem) | Chỉ số & cấu hình | Thật |
| F7 | Cấu hình luật, model, giới hạn | Engineer | Chỉ số & cấu hình | Thật (model hiện chỉ có bản mô phỏng) |
| F8 | Hàng đợi duyệt | Engineer | Đánh giá → Cần bạn xử lý | Thật |
| F9 | Dashboard Đánh giá và card riêng | Engineer | Đánh giá | Thật (agent lập kế hoạch card: mô phỏng) |
| F10 | Báo cáo đánh giá, `make eval` | Engineer, người phát triển | Đánh giá → Báo cáo chi tiết | Bộ kiểm thật; LLM chấm và agent mô phỏng |
| F11 | Catalog và lineage | Engineer, viewer | Dữ liệu | Thật (mô tả do AI viết nháp: mô phỏng) |
| F12 | Kết nối database và đồng bộ tăng dần | Engineer | Nguồn dữ liệu `/sources` | Thật (MySQL chưa có test tự động) |
| F13 | Thành viên, link chia sẻ, nhật ký | Engineer | Chia sẻ & nhật ký | Thật |
| F14 | Kiểm SQL bằng CLI | Người phát triển, CI | `lvda verify` | Thật |
| F15 | Bộ kiểm cho agent khác qua MCP | Claude Code, Cursor | `mcp_server.py` | Thật |
| F16 | Trang giới thiệu | Khách | `/gioi-thieu` | Trang tĩnh |

**Vai trò:**

| Vai trò | Thấy và làm được |
|---|---|
| Engineer | Mọi thứ: hỏi, dữ liệu, đánh giá, chia sẻ, chứng nhận chỉ số, cấu hình, nguồn dữ liệu |
| Viewer (analyst) | Hỏi & kiểm, Dữ liệu, xem chỉ số; cột PII bị che |
| Tài khoản mới / guest | Chưa vào được database nào cho tới khi được mời hoặc mở link chia sẻ |

Tài khoản mẫu: `engineer@lvda.dev`, `analyst@lvda.dev`, `guest@lvda.dev`, mật khẩu chung `lvda1234`.

---

## 3. Sơ đồ luồng

### 3.0. Bản đồ màn hình

```mermaid
flowchart TD
  L["/gioi-thieu<br/>Trang giới thiệu"] -->|Mở app| LG["/login<br/>Đăng nhập / Đăng ký"]
  LG -->|logo| L
  J["/join/&lt;token&gt;<br/>Link mời"] --> LG
  LG --> CHK{"Có quyền ở<br/>database nào?"}
  CHK -->|Không| NA["Màn chưa có quyền"]
  CHK -->|Có| ASK["/ Hỏi & kiểm"]
  ASK --- CFG["Chỉ số & cấu hình<br/>(panel)"]
  ASK --- DATA["/data Dữ liệu"]
  ASK --- EV["/eval Đánh giá<br/>(engineer)"]
  ASK --- SH["/share Chia sẻ & nhật ký<br/>(engineer)"]
  ASK --- DB["Chọn database"]
  DB --> SRC["/sources Nguồn dữ liệu"]
  SRC --> CON["/sources/connect<br/>Kết nối database"]
  EV --> RQ["Hàng đợi duyệt"]
  EV --> RP["Báo cáo chi tiết"]
```

### F1. Đăng nhập, đăng ký, chọn database

```mermaid
flowchart TD
  A["Mở /login"] --> B{"Có tài khoản?"}
  B -->|Có| C["Nhập email + mật khẩu"]
  B -->|Chưa| D["Đăng ký"]
  D --> E["Tài khoản mới, chưa có quyền"]
  C --> F["API cấp JWT"]
  F --> G{"Là thành viên<br/>database nào?"}
  G -->|Không| H["Màn chưa có quyền<br/>chờ được mời"]
  G -->|Có| I["Vào Hỏi & kiểm<br/>tab theo vai trò"]
  I --> K["Bấm tên database<br/>→ đổi database"]
```

1. Đăng nhập bằng email và mật khẩu, hoặc tự đăng ký.
2. Tài khoản mới chưa có quyền ở database nào cho tới khi được mời (F13).
3. Vai trò gán theo từng database; tab hiện theo vai trò. Đổi database bằng nút trên thanh trên cùng.

### F2. Hỏi số liệu bằng tiếng Việt

```mermaid
flowchart TD
  Q["Người dùng gõ câu hỏi"] --> N["1. Hiểu câu hỏi<br/>chỉ số, thời gian, chiều chia"]
  N --> S{"Trong phạm vi kho?"}
  S -->|Không| R0["Từ chối, nói lý do"]
  S -->|Có, khớp chỉ số| RT["2. Tìm ngữ cảnh<br/>chỉ số + truy vấn mẫu"]
  S -->|Không khớp chỉ số| F4["Sang luồng F4"]
  RT --> W["3. LLM viết SQL"]
  W --> V["4. Bộ kiểm<br/>12 luật, ~12 ms"]
  V -->|Đỏ| FX{"Đã sửa<br/>2 vòng?"}
  FX -->|Chưa| FIX["5. Gửi phát hiện cho LLM<br/>viết lại SQL"]
  FIX --> V
  FX -->|Rồi| HOLD["Không chạy<br/>giữ lại, vào hàng đợi duyệt"]
  V -->|Xanh / Vàng| EX["6. Chạy bằng lvda_reader<br/>giới hạn 10 s"]
  EX --> RC["7. Đối chiếu với SQL chuẩn"]
  RC -->|Lệch > 0,5%| WARN["Cảnh báo + tạo mục duyệt"]
  RC --> CP["8. Soạn câu trả lời tiếng Việt<br/>chặn số không có trong kết quả"]
  WARN --> CP
  CP --> SV["9. Lưu lượt hỏi, các lần thử,<br/>trace, request_id"]
  HOLD --> SV
  SV --> UI["Thẻ trả lời: con số, nhãn,<br/>giả định, phiếu kiểm"]
```

**Phía người dùng**
1. Chọn câu hỏi mẫu hoặc tự gõ. Trước khi gửi, ô nhập hiện câu hỏi được hiểu thế nào và gợi ý chỉ số khác nếu mơ hồ.
2. Enter để gửi.
3. Đọc thẻ trả lời: con số, nhãn, chỉ số và phiên bản (`gmv · v1`), kết quả đối chiếu, giả định.
4. Mở **Phiếu kiểm**: chuỗi các lần thử (Lần 0 · LLM viết · Đỏ → Lần 1 · Tự sửa · Xanh) và bốn tab Lineage, Phát hiện,
   SQL, Trace.
5. Hỏi tiếp hoặc bấm Phiên mới.

**Mô phỏng:** bước 1, 3, 5 (viết lại SQL), 8 (phần viết câu). **Thật:** bước 2, 4, 6, 7, 9 và phần chặn số ở bước 8.

### F3. Kiểm một câu SQL có sẵn

```mermaid
flowchart TD
  A["Dán SQL vào ô nhập"] --> B{"Bắt đầu bằng<br/>SELECT / WITH?"}
  B -->|Không| Q["Xử lý như câu hỏi (F2)"]
  B -->|Có| C["Chế độ kiểm SQL<br/>Ctrl+Enter"]
  C --> G["Guard: một lệnh SELECT/WITH,<br/>không hàm hay schema bị cấm"]
  G -->|Bị chặn| X["Báo bị chặn"]
  G --> FP["Rút dấu vân tay lineage"]
  FP --> M["Đoán chỉ số mà câu SQL định tính"]
  M --> R["Chạy 12 luật"]
  R -->|Đỏ| RD["Phiếu kiểm Đỏ, không chạy<br/>dặn chưa dùng con số"]
  R -->|Xanh / Vàng| OK["Chạy, hiện kết quả + phiếu kiểm"]
```

Không có bước LLM nào: toàn bộ là thật.

### F4. Câu hỏi chưa có chỉ số chuẩn

```mermaid
flowchart TD
  A["Câu hỏi không khớp chỉ số<br/>vd: người bán ở SP có trên 10 đơn"] --> B["LLM viết SQL riêng"]
  B --> C["Bộ kiểm chỉ áp luật chung<br/>(không có định nghĩa để so)"]
  C --> D["Kết luận tối đa Vàng"]
  D --> E["Chạy, trả lời kèm giả định<br/>'chưa có định nghĩa chuẩn'"]
  E --> F["Tự vào hàng đợi duyệt (F8)"]
  F --> G["Engineer duyệt → thành truy vấn mẫu"]
```

### F5. Phản hồi trên câu trả lời

```mermaid
flowchart LR
  A["Thẻ trả lời"] --> B["Hỏi tiếp"]
  A --> C["Tải CSV"]
  A --> D["Đánh dấu đúng"]
  A --> E["Đánh dấu sai"]
  E --> F["Vào hàng đợi duyệt"]
  E --> G["Tính vào card<br/>'Người dùng báo sai'"]
```

### F6. Quản lý chỉ số đã chứng nhận

```mermaid
stateDiagram-v2
  [*] --> Nhap: Thêm bằng form / nhập MetricFlow
  Nhap --> DaChungNhan: Engineer chứng nhận (ghi người ký, ngày)
  DaChungNhan --> Nhap: Sửa → tạo phiên bản mới
  DaChungNhan --> CanChungNhanLai: Lineage đổi sau khi nạp lại warehouse
  CanChungNhanLai --> DaChungNhan: Chứng nhận lại
  DaChungNhan --> NgungDung: Ngừng dùng
  NgungDung --> [*]
```

1. Mở **Chỉ số & cấu hình**; chọn chỉ số để xem YAML, lineage, SQL chuẩn, dấu vân tay.
2. Engineer thêm, sửa (mỗi lần sửa ra phiên bản mới), chứng nhận, ngừng dùng, so phiên bản, xuất YAML.
3. Chỉ chỉ số **đã chứng nhận** được agent chọn và được dựng thành card. Viewer chỉ xem.

### F7. Cấu hình luật, model, giới hạn

```mermaid
flowchart LR
  A["Chỉ số & cấu hình"] --> B["Tab Luật, model<br/>& truy vấn mẫu"]
  B --> C["Bật/tắt, đổi mức từng luật"]
  B --> D["Chọn model<br/>(mock-small / mock-large)"]
  B --> E["Đặt giới hạn"]
  B --> F["Xem truy vấn mẫu"]
  C & D & E --> G["Ghi nhật ký"]
  G --> H["Áp dụng cho lượt hỏi sau"]
```

### F8. Hàng đợi duyệt

```mermaid
flowchart TD
  IN1["Câu Vàng"] --> Q
  IN2["Câu Đỏ bị giữ"] --> Q
  IN3["Lệch đối chiếu"] --> Q
  IN4["Người dùng báo sai"] --> Q
  Q["Hàng đợi duyệt<br/>(Đánh giá → Cần bạn xử lý)"] --> D{"Engineer chọn"}
  D -->|Duyệt| A["Lưu thành truy vấn đã xác minh<br/>agent dùng làm ví dụ"]
  D -->|Sửa rồi duyệt| S["Sửa SQL → bộ kiểm chạy lại"] --> A
  D -->|Từ chối| R["Bắt buộc ghi lý do"]
```

Câu Đỏ bị giữ không duyệt trực tiếp được; phải sửa để qua bộ kiểm. Ô tra cứu `request_id` ở đầu trang mở trace của
một câu hỏi bất kỳ.

### F9. Dashboard Đánh giá và card riêng

```mermaid
flowchart TD
  A["Đánh giá"] --> B["8 card hệ thống<br/>chỉ kéo, đổi cỡ, gập"]
  A --> C["Sửa dashboard"]
  C --> D["Agent hỏi ≤ 3 câu<br/>mục tiêu, người xem, tần suất"]
  D --> E["Agent lập kế hoạch,<br/>hiện từng bước"]
  E --> F{"Mỗi card<br/>qua bộ kiểm?"}
  F -->|Không| G["Bỏ, ghi lý do"]
  F -->|Có| H["Vào khay"]
  H --> I["Kéo vào bảng / Thêm<br/>chọn biểu đồ, màu, so cùng kỳ"]
  I --> J{"Lưu?"}
  J -->|Hủy / Ctrl+Z| C
  J -->|Lưu| K["Lưu tham số card<br/>(không lưu SQL)"]
  K --> L["Mỗi lần mở: dựng SQL chuẩn<br/>→ bộ kiểm → hiện nhãn"]
```

8 card hệ thống: Cần bạn xử lý, Phán quyết 30 ngày, Chỉ số vận hành, Xu hướng theo ngày, Từ câu hỏi tới con số, Lỗi
agent hay mắc, Chỉ số × phán quyết, Độ tin cậy của bộ kiểm định.

### F10. Báo cáo đánh giá

```mermaid
flowchart LR
  A["make eval"] --> B["Sinh tập lỗi<br/>60 lỗi gài + 82 bản nháp agent"]
  B --> C["Bộ kiểm<br/>142/142 bắt, 0/60 báo nhầm"]
  B --> D["LLM chấm 3 lần<br/>(mô phỏng)"]
  A --> E["Agent trên 116 câu hỏi<br/>cấu hình A–D (mô phỏng)"]
  C & D & E --> F["backend/eval/results/*.md|json<br/>+ EVAL.md"]
  F --> G["Đánh giá → Báo cáo chi tiết"]
```

Cấu hình A chỉ có schema; B thêm chỉ số và truy vấn mẫu; C thêm nhãn bộ kiểm; D thêm tự sửa. Tập lỗi do dự án tự sinh
nên chỉ đo được các loại lỗi đã biết.

### F11. Catalog và lineage

```mermaid
flowchart TD
  A["Dữ liệu"] --> B["Trang đầu: bảng vừa xem,<br/>agent hay dùng, đứng sau chỉ số,<br/>miền nghiệp vụ"]
  A --> C["Tìm bảng / cột<br/>(gõ không dấu được)"]
  B & C --> D["Mở một bảng → canvas lineage<br/>nguồn → staging → mart → chỉ số"]
  D --> E["Bấm một cột"]
  E --> F["Độ tin cậy: câu đã dùng,<br/>tỉ lệ Xanh, lỗi đã chặn"]
  E --> G["Ảnh hưởng: bảng, cột,<br/>chỉ số, truy vấn mẫu phía sau"]
  A --> H["Nạp lại warehouse"]
  H --> I["Crawl pg_views → parse sqlglot<br/>→ lưu snapshot"]
  I --> J["Đánh dấu chỉ số<br/>cần chứng nhận lại"]
```

Hai database có sẵn: **Olist** (26 bảng, hỏi được) và **Bán lẻ đa kênh · 500 bảng** (chỉ catalog, crawl 1,4 giây).

### F12. Kết nối database và đồng bộ tăng dần

```mermaid
flowchart TD
  A["Nguồn dữ liệu → Kết nối database"] --> B["Bước 1: dán chuỗi kết nối<br/>postgresql:// mysql:// JDBC"]
  B --> C["Bước 2: kiểm tra"]
  C --> C1["Mạng"] --> C2["Xác thực"] --> C3{"Role chỉ đọc?"}
  C3 -->|Có quyền ghi| X["Từ chối + đưa SQL tạo role chỉ đọc"]
  C3 -->|Chỉ đọc| C4["Đọc schema"]
  C4 --> D["Bước 3: chọn bảng, khóa,<br/>cột cursor, lịch chạy"]
  D --> E["Bước 4: sao chép lần đầu<br/>COPY vào src_&lt;id&gt;"]
  E --> F["Crawl catalog"]
  F --> G["Lịch chạy (15 phút / giờ / ngày)"]
  G --> H["Đọc dòng có cursor ≥ mốc − 5 phút<br/>upsert theo khóa"]
  H --> I["So số dòng hai bên"]
  I -->|Lệch| J["Đánh dấu bảng lệch<br/>người dùng bấm Làm mới toàn bộ"]
  I --> F
```

Quản lý nguồn ở `/sources`: lọc theo Lỗi, Đang sao chép, Dữ liệu cũ; mỗi nguồn có tab Bảng, Lịch sử, Cài đặt (lịch,
đổi mật khẩu, tạm dừng, ngắt kết nối). Chuỗi kết nối được mã hóa và không bao giờ trả ra API.

Giới hạn: dòng bị xóa ở nguồn chỉ được phát hiện chứ không tự đồng bộ; không có CDC; đường MySQL chưa có test tự động;
database đồng bộ về chỉ có catalog cho tới khi có chỉ số được chứng nhận.

### F13. Thành viên, link chia sẻ, nhật ký

```mermaid
sequenceDiagram
  actor E as Engineer
  participant L as LVDA
  actor G as Người được mời
  E->>L: Tạo link (quyền, hạn 1/7/30 ngày, số lượt)
  L-->>E: Link /join/{token}
  E->>G: Gửi link
  G->>L: Mở link, đăng nhập hoặc đăng ký
  L->>L: Thêm vào database với quyền đã chọn, ghi nhật ký
  L-->>G: Vào Hỏi & kiểm
  E->>L: Thu hồi link
  L->>L: Gỡ quyền người đã vào bằng link đó
```

Link không bao giờ cấp quyền chứng nhận chỉ số. Tab Thành viên đổi vai trò từng người; tab Nhật ký chỉ ghi thêm, lọc
theo truy cập, chỉ số, duyệt, cấu hình, dữ liệu.

### F14. Kiểm SQL bằng CLI

```mermaid
flowchart LR
  A["lvda verify --sql ... --metric ..."] --> B["Bộ kiểm"]
  B -->|Xanh / Vàng| C["In phát hiện<br/>mã thoát 0"]
  B -->|Đỏ / bị chặn| D["In phát hiện<br/>mã thoát 1 → bước CI thất bại"]
```

### F15. Bộ kiểm cho agent khác qua MCP

```mermaid
sequenceDiagram
  participant A as Claude Code / Cursor
  participant M as LVDA MCP server
  A->>M: list_metrics / get_metric_definition
  A->>A: Viết SQL
  A->>M: verify_sql(sql, metric_id)
  M-->>A: Đỏ + phát hiện (vd V02 sai cột đo, cách sửa)
  A->>A: Sửa SQL theo phát hiện
  A->>M: verify_sql(sql đã sửa)
  M-->>A: Xanh
  A->>M: run_certified_metric (khi cần số chuẩn)
```

5 tool: `verify_sql`, `explain_sql_lineage`, `list_metrics`, `get_metric_definition`, `run_certified_metric`. Chạy
stdio (`claude mcp add lvda -- <python> backend\mcp_server.py`) hoặc HTTP (`--http`, cổng 8021).

### F16. Trang giới thiệu

```mermaid
flowchart LR
  A["/gioi-thieu"] --> B["Sản phẩm ▾ 6 trang"]
  A --> C["Giải pháp ▾ 3 vai trò"]
  A --> D["Đánh giá"]
  A --> E["Tài nguyên ▾ 4 trang"]
  A --> F["Dự án"]
  A --> G["Xem demo → video 5 kịch bản"]
  A --> H["Mở app → /login"]
```

---

## Phụ lục: chạy dự án

| Việc | Lệnh / địa chỉ |
|---|---|
| Bật cả stack | `docker compose --profile mysql up -d --build` |
| Web | http://localhost:5179 (landing ở `/gioi-thieu`) |
| API | http://localhost:8020 |
| Database LVDA | localhost:5460 |
| Nguồn mẫu | Postgres localhost:5461, MySQL localhost:3307 (user chỉ đọc `lvda_ro`) |
| Dựng lại dữ liệu | `python -m lvda.seed.bootstrap` (`--reset`, `--olist-dir <csv>`, `--no-enterprise`) |
| Tạo thay đổi ở nguồn mẫu | `python -m lvda.demo_source` (`--kind mysql`) |
| Kiểm code | `make check` (ruff, mypy, 285 test) |
| Tái tạo số đánh giá | `make eval` hoặc `.\scripts\eval.ps1` |
| Bật LLM thật (chưa thử) | `LVDA_LLM_PROVIDER=openai`, `LVDA_LLM_BASE_URL`, `LVDA_LLM_API_KEY`, `LVDA_LLM_MODEL` |
