"""Sinh warehouse mẫu "Tập đoàn bán lẻ VN" (~350 bảng) để nạp lên Postgres trên web (Neon…) rồi cho LVDA kết nối.

    python demo-warehouse/generate.py            # ghi ra demo-warehouse/out/

Kết quả:
  out/00_schema_and_core.sql … out/13_ecom.sql   từng miền một file (dán vào SQL Editor trên web, chạy theo thứ tự)
  out/warehouse_all.sql                          gộp tất cả (chạy bằng psql một lần)
  out/90_readonly_role.sql                       tạo role chỉ đọc lvda_ro cho LVDA (mật khẩu ngẫu nhiên)
  out/91_changes.sql                             tạo thay đổi ở nguồn để thử đồng bộ tăng dần

Dữ liệu được sinh ngay trong Postgres bằng generate_series nên file SQL nhỏ (vài chục KB mỗi miền), còn dữ liệu
khoảng 600 nghìn dòng. Mọi bảng có comment tiếng Việt dạng “[Miền] …” để LVDA nhóm theo miền và lấy mô tả cột.

Mỗi miền gồm: 4 bảng dim, 4 bảng fact (khóa ngoại thật, kể cả sang miền khác), 8 bảng staging (một nửa không có khóa
chính → LVDA làm mới toàn bộ), 6 bảng tổng hợp ngày/tháng (khóa chính kép), 2 bảng lịch sử SCD2, 3 bảng mã tham chiếu
(không có updated_at), 1 bảng nhật ký chỉ thêm dòng, 1 bảng đã ngừng dùng.
"""

from __future__ import annotations

import secrets
from pathlib import Path

SCHEMA = "dwh"
OUT = Path(__file__).parent / "out"

ROWS: dict[str, int] = {}  # tên bảng → số dòng (để sinh khóa ngoại hợp lệ)
COLS: dict[str, list[tuple[str, str]]] = {}  # tên bảng → [(cột, kiểu)]

HO = "ARRAY['Nguyễn','Trần','Lê','Phạm','Hoàng','Vũ','Đặng','Bùi','Đỗ','Hồ']"
DEM = "ARRAY['Văn','Thị','Minh','Thu','Quốc','Ngọc','Đức','Thanh']"
TEN = "ARRAY['An','Bình','Châu','Dũng','Hà','Hùng','Lan','Mai','Nam','Phương','Quân','Trang','Tuấn','Yến']"
CITY = "ARRAY['Hà Nội','TP. Hồ Chí Minh','Đà Nẵng','Hải Phòng','Cần Thơ','Bình Dương','Đồng Nai','Khánh Hòa','Nghệ An','Thanh Hóa']"
STREET = "ARRAY['Lê Lợi','Trần Hưng Đạo','Nguyễn Trãi','Hai Bà Trưng','Lý Thường Kiệt','Phạm Văn Đồng','Điện Biên Phủ']"


def h(salt: int) -> str:
    """Số giả ngẫu nhiên tất định theo g (chỉ số dòng) và salt."""
    return f"(((g + {salt}) * 2654435761::bigint) % 1000003)"


def kind_sql(kind: str, salt: int, label: str) -> tuple[str, str]:
    """(kiểu cột, biểu thức sinh giá trị) cho một loại cột."""
    k, _, arg = kind.partition(":")
    x = h(salt)
    if k == "money":
        return "numeric(14,2)", f"round(({x} % 5000000) / 100.0 + 10, 2)"
    if k == "qty":
        return "integer", f"1 + ({x} % 20)"
    if k == "int":
        return "integer", f"({x} % {arg or 100})"
    if k == "pct":
        return "numeric(6,4)", f"round(({x} % 10000) / 10000.0, 4)"
    if k == "ts":
        return "timestamp", f"timestamp '2024-01-01' + ({x} % 1000) * interval '1 day' + ({x} % 86400) * interval '1 second'"
    if k == "date":
        return "date", f"date '2024-01-01' + ({x} % 1000)::int"
    if k == "dob":
        return "date", f"date '1960-01-01' + ({x} % 15000)::int"
    if k == "choice":
        vals = arg.split("|")
        arr = "ARRAY[" + ",".join("'" + v.replace("'", "''") + "'" for v in vals) + "]"
        return "text", f"({arr})[1 + ({x} % {len(vals)})]"
    if k == "name":
        return "text", f"'{label} ' || g"
    if k == "code":
        return "text", f"'{arg}' || lpad(g::text, 6, '0')"
    if k == "person":
        return "text", f"({HO})[1 + ({x} % 10)] || ' ' || ({DEM})[1 + ({h(salt + 1)} % 8)] || ' ' || ({TEN})[1 + ({h(salt + 2)} % 14)]"
    if k == "email":
        return "text", f"'{arg or 'user'}' || g || '@example.vn'"
    if k == "phone":
        return "text", f"'09' || lpad(({x} % 100000000)::text, 8, '0')"
    if k == "cccd":
        return "text", f"'0' || lpad((({x} * 97) % 100000000000)::text, 11, '0')"
    if k == "address":
        return "text", f"'Số ' || (1 + {x} % 300) || ' ' || ({STREET})[1 + ({h(salt + 1)} % 7)] || ', ' || ({CITY})[1 + ({h(salt + 2)} % 10)]"
    if k == "city":
        return "text", f"({CITY})[1 + ({x} % 10)]"
    if k == "bool":
        return "boolean", f"({x} % 5) <> 0"
    if k == "text":
        return "text", f"'{label} ' || ({x} % 1000)"
    if k == "fk":
        return "bigint", f"1 + ({x} % {ROWS[arg]})"
    raise ValueError(kind)


def q(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


class Table:
    def __init__(self, name: str, comment: str, rows: int):
        self.name, self.comment, self.rows = name, comment, rows
        ROWS[name] = rows
        self.cols: list[tuple[str, str, str, str]] = []  # (cột, kiểu, biểu thức, comment)
        self.pk: list[str] = []
        self.fks: list[tuple[str, str]] = []  # (cột, bảng cha)
        self.insert_sql: str | None = None  # thay cho INSERT … generate_series mặc định

    def col(self, name: str, kind: str, comment: str, salt: int, label: str = "") -> None:
        typ, expr = kind_sql(kind, salt, label or comment)
        self.cols.append((name, typ, expr, comment))
        if kind.startswith("fk:"):
            self.fks.append((name, kind[3:]))

    def raw(self, name: str, typ: str, expr: str, comment: str) -> None:
        self.cols.append((name, typ, expr, comment))

    def sql(self) -> str:
        COLS[self.name] = [(c[0], c[1]) for c in self.cols]
        lines = [f"  {c} {t}" + (" NOT NULL" if c in self.pk else "") for c, t, _, _ in self.cols]
        if self.pk:
            lines.append(f"  PRIMARY KEY ({', '.join(self.pk)})")
        for c, parent in self.fks:
            lines.append(f"  FOREIGN KEY ({c}) REFERENCES {SCHEMA}.{parent} (id)")
        out = [f"CREATE TABLE {SCHEMA}.{self.name} (\n" + ",\n".join(lines) + "\n);"]
        if self.insert_sql:
            out.append(self.insert_sql)
        else:
            names = ", ".join(c for c, _, _, _ in self.cols)
            exprs = ",\n       ".join(e for _, _, e, _ in self.cols)
            out.append(f"INSERT INTO {SCHEMA}.{self.name} ({names})\nSELECT {exprs}\nFROM generate_series(1, {self.rows}) AS g;")
        out.append(f"COMMENT ON TABLE {SCHEMA}.{self.name} IS {q(self.comment)};")
        out += [f"COMMENT ON COLUMN {SCHEMA}.{self.name}.{c} IS {q(cm)};" for c, _, _, cm in self.cols]
        return "\n".join(out) + "\n"


# ------------------------------------------------------------------ đặc tả các miền
# dim: (tên, nhãn, số dòng, [(cột, loại, mô tả)])  fact: như dim. Cột loại "fk:<bảng>" tạo khóa ngoại thật.
DOMAINS = [
    {"p": "store", "label": "Cửa hàng", "dims": [
        ("store", "Cửa hàng", 120, [("store_code", "code:CH", "Mã cửa hàng"), ("store_name", "name", "Tên cửa hàng"),
                                    ("region_id", "fk:core_dim_region", "Tỉnh/thành của cửa hàng"),
                                    ("address", "address", "Địa chỉ cửa hàng"), ("area_m2", "int:900", "Diện tích (m²)"),
                                    ("opened_on", "date", "Ngày khai trương"), ("manager_name", "person", "Họ tên cửa hàng trưởng (PII)")]),
        ("store_format", "Mô hình cửa hàng", 6, [("format_code", "code:MH", "Mã mô hình"), ("format_name", "choice:Siêu thị|Cửa hàng tiện lợi|Đại siêu thị|Kho bán sỉ|Cửa hàng flagship|Ki-ốt", "Tên mô hình")]),
        ("pos_terminal", "Máy POS", 600, [("terminal_code", "code:POS", "Mã máy POS"), ("store_id", "fk:store_dim_store", "Cửa hàng đặt máy"),
                                          ("vendor", "choice:Sunmi|PAX|Verifone|Ingenico", "Hãng máy"), ("installed_on", "date", "Ngày lắp")]),
        ("zone", "Khu vực trưng bày", 900, [("zone_code", "code:KV", "Mã khu"), ("store_id", "fk:store_dim_store", "Cửa hàng"),
                                           ("zone_type", "choice:Tươi sống|Khô|Đông lạnh|Điện máy|Thời trang|Gia dụng", "Loại khu"), ("shelf_count", "int:60", "Số kệ")]),
    ], "facts": [
        ("footfall", "Lượt khách vào cửa hàng theo giờ", 9000, [("store_id", "fk:store_dim_store", "Cửa hàng"), ("counted_at", "ts", "Khung giờ đếm"),
                                                              ("visitors", "int:400", "Số lượt khách"), ("conversion_rate", "pct", "Tỉ lệ khách mua hàng")]),
        ("expense", "Chi phí vận hành cửa hàng", 6000, [("store_id", "fk:store_dim_store", "Cửa hàng"), ("incurred_at", "ts", "Thời điểm phát sinh"),
                                                      ("expense_type", "choice:Điện|Nước|Thuê mặt bằng|Bảo trì|Vệ sinh|An ninh", "Loại chi phí"), ("amount", "money", "Số tiền (VND)")]),
        ("shift", "Ca làm việc tại cửa hàng", 8000, [("store_id", "fk:store_dim_store", "Cửa hàng"), ("started_at", "ts", "Bắt đầu ca"),
                                                   ("staff_count", "int:30", "Số nhân viên trong ca"), ("shift_type", "choice:Sáng|Chiều|Tối|Đêm", "Loại ca")]),
        ("audit", "Kiểm tra định kỳ cửa hàng", 3000, [("store_id", "fk:store_dim_store", "Cửa hàng"), ("audited_at", "ts", "Thời điểm kiểm tra"),
                                                    ("score", "int:100", "Điểm đánh giá (0–100)"), ("auditor_name", "person", "Người kiểm tra (PII)")]),
    ], "refs": [("expense_type", "Loại chi phí"), ("shift_type", "Loại ca"), ("audit_criteria", "Tiêu chí kiểm tra")]},

    {"p": "crm", "label": "Khách hàng", "dims": [
        ("customer", "Khách hàng", 5000, [("customer_code", "code:KH", "Mã khách hàng"), ("full_name", "person", "Họ tên khách hàng (PII)"),
                                          ("email", "email:kh", "Email (PII)"), ("phone", "phone", "Số điện thoại (PII)"),
                                          ("national_id", "cccd", "Số CCCD (PII)"), ("date_of_birth", "dob", "Ngày sinh (PII)"),
                                          ("gender", "choice:Nam|Nữ|Khác", "Giới tính"), ("region_id", "fk:core_dim_region", "Tỉnh/thành cư trú"),
                                          ("address", "address", "Địa chỉ (PII)")]),
        ("segment", "Phân khúc khách hàng", 12, [("segment_code", "code:PK", "Mã phân khúc"), ("segment_name", "choice:Phổ thông|Trung lưu|Cao cấp|Doanh nghiệp|Sinh viên|Gia đình", "Tên phân khúc")]),
        ("loyalty_tier", "Hạng thành viên", 5, [("tier_code", "code:HT", "Mã hạng"), ("tier_name", "choice:Đồng|Bạc|Vàng|Bạch kim|Kim cương", "Tên hạng"), ("min_points", "int:100000", "Điểm tối thiểu")]),
        ("account_manager", "Chuyên viên quản lý khách hàng", 80, [("staff_code", "code:AM", "Mã chuyên viên"), ("full_name", "person", "Họ tên (PII)"), ("email", "email:am", "Email công việc (PII)")]),
    ], "facts": [
        ("interaction", "Tương tác với khách hàng", 9000, [("customer_id", "fk:crm_dim_customer", "Khách hàng"), ("manager_id", "fk:crm_dim_account_manager", "Chuyên viên phụ trách"),
                                                         ("occurred_at", "ts", "Thời điểm tương tác"), ("channel", "choice:Điện thoại|Email|Zalo|Tại quầy|Facebook", "Kênh"), ("duration_sec", "int:1800", "Thời lượng (giây)")]),
        ("loyalty_txn", "Giao dịch điểm thưởng", 9000, [("customer_id", "fk:crm_dim_customer", "Khách hàng"), ("tier_id", "fk:crm_dim_loyalty_tier", "Hạng tại thời điểm giao dịch"),
                                                      ("txn_at", "ts", "Thời điểm"), ("points", "int:5000", "Số điểm cộng/trừ"), ("txn_type", "choice:Tích điểm|Đổi quà|Hết hạn|Điều chỉnh", "Loại giao dịch")]),
        ("survey_response", "Trả lời khảo sát", 4000, [("customer_id", "fk:crm_dim_customer", "Khách hàng"), ("answered_at", "ts", "Thời điểm trả lời"),
                                                     ("nps", "int:11", "Điểm NPS (0–10)"), ("comment_text", "text", "Ý kiến khách hàng")]),
        ("referral", "Giới thiệu khách hàng mới", 2000, [("customer_id", "fk:crm_dim_customer", "Khách hàng giới thiệu"), ("segment_id", "fk:crm_dim_segment", "Phân khúc"),
                                                       ("referred_at", "ts", "Thời điểm giới thiệu"), ("reward_amount", "money", "Thưởng giới thiệu (VND)")]),
    ], "refs": [("contact_channel", "Kênh liên hệ"), ("gender", "Giới tính"), ("consent_type", "Loại đồng ý xử lý dữ liệu")]},

    {"p": "merch", "label": "Sản phẩm & ngành hàng", "dims": [
        ("category", "Ngành hàng", 60, [("category_code", "code:NH", "Mã ngành hàng"), ("category_name", "choice:Thực phẩm tươi|Đồ uống|Hóa mỹ phẩm|Điện máy|Thời trang|Đồ gia dụng|Mẹ và bé|Văn phòng phẩm", "Tên ngành hàng"),
                                        ("level", "int:3", "Cấp ngành hàng")]),
        ("brand", "Thương hiệu", 300, [("brand_code", "code:TH", "Mã thương hiệu"), ("brand_name", "name", "Tên thương hiệu"), ("origin", "choice:Việt Nam|Nhật Bản|Hàn Quốc|Thái Lan|Mỹ|EU", "Xuất xứ")]),
        ("product", "Sản phẩm", 2000, [("sku", "code:SKU", "Mã SKU"), ("product_name", "name", "Tên sản phẩm"), ("category_id", "fk:merch_dim_category", "Ngành hàng"),
                                       ("brand_id", "fk:merch_dim_brand", "Thương hiệu"), ("list_price", "money", "Giá niêm yết (VND)"), ("unit_cost", "money", "Giá vốn (VND)"), ("weight_g", "int:20000", "Khối lượng (g)")]),
        ("assortment", "Danh mục hàng theo mô hình cửa hàng", 1500, [("product_id", "fk:merch_dim_product", "Sản phẩm"), ("format_id", "fk:store_dim_store_format", "Mô hình cửa hàng"), ("is_core", "bool", "Hàng chủ lực")]),
    ], "facts": [
        ("price_change", "Lịch sử thay đổi giá", 7000, [("product_id", "fk:merch_dim_product", "Sản phẩm"), ("changed_at", "ts", "Thời điểm đổi giá"),
                                                      ("old_price", "money", "Giá cũ (VND)"), ("new_price", "money", "Giá mới (VND)"), ("reason", "choice:Khuyến mãi|Tăng giá nhập|Thanh lý|Điều chỉnh thị trường", "Lý do")]),
        ("promo_product", "Sản phẩm tham gia khuyến mãi", 5000, [("product_id", "fk:merch_dim_product", "Sản phẩm"), ("starts_at", "ts", "Bắt đầu khuyến mãi"),
                                                              ("discount_pct", "pct", "Tỉ lệ giảm giá"), ("promo_type", "choice:Giảm giá|Mua 1 tặng 1|Combo|Flash sale", "Hình thức")]),
        ("listing", "Niêm yết sản phẩm tại cửa hàng", 9000, [("product_id", "fk:merch_dim_product", "Sản phẩm"), ("store_id", "fk:store_dim_store", "Cửa hàng"),
                                                          ("listed_at", "ts", "Ngày niêm yết"), ("shelf_price", "money", "Giá trên kệ (VND)")]),
        ("product_review", "Đánh giá sản phẩm", 6000, [("product_id", "fk:merch_dim_product", "Sản phẩm"), ("customer_id", "fk:crm_dim_customer", "Khách hàng"),
                                                     ("reviewed_at", "ts", "Thời điểm đánh giá"), ("rating", "int:6", "Số sao (0–5)"), ("review_text", "text", "Nội dung đánh giá")]),
    ], "refs": [("uom", "Đơn vị tính"), ("promo_type", "Hình thức khuyến mãi"), ("origin", "Xuất xứ")]},

    {"p": "proc", "label": "Mua hàng", "dims": [
        ("supplier", "Nhà cung cấp", 400, [("supplier_code", "code:NCC", "Mã nhà cung cấp"), ("supplier_name", "name", "Tên nhà cung cấp"), ("tax_code", "code:MST", "Mã số thuế"),
                                          ("contact_name", "person", "Người liên hệ (PII)"), ("contact_phone", "phone", "Điện thoại liên hệ (PII)"), ("city", "city", "Tỉnh/thành")]),
        ("buyer", "Nhân viên mua hàng", 60, [("buyer_code", "code:MH", "Mã nhân viên mua"), ("full_name", "person", "Họ tên (PII)")]),
        ("contract", "Hợp đồng mua hàng", 800, [("contract_no", "code:HD", "Số hợp đồng"), ("supplier_id", "fk:proc_dim_supplier", "Nhà cung cấp"),
                                               ("signed_on", "date", "Ngày ký"), ("credit_limit", "money", "Hạn mức công nợ (VND)")]),
        ("payment_term", "Điều khoản thanh toán", 8, [("term_code", "code:DK", "Mã điều khoản"), ("days_due", "int:90", "Số ngày được nợ")]),
    ], "facts": [
        ("purchase_order", "Đơn mua hàng", 6000, [("supplier_id", "fk:proc_dim_supplier", "Nhà cung cấp"), ("buyer_id", "fk:proc_dim_buyer", "Nhân viên mua"),
                                                 ("term_id", "fk:proc_dim_payment_term", "Điều khoản thanh toán"), ("ordered_at", "ts", "Ngày đặt"), ("total_amount", "money", "Tổng giá trị (VND)"),
                                                 ("status", "choice:Nháp|Đã duyệt|Đã nhận một phần|Hoàn tất|Hủy", "Trạng thái")]),
        ("po_line", "Dòng đơn mua hàng", 9000, [("purchase_order_id", "fk:proc_fct_purchase_order", "Đơn mua"), ("product_id", "fk:merch_dim_product", "Sản phẩm"),
                                               ("created_on", "ts", "Ngày tạo dòng"), ("quantity", "qty", "Số lượng đặt"), ("unit_price", "money", "Đơn giá mua (VND)")]),
        ("goods_receipt", "Phiếu nhập kho", 7000, [("purchase_order_id", "fk:proc_fct_purchase_order", "Đơn mua"), ("received_at", "ts", "Ngày nhận hàng"),
                                                  ("received_qty", "qty", "Số lượng nhận"), ("rejected_qty", "int:5", "Số lượng trả lại")]),
        ("supplier_invoice", "Hóa đơn nhà cung cấp", 6000, [("supplier_id", "fk:proc_dim_supplier", "Nhà cung cấp"), ("invoiced_at", "ts", "Ngày hóa đơn"),
                                                          ("invoice_amount", "money", "Giá trị hóa đơn (VND)"), ("vat_amount", "money", "Thuế GTGT (VND)")]),
    ], "refs": [("po_status", "Trạng thái đơn mua"), ("reject_reason", "Lý do trả hàng"), ("incoterm", "Điều kiện giao hàng")]},

    {"p": "hr", "label": "Nhân sự", "dims": [
        ("department", "Phòng ban", 40, [("dept_code", "code:PB", "Mã phòng ban"), ("dept_name", "choice:Bán hàng|Kho vận|Tài chính|Nhân sự|Marketing|CNTT|CSKH|Mua hàng", "Tên phòng ban")]),
        ("position", "Chức danh", 50, [("position_code", "code:CD", "Mã chức danh"), ("position_name", "name", "Tên chức danh"), ("level", "int:8", "Cấp bậc")]),
        ("pay_grade", "Bậc lương", 12, [("grade_code", "code:BL", "Mã bậc"), ("base_salary", "money", "Lương cơ bản (VND)")]),
        ("employee", "Nhân viên", 3000, [("employee_code", "code:NV", "Mã nhân viên"), ("full_name", "person", "Họ tên (PII)"), ("email", "email:nv", "Email (PII)"),
                                         ("phone", "phone", "Điện thoại (PII)"), ("national_id", "cccd", "Số CCCD (PII)"), ("date_of_birth", "dob", "Ngày sinh (PII)"),
                                         ("department_id", "fk:hr_dim_department", "Phòng ban"), ("position_id", "fk:hr_dim_position", "Chức danh"),
                                         ("store_id", "fk:store_dim_store", "Nơi làm việc"), ("hired_on", "date", "Ngày vào làm")]),
    ], "facts": [
        ("payroll", "Bảng lương tháng", 9000, [("employee_id", "fk:hr_dim_employee", "Nhân viên"), ("grade_id", "fk:hr_dim_pay_grade", "Bậc lương"),
                                              ("paid_at", "ts", "Ngày trả lương"), ("gross_pay", "money", "Lương gộp (VND)"), ("net_pay", "money", "Thực lĩnh (VND)")]),
        ("attendance", "Chấm công", 9000, [("employee_id", "fk:hr_dim_employee", "Nhân viên"), ("checked_in_at", "ts", "Giờ vào"), ("worked_minutes", "int:720", "Số phút làm")]),
        ("leave_request", "Đơn nghỉ phép", 4000, [("employee_id", "fk:hr_dim_employee", "Nhân viên"), ("requested_at", "ts", "Ngày gửi đơn"),
                                                 ("days", "int:15", "Số ngày nghỉ"), ("leave_type", "choice:Phép năm|Ốm|Thai sản|Việc riêng", "Loại nghỉ")]),
        ("training_enrollment", "Đăng ký đào tạo", 3000, [("employee_id", "fk:hr_dim_employee", "Nhân viên"), ("enrolled_at", "ts", "Ngày đăng ký"),
                                                         ("course_name", "choice:An toàn lao động|Kỹ năng bán hàng|Excel nâng cao|Quản lý kho|Lãnh đạo", "Khóa học"), ("score", "int:100", "Điểm")]),
    ], "refs": [("leave_type", "Loại nghỉ"), ("contract_type", "Loại hợp đồng lao động"), ("education", "Trình độ học vấn")]},

    {"p": "sales", "label": "Bán hàng", "dims": [
        ("salesperson", "Nhân viên bán hàng", 900, [("staff_code", "code:BH", "Mã nhân viên bán"), ("employee_id", "fk:hr_dim_employee", "Hồ sơ nhân sự"), ("store_id", "fk:store_dim_store", "Cửa hàng")]),
        ("payment_method", "Phương thức thanh toán", 8, [("method_code", "code:TT", "Mã phương thức"), ("method_name", "choice:Tiền mặt|Thẻ nội địa|Thẻ quốc tế|Ví MoMo|ZaloPay|VNPay QR|Chuyển khoản|Trả góp", "Tên phương thức")]),
        ("discount_program", "Chương trình giảm giá", 150, [("program_code", "code:GG", "Mã chương trình"), ("program_name", "name", "Tên chương trình"), ("max_discount", "money", "Giảm tối đa (VND)")]),
        ("channel_detail", "Kênh bán chi tiết", 20, [("channel_code", "code:KB", "Mã kênh"), ("channel_id", "fk:core_dim_channel", "Kênh bán tổng"), ("channel_name", "name", "Tên kênh chi tiết")]),
    ], "facts": [
        ("order", "Đơn bán hàng", 10000, [("customer_id", "fk:crm_dim_customer", "Khách hàng"), ("store_id", "fk:store_dim_store", "Cửa hàng"),
                                         ("salesperson_id", "fk:sales_dim_salesperson", "Nhân viên bán"), ("channel_id", "fk:sales_dim_channel_detail", "Kênh bán"),
                                         ("ordered_at", "ts", "Thời điểm đặt hàng"), ("order_total", "money", "Tổng tiền đơn (VND)"),
                                         ("status", "choice:Mới|Đã thanh toán|Đang giao|Hoàn tất|Hủy|Trả hàng", "Trạng thái đơn")]),
        ("order_line", "Dòng đơn bán hàng", 10000, [("order_id", "fk:sales_fct_order", "Đơn bán"), ("product_id", "fk:merch_dim_product", "Sản phẩm"),
                                                   ("line_created_at", "ts", "Thời điểm tạo dòng"), ("quantity", "qty", "Số lượng"), ("unit_price", "money", "Đơn giá bán (VND)"), ("discount_amount", "money", "Giảm giá dòng (VND)")]),
        ("payment", "Thanh toán đơn", 10000, [("order_id", "fk:sales_fct_order", "Đơn bán"), ("method_id", "fk:sales_dim_payment_method", "Phương thức"),
                                             ("paid_at", "ts", "Thời điểm thanh toán"), ("amount", "money", "Số tiền (VND)"), ("installments", "int:12", "Số kỳ trả góp")]),
        ("return", "Trả hàng", 3000, [("order_id", "fk:sales_fct_order", "Đơn bán"), ("product_id", "fk:merch_dim_product", "Sản phẩm"),
                                     ("returned_at", "ts", "Thời điểm trả"), ("refund_amount", "money", "Tiền hoàn (VND)"), ("reason", "choice:Lỗi sản phẩm|Không vừa|Giao sai|Đổi ý", "Lý do trả")]),
    ], "refs": [("order_status", "Trạng thái đơn"), ("return_reason", "Lý do trả hàng"), ("invoice_type", "Loại hóa đơn")]},

    {"p": "inv", "label": "Tồn kho", "dims": [
        ("warehouse", "Kho", 25, [("warehouse_code", "code:KHO", "Mã kho"), ("warehouse_name", "name", "Tên kho"), ("region_id", "fk:core_dim_region", "Tỉnh/thành"), ("capacity_m3", "int:50000", "Sức chứa (m³)")]),
        ("bin_location", "Vị trí ô kệ", 2500, [("bin_code", "code:O", "Mã ô"), ("warehouse_id", "fk:inv_dim_warehouse", "Kho"), ("temperature_zone", "choice:Thường|Mát|Lạnh|Đông", "Vùng nhiệt độ")]),
        ("stock_status", "Trạng thái tồn", 6, [("status_code", "code:TTT", "Mã trạng thái"), ("status_name", "choice:Sẵn bán|Giữ chỗ|Hư hỏng|Cận date|Chờ kiểm|Đang chuyển", "Tên trạng thái")]),
        ("uom", "Đơn vị tính", 15, [("uom_code", "code:DVT", "Mã đơn vị"), ("uom_name", "choice:Cái|Hộp|Thùng|Kg|Lít|Gói|Chai", "Tên đơn vị")]),
    ], "facts": [
        ("stock_movement", "Biến động nhập xuất kho", 10000, [("product_id", "fk:merch_dim_product", "Sản phẩm"), ("warehouse_id", "fk:inv_dim_warehouse", "Kho"),
                                                             ("moved_at", "ts", "Thời điểm"), ("quantity", "qty", "Số lượng"), ("movement_type", "choice:Nhập|Xuất bán|Chuyển kho|Hủy|Kiểm kê", "Loại biến động")]),
        ("stock_snapshot", "Tồn kho cuối ngày", 10000, [("product_id", "fk:merch_dim_product", "Sản phẩm"), ("warehouse_id", "fk:inv_dim_warehouse", "Kho"),
                                                       ("snapshot_at", "ts", "Ngày chụp"), ("on_hand_qty", "int:5000", "Tồn thực tế"), ("stock_value", "money", "Giá trị tồn (VND)")]),
        ("cycle_count", "Kiểm kê định kỳ", 4000, [("bin_id", "fk:inv_dim_bin_location", "Ô kệ"), ("counted_at", "ts", "Thời điểm kiểm"), ("expected_qty", "int:500", "Số lượng sổ sách"), ("counted_qty", "int:500", "Số lượng đếm")]),
        ("adjustment", "Điều chỉnh tồn kho", 3000, [("product_id", "fk:merch_dim_product", "Sản phẩm"), ("status_id", "fk:inv_dim_stock_status", "Trạng thái tồn"),
                                                   ("adjusted_at", "ts", "Thời điểm điều chỉnh"), ("delta_qty", "int:100", "Chênh lệch"), ("value_impact", "money", "Ảnh hưởng giá trị (VND)")]),
    ], "refs": [("movement_type", "Loại biến động"), ("temperature_zone", "Vùng nhiệt độ"), ("abc_class", "Phân loại ABC")]},

    {"p": "fin", "label": "Tài chính", "dims": [
        ("gl_account", "Tài khoản kế toán", 300, [("account_no", "code:TK", "Số tài khoản"), ("account_name", "name", "Tên tài khoản"), ("account_type", "choice:Tài sản|Nợ phải trả|Vốn|Doanh thu|Chi phí", "Loại tài khoản")]),
        ("cost_center", "Trung tâm chi phí", 150, [("cc_code", "code:TTCP", "Mã trung tâm"), ("cc_name", "name", "Tên trung tâm"), ("store_id", "fk:store_dim_store", "Cửa hàng gắn với trung tâm")]),
        ("fiscal_period", "Kỳ kế toán", 36, [("period_code", "code:KY", "Mã kỳ"), ("starts_on", "date", "Ngày đầu kỳ"), ("is_closed", "bool", "Đã khóa sổ")]),
        ("tax_code", "Mã thuế", 10, [("tax_code", "code:VAT", "Mã thuế"), ("rate", "pct", "Thuế suất")]),
    ], "facts": [
        ("journal_entry", "Bút toán", 8000, [("period_id", "fk:fin_dim_fiscal_period", "Kỳ kế toán"), ("posted_at", "ts", "Ngày ghi sổ"),
                                            ("description", "text", "Diễn giải"), ("source_doc", "choice:Bán hàng|Mua hàng|Lương|Khấu hao|Điều chỉnh", "Chứng từ gốc")]),
        ("journal_line", "Dòng bút toán", 10000, [("journal_entry_id", "fk:fin_fct_journal_entry", "Bút toán"), ("account_id", "fk:fin_dim_gl_account", "Tài khoản"),
                                                 ("cost_center_id", "fk:fin_dim_cost_center", "Trung tâm chi phí"), ("line_at", "ts", "Ngày dòng"), ("debit", "money", "Nợ (VND)"), ("credit", "money", "Có (VND)")]),
        ("ar_invoice", "Hóa đơn phải thu", 6000, [("customer_id", "fk:crm_dim_customer", "Khách hàng"), ("tax_id", "fk:fin_dim_tax_code", "Mã thuế"),
                                                 ("issued_at", "ts", "Ngày phát hành"), ("amount", "money", "Giá trị (VND)"), ("due_days", "int:60", "Số ngày đến hạn")]),
        ("ap_payment", "Thanh toán nhà cung cấp", 6000, [("supplier_id", "fk:proc_dim_supplier", "Nhà cung cấp"), ("paid_at", "ts", "Ngày thanh toán"),
                                                        ("amount", "money", "Số tiền (VND)"), ("bank", "choice:Vietcombank|BIDV|Techcombank|VPBank|MB|ACB", "Ngân hàng")]),
    ], "refs": [("account_type", "Loại tài khoản"), ("source_doc", "Loại chứng từ"), ("bank", "Ngân hàng")]},

    {"p": "mkt", "label": "Marketing", "dims": [
        ("campaign", "Chiến dịch", 200, [("campaign_code", "code:CDM", "Mã chiến dịch"), ("campaign_name", "name", "Tên chiến dịch"), ("budget", "money", "Ngân sách (VND)"), ("starts_on", "date", "Ngày bắt đầu")]),
        ("ad_channel", "Kênh quảng cáo", 12, [("channel_code", "code:QC", "Mã kênh"), ("channel_name", "choice:Facebook|Google|TikTok|Zalo|YouTube|Báo điện tử|OOH|Email", "Tên kênh")]),
        ("audience", "Tệp khách mục tiêu", 300, [("audience_code", "code:TK", "Mã tệp"), ("segment_id", "fk:crm_dim_segment", "Phân khúc gốc"), ("size", "int:100000", "Số khách")]),
        ("creative", "Mẫu quảng cáo", 900, [("creative_code", "code:MQ", "Mã mẫu"), ("campaign_id", "fk:mkt_dim_campaign", "Chiến dịch"), ("format", "choice:Ảnh|Video|Carousel|Banner", "Định dạng")]),
    ], "facts": [
        ("ad_spend", "Chi phí quảng cáo theo ngày", 9000, [("campaign_id", "fk:mkt_dim_campaign", "Chiến dịch"), ("channel_id", "fk:mkt_dim_ad_channel", "Kênh"),
                                                         ("spent_at", "ts", "Ngày chi"), ("spend", "money", "Chi phí (VND)"), ("impressions", "int:500000", "Lượt hiển thị"), ("clicks", "int:20000", "Lượt nhấp")]),
        ("campaign_touch", "Điểm chạm chiến dịch", 10000, [("campaign_id", "fk:mkt_dim_campaign", "Chiến dịch"), ("customer_id", "fk:crm_dim_customer", "Khách hàng"), ("touched_at", "ts", "Thời điểm chạm")]),
        ("email_send", "Email đã gửi", 10000, [("customer_id", "fk:crm_dim_customer", "Khách hàng"), ("creative_id", "fk:mkt_dim_creative", "Mẫu email"),
                                              ("sent_at", "ts", "Thời điểm gửi"), ("opened", "bool", "Đã mở"), ("clicked", "bool", "Đã nhấp")]),
        ("coupon_redemption", "Dùng mã giảm giá", 5000, [("order_id", "fk:sales_fct_order", "Đơn bán"), ("campaign_id", "fk:mkt_dim_campaign", "Chiến dịch"),
                                                        ("redeemed_at", "ts", "Thời điểm dùng"), ("discount_value", "money", "Giá trị giảm (VND)")]),
    ], "refs": [("ad_format", "Định dạng quảng cáo"), ("utm_source", "Nguồn UTM"), ("objective", "Mục tiêu chiến dịch")]},

    {"p": "ship", "label": "Giao vận", "dims": [
        ("carrier", "Đơn vị vận chuyển", 10, [("carrier_code", "code:VC", "Mã đơn vị"), ("carrier_name", "choice:GHN|GHTK|Viettel Post|J&T|Ninja Van|Đội xe nội bộ", "Tên đơn vị")]),
        ("route", "Tuyến giao", 200, [("route_code", "code:TG", "Mã tuyến"), ("from_region_id", "fk:core_dim_region", "Tỉnh đi"), ("distance_km", "int:1800", "Khoảng cách (km)")]),
        ("vehicle", "Phương tiện", 300, [("plate_no", "code:29C-", "Biển số"), ("capacity_kg", "int:15000", "Tải trọng (kg)"), ("vehicle_type", "choice:Xe máy|Xe tải nhỏ|Xe tải lớn|Xe lạnh", "Loại xe")]),
        ("driver", "Tài xế", 400, [("driver_code", "code:TX", "Mã tài xế"), ("full_name", "person", "Họ tên (PII)"), ("phone", "phone", "Điện thoại (PII)"), ("license_no", "cccd", "Số bằng lái (PII)")]),
    ], "facts": [
        ("shipment", "Vận đơn", 9000, [("order_id", "fk:sales_fct_order", "Đơn bán"), ("carrier_id", "fk:ship_dim_carrier", "Đơn vị vận chuyển"), ("route_id", "fk:ship_dim_route", "Tuyến"),
                                      ("shipped_at", "ts", "Thời điểm xuất kho"), ("shipping_fee", "money", "Phí giao (VND)"), ("status", "choice:Chờ lấy|Đang giao|Đã giao|Thất bại|Hoàn về", "Trạng thái")]),
        ("shipment_event", "Sự kiện hành trình", 10000, [("shipment_id", "fk:ship_fct_shipment", "Vận đơn"), ("event_at", "ts", "Thời điểm"), ("event_type", "choice:Lấy hàng|Nhập bưu cục|Đang giao|Giao thành công|Giao thất bại", "Sự kiện")]),
        ("delivery_attempt", "Lần giao hàng", 8000, [("shipment_id", "fk:ship_fct_shipment", "Vận đơn"), ("driver_id", "fk:ship_dim_driver", "Tài xế"),
                                                    ("attempted_at", "ts", "Thời điểm giao"), ("success", "bool", "Giao thành công")]),
        ("freight_cost", "Chi phí vận tải", 5000, [("vehicle_id", "fk:ship_dim_vehicle", "Phương tiện"), ("route_id", "fk:ship_dim_route", "Tuyến"),
                                                  ("incurred_at", "ts", "Ngày phát sinh"), ("fuel_cost", "money", "Nhiên liệu (VND)"), ("toll_cost", "money", "Phí cầu đường (VND)")]),
    ], "refs": [("shipment_status", "Trạng thái vận đơn"), ("fail_reason", "Lý do giao thất bại"), ("vehicle_type", "Loại phương tiện")]},

    {"p": "cs", "label": "Chăm sóc khách hàng", "dims": [
        ("agent", "Nhân viên CSKH", 150, [("agent_code", "code:CS", "Mã nhân viên"), ("employee_id", "fk:hr_dim_employee", "Hồ sơ nhân sự"), ("team", "choice:Tổng đài|Chat|Mạng xã hội|Khiếu nại", "Nhóm")]),
        ("ticket_category", "Loại yêu cầu", 30, [("category_code", "code:YC", "Mã loại"), ("category_name", "choice:Giao hàng|Thanh toán|Đổi trả|Bảo hành|Khiếu nại nhân viên|Tư vấn", "Tên loại")]),
        ("sla_policy", "Chính sách SLA", 6, [("sla_code", "code:SLA", "Mã SLA"), ("response_minutes", "int:1440", "Thời gian phản hồi tối đa (phút)")]),
        ("kb_article", "Bài viết hướng dẫn", 500, [("article_code", "code:KB", "Mã bài"), ("title", "name", "Tiêu đề"), ("views", "int:100000", "Lượt xem")]),
    ], "facts": [
        ("ticket", "Phiếu yêu cầu hỗ trợ", 9000, [("customer_id", "fk:crm_dim_customer", "Khách hàng"), ("order_id", "fk:sales_fct_order", "Đơn liên quan"),
                                                 ("category_id", "fk:cs_dim_ticket_category", "Loại yêu cầu"), ("agent_id", "fk:cs_dim_agent", "Nhân viên xử lý"),
                                                 ("opened_at", "ts", "Thời điểm mở"), ("resolution_minutes", "int:4000", "Thời gian xử lý (phút)"), ("status", "choice:Mở|Đang xử lý|Chờ khách|Đã đóng", "Trạng thái")]),
        ("ticket_message", "Tin nhắn trong phiếu", 10000, [("ticket_id", "fk:cs_fct_ticket", "Phiếu"), ("sent_at", "ts", "Thời điểm"), ("sender", "choice:Khách|Nhân viên|Bot", "Người gửi"), ("body", "text", "Nội dung")]),
        ("csat_survey", "Khảo sát hài lòng", 6000, [("ticket_id", "fk:cs_fct_ticket", "Phiếu"), ("answered_at", "ts", "Thời điểm trả lời"), ("csat", "int:6", "Điểm hài lòng (0–5)")]),
        ("callback", "Gọi lại khách hàng", 4000, [("ticket_id", "fk:cs_fct_ticket", "Phiếu"), ("agent_id", "fk:cs_dim_agent", "Nhân viên"), ("called_at", "ts", "Thời điểm gọi"), ("connected", "bool", "Đã kết nối")]),
    ], "refs": [("ticket_status", "Trạng thái phiếu"), ("priority", "Mức ưu tiên"), ("csat_scale", "Thang điểm hài lòng")]},

    {"p": "ecom", "label": "Thương mại điện tử", "dims": [
        ("web_page", "Trang web", 800, [("page_code", "code:WP", "Mã trang"), ("url_path", "text", "Đường dẫn"), ("page_type", "choice:Trang chủ|Danh mục|Sản phẩm|Giỏ hàng|Thanh toán|Tìm kiếm", "Loại trang")]),
        ("device", "Thiết bị", 40, [("device_code", "code:TB", "Mã thiết bị"), ("device_type", "choice:Điện thoại|Máy tính bảng|Máy tính", "Loại thiết bị"), ("os", "choice:Android|iOS|Windows|macOS", "Hệ điều hành")]),
        ("app_version", "Phiên bản ứng dụng", 60, [("version", "code:v", "Phiên bản"), ("released_on", "date", "Ngày phát hành")]),
        ("traffic_source", "Nguồn truy cập", 25, [("source_code", "code:NTC", "Mã nguồn"), ("source_name", "choice:Tự nhiên|Google Ads|Facebook Ads|Email|Trực tiếp|Đối tác", "Tên nguồn")]),
    ], "facts": [
        ("web_session", "Phiên truy cập", 10000, [("customer_id", "fk:crm_dim_customer", "Khách hàng (nếu đăng nhập)"), ("device_id", "fk:ecom_dim_device", "Thiết bị"),
                                                 ("source_id", "fk:ecom_dim_traffic_source", "Nguồn truy cập"), ("started_at", "ts", "Bắt đầu phiên"), ("duration_sec", "int:3600", "Thời lượng (giây)")]),
        ("page_view", "Lượt xem trang", 10000, [("session_id", "fk:ecom_fct_web_session", "Phiên"), ("page_id", "fk:ecom_dim_web_page", "Trang"), ("viewed_at", "ts", "Thời điểm xem")]),
        ("cart_event", "Sự kiện giỏ hàng", 10000, [("session_id", "fk:ecom_fct_web_session", "Phiên"), ("product_id", "fk:merch_dim_product", "Sản phẩm"),
                                                  ("event_at", "ts", "Thời điểm"), ("action", "choice:Thêm|Bớt|Xóa|Thanh toán", "Hành động"), ("quantity", "qty", "Số lượng")]),
        ("search_query", "Truy vấn tìm kiếm", 8000, [("session_id", "fk:ecom_fct_web_session", "Phiên"), ("searched_at", "ts", "Thời điểm"), ("keyword", "text", "Từ khóa"), ("result_count", "int:500", "Số kết quả")]),
    ], "refs": [("page_type", "Loại trang"), ("cart_action", "Hành động giỏ hàng"), ("os", "Hệ điều hành")]},
]


def core() -> str:
    out = [f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE;", f"CREATE SCHEMA {SCHEMA};",
           f"COMMENT ON SCHEMA {SCHEMA} IS 'Warehouse mẫu Tập đoàn bán lẻ VN (sinh bởi LVDA demo-warehouse)';", ""]
    t = Table("core_dim_date", "[Dùng chung] Lịch ngày 2023–2026 (không có updated_at: LVDA làm mới toàn bộ)", 1461)
    t.pk = ["id"]
    d = "(date '2023-01-01' + (g - 1))"
    for c, typ, e, cm in [("id", "bigint", "g", "Khóa ngày"), ("full_date", "date", d, "Ngày"),
                          ("day_of_week", "integer", f"extract(isodow FROM {d})::int", "Thứ trong tuần (1 = thứ Hai)"),
                          ("month", "integer", f"extract(month FROM {d})::int", "Tháng"), ("quarter", "integer", f"extract(quarter FROM {d})::int", "Quý"),
                          ("year", "integer", f"extract(year FROM {d})::int", "Năm"), ("is_weekend", "boolean", f"extract(isodow FROM {d}) >= 6", "Cuối tuần"),
                          ("is_holiday", "boolean", f"to_char({d}, 'MM-DD') IN ('01-01','04-30','05-01','09-02')", "Ngày lễ")]:
        t.raw(c, typ, e, cm)
    out.append(t.sql())
    provinces = ["Hà Nội", "TP. Hồ Chí Minh", "Đà Nẵng", "Hải Phòng", "Cần Thơ", "Bình Dương", "Đồng Nai", "Khánh Hòa", "Nghệ An", "Thanh Hóa",
                 "Quảng Ninh", "Bắc Ninh", "Lâm Đồng", "Thừa Thiên Huế", "Bà Rịa - Vũng Tàu", "Long An", "Kiên Giang", "Đắk Lắk", "Thái Nguyên", "Nam Định"]
    areas = ["Miền Bắc", "Miền Nam", "Miền Trung", "Miền Bắc", "Miền Nam", "Miền Nam", "Miền Nam", "Miền Trung", "Miền Trung", "Miền Bắc",
             "Miền Bắc", "Miền Bắc", "Miền Trung", "Miền Trung", "Miền Nam", "Miền Nam", "Miền Nam", "Miền Trung", "Miền Bắc", "Miền Bắc"]
    t = Table("core_dim_region", "[Dùng chung] Tỉnh/thành và vùng miền", len(provinces))
    t.pk = ["id"]
    arr_p = "ARRAY[" + ",".join(q(p) for p in provinces) + "]"
    arr_a = "ARRAY[" + ",".join(q(a) for a in areas) + "]"
    t.raw("id", "bigint", "g", "Khóa tỉnh/thành")
    t.raw("region_code", "text", "'T' || lpad(g::text, 2, '0')", "Mã tỉnh/thành")
    t.raw("province_name", "text", f"({arr_p})[g]", "Tên tỉnh/thành")
    t.raw("area", "text", f"({arr_a})[g]", "Vùng miền")
    t.raw("updated_at", "timestamp", "timestamp '2024-01-01'", "Thời điểm cập nhật gần nhất")
    out.append(t.sql())
    t = Table("core_dim_channel", "[Dùng chung] Kênh bán tổng", 4)
    t.pk = ["id"]
    t.raw("id", "bigint", "g", "Khóa kênh")
    t.raw("channel_name", "text", "(ARRAY['Cửa hàng','Website','Ứng dụng','Sàn TMĐT'])[g]", "Tên kênh")
    t.raw("updated_at", "timestamp", "timestamp '2024-01-01'", "Thời điểm cập nhật gần nhất")
    out.append(t.sql())
    t = Table("core_dim_currency", "[Dùng chung] Tiền tệ và tỉ giá quy đổi sang VND", 5)
    t.pk = ["id"]
    t.raw("id", "bigint", "g", "Khóa tiền tệ")
    t.raw("currency_code", "text", "(ARRAY['VND','USD','EUR','JPY','KRW'])[g]", "Mã tiền tệ ISO")
    t.raw("rate_to_vnd", "numeric(14,4)", "(ARRAY[1, 25400, 27500, 168, 18.5])[g]", "Tỉ giá sang VND")
    t.raw("updated_at", "timestamp", "timestamp '2026-01-01'", "Thời điểm cập nhật gần nhất")
    out.append(t.sql())
    t = Table("core_ref_country", "[Dùng chung] Mã quốc gia (bảng tham chiếu, không có khóa chính)", 6)
    t.raw("country_code", "text", "(ARRAY['VN','JP','KR','TH','US','CN'])[g]", "Mã quốc gia")
    t.raw("country_name", "text", "(ARRAY['Việt Nam','Nhật Bản','Hàn Quốc','Thái Lan','Hoa Kỳ','Trung Quốc'])[g]", "Tên quốc gia")
    out.append(t.sql())
    return "\n".join(out)


def entity(prefix: str, label: str, kind: str, name: str, tlabel: str, rows: int, cols: list, salt0: int) -> Table:
    t = Table(f"{prefix}_{kind}_{name}", f"[{label}] {tlabel}", rows)
    t.pk = ["id"]
    t.raw("id", "bigint", "g", f"Khóa {tlabel.lower()}")
    first_ts = None
    for i, (c, k, cm) in enumerate(cols):
        t.col(c, k, cm, salt0 + 10 * i, tlabel)
        if k == "ts" and first_ts is None:
            first_ts = c
    if kind == "dim":
        t.col("is_active", "bool", "Còn hoạt động", salt0 + 500)
        t.raw("created_at", "timestamp", f"timestamp '2023-01-01' + ({h(salt0 + 600)} % 700) * interval '1 day'", "Thời điểm tạo")
        t.raw("updated_at", "timestamp", f"timestamp '2023-01-01' + ({h(salt0 + 600)} % 700 + {h(salt0 + 700)} % 400) * interval '1 day'",
              "Thời điểm cập nhật gần nhất (cursor đồng bộ)")
    else:
        t.raw("updated_at", "timestamp", f"timestamp '2024-01-01' + ({h(salt0 + 10 * [c for c, _, _ in cols].index(first_ts))} % 1000 + {h(salt0 + 800)} % 10) * interval '1 day'"
              if first_ts else "timestamp '2024-06-01'", "Thời điểm cập nhật gần nhất (cursor đồng bộ)")
    return t


def domain(d: dict, idx: int) -> tuple[str, int]:
    p, label = d["p"], d["label"]
    parts: list[str] = [f"-- ===================== Miền {label} ({p}_*) =====================\n"]
    n = 0
    tables: list[Table] = []
    for j, (name, tl, rows, cols) in enumerate(d["dims"]):
        tables.append(entity(p, label, "dim", name, tl, rows, cols, idx * 1000 + j * 50))
    for j, (name, tl, rows, cols) in enumerate(d["facts"]):
        tables.append(entity(p, label, "fct", name, tl, rows, cols, idx * 1000 + 300 + j * 50))
    for t in tables:
        parts.append(t.sql())
        n += 1
    dims, facts = tables[:4], tables[4:]

    # staging: bản sao thô, cột ingest; bảng chẵn có khóa chính, bảng lẻ không (LVDA làm mới toàn bộ)
    for i, src in enumerate(dims + facts):
        short = src.name.split("_", 2)[2]
        st = Table(f"{p}_stg_{short}", f"[{label}] Staging thô của {src.name} (nạp từ hệ thống nguồn"
                   + ("" if i % 2 == 0 else ", không có khóa chính") + ")", min(src.rows, 3000))
        cols = COLS[src.name]
        for c, typ in cols:
            st.raw(c, typ, "", next(cm for cc, _, _, cm in src.cols if cc == c))
        st.raw("_source_file", "text", "", "Tệp nguồn đã nạp")
        st.raw("_loaded_at", "timestamp", "", "Thời điểm nạp vào staging")
        if i % 2 == 0:
            st.pk = ["id"]
        names = ", ".join(c for c, _ in cols)
        st.insert_sql = (f"INSERT INTO {SCHEMA}.{st.name} ({names}, _source_file, _loaded_at)\n"
                         f"SELECT {names}, 'erp_export_' || to_char(updated_at, 'YYYYMMDD') || '.csv', updated_at + interval '2 hours'\n"
                         f"FROM {SCHEMA}.{src.name} ORDER BY id LIMIT {st.rows};")
        parts.append(st.sql())
        n += 1

    # tổng hợp ngày cho mỗi fact, tháng cho 2 fact đầu
    for j, f in enumerate(facts):
        ts = next(c for c, typ in COLS[f.name] if typ == "timestamp" and c != "updated_at")
        fk = f.fks[0] if f.fks else None
        meas = next((c for c, typ in COLS[f.name] if typ.startswith("numeric(14")), None) or \
            next((c for c, typ in COLS[f.name] if typ == "integer"), None)
        for grain in ("day", "month") if j < 2 else ("day",):
            short = f.name.split("_", 2)[2]
            a = Table(f"{p}_agg_{short}_{'daily' if grain == 'day' else 'monthly'}",
                      f"[{label}] Tổng hợp {'theo ngày' if grain == 'day' else 'theo tháng'} từ {f.name}", 0)
            key = "report_date" if grain == "day" else "report_month"
            a.raw(key, "date", "", "Ngày báo cáo" if grain == "day" else "Tháng báo cáo (ngày đầu tháng)")
            a.pk = [key]
            if fk:
                a.raw(fk[0], "bigint", "", next(cm for cc, _, _, cm in f.cols if cc == fk[0]))
                a.pk.append(fk[0])
                a.fks.append(fk)
            a.raw("record_count", "bigint", "", "Số bản ghi")
            if meas:
                a.raw(f"total_{meas}", "numeric(18,2)", "", f"Tổng {next(cm for cc, _, _, cm in f.cols if cc == meas).lower()}")
            a.raw("updated_at", "timestamp", "", "Thời điểm tính lại gần nhất (cursor đồng bộ)")
            gcol = f"date_trunc('{grain}', {ts})::date"
            sel = [gcol] + ([fk[0]] if fk else []) + ["count(*)"] + ([f"sum({meas})"] if meas else []) + ["max(updated_at)"]
            a.insert_sql = (f"INSERT INTO {SCHEMA}.{a.name} ({', '.join(c for c, _, _, _ in a.cols)})\n"
                            f"SELECT {', '.join(sel)}\nFROM {SCHEMA}.{f.name}\nGROUP BY {gcol}{', ' + fk[0] if fk else ''};")
            parts.append(a.sql())
            n += 1

    # lịch sử SCD2 cho 2 dim đầu
    for dm in dims[:2]:
        short = dm.name.split("_", 2)[2]
        hs = Table(f"{p}_hist_{short}", f"[{label}] Lịch sử thay đổi (SCD loại 2) của {dm.name}", dm.rows * 2)
        hs.pk = ["id"]
        name_col = COLS[dm.name][2][0] if len(COLS[dm.name]) > 2 else COLS[dm.name][1][0]
        hs.raw("id", "bigint", "", "Khóa phiên bản")
        hs.raw(f"{short}_id", "bigint", "", f"Bản ghi gốc trong {dm.name}")
        hs.fks.append((f"{short}_id", dm.name))
        hs.raw(name_col, "text", "", "Giá trị thuộc tính tại phiên bản")
        hs.raw("valid_from", "timestamp", "", "Hiệu lực từ")
        hs.raw("valid_to", "timestamp", "", "Hiệu lực đến (NULL = hiện hành)")
        hs.raw("is_current", "boolean", "", "Phiên bản hiện hành")
        hs.raw("updated_at", "timestamp", "", "Thời điểm cập nhật gần nhất")
        hs.insert_sql = (f"INSERT INTO {SCHEMA}.{hs.name}\n"
                         f"SELECT (d.id - 1) * 2 + v, d.id, d.{name_col}::text || CASE WHEN v = 1 THEN ' (cũ)' ELSE '' END,\n"
                         f"       CASE WHEN v = 1 THEN d.created_at ELSE d.updated_at END, CASE WHEN v = 1 THEN d.updated_at END, v = 2, d.updated_at\n"
                         f"FROM {SCHEMA}.{dm.name} d CROSS JOIN generate_series(1, 2) AS v;")
        parts.append(hs.sql())
        n += 1

    # bảng mã tham chiếu: không có updated_at
    for rname, rlabel in d["refs"]:
        r = Table(f"{p}_ref_{rname}", f"[{label}] Bảng mã: {rlabel}", 8)
        r.pk = ["code"]
        r.raw("code", "text", f"upper('{rname[:3]}') || g", "Mã")
        r.raw("label_vi", "text", f"'{rlabel} ' || g", "Nhãn tiếng Việt")
        r.raw("sort_order", "integer", "g", "Thứ tự hiển thị")
        parts.append(r.sql())
        n += 1

    # nhật ký chỉ thêm dòng: cursor là id tăng dần
    au = Table(f"{p}_audit_log", f"[{label}] Nhật ký thay đổi dữ liệu (chỉ thêm dòng, cursor = id)", 3000)
    au.pk = ["id"]
    au.raw("id", "bigint", "g", "Số thứ tự")
    au.raw("table_name", "text", "(ARRAY[" + ",".join(q(t.name) for t in tables) + f"])[1 + ({h(idx + 9)} % {len(tables)})]", "Bảng bị thay đổi")
    au.col("action", "choice:INSERT|UPDATE|DELETE", "Thao tác", idx + 19)
    au.col("changed_by", "email:sys", "Tài khoản thực hiện (PII)", idx + 29)
    au.col("changed_at", "ts", "Thời điểm", idx + 39)
    parts.append(au.sql())
    n += 1

    # bảng đã ngừng dùng
    old = facts[0]
    short = old.name.split("_", 2)[2]
    dep = Table(f"{p}_fct_{short}_v1", f"[{label}] ĐÃ NGỪNG DÙNG từ 2025 — thay bằng {old.name}. Giữ lại để đối soát.", 500)
    for c, typ in COLS[old.name]:
        dep.raw(c, typ, "", next(cm for cc, _, _, cm in old.cols if cc == c))
    dep.pk = ["id"]
    names = ", ".join(c for c, _ in COLS[old.name])
    dep.insert_sql = f"INSERT INTO {SCHEMA}.{dep.name} ({names})\nSELECT {names} FROM {SCHEMA}.{old.name} ORDER BY id LIMIT 500;"
    parts.append(dep.sql())
    n += 1
    return "\n".join(parts), n


def readonly_role() -> str:
    pw = "Lvda_" + secrets.token_urlsafe(18).replace("-", "x").replace("_", "y")
    return f"""-- Role chỉ đọc cho LVDA. Chạy bằng user chủ database (vd. neondb_owner) SAU khi đã nạp warehouse.
-- Mật khẩu sinh ngẫu nhiên; đổi nếu muốn (Neon yêu cầu mật khẩu đủ mạnh).
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'lvda_ro') THEN
    CREATE ROLE lvda_ro LOGIN PASSWORD '{pw}' NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION;
  ELSE
    ALTER ROLE lvda_ro LOGIN PASSWORD '{pw}';  -- chạy lại thì đặt lại mật khẩu theo file này
  END IF;
  EXECUTE format('GRANT CONNECT ON DATABASE %I TO lvda_ro', current_database());
  EXECUTE format('REVOKE CREATE ON DATABASE %I FROM lvda_ro', current_database());
END $$;
GRANT USAGE ON SCHEMA {SCHEMA} TO lvda_ro;
REVOKE CREATE ON SCHEMA {SCHEMA} FROM lvda_ro;
GRANT SELECT ON ALL TABLES IN SCHEMA {SCHEMA} TO lvda_ro;
ALTER DEFAULT PRIVILEGES IN SCHEMA {SCHEMA} GRANT SELECT ON TABLES TO lvda_ro;

-- Kiểm tra: phải ra lvda_ro | f | f
SELECT current_user AS chay_boi, has_schema_privilege('lvda_ro', '{SCHEMA}', 'CREATE') AS ro_tao_duoc_bang,
       has_table_privilege('lvda_ro', '{SCHEMA}.sales_fct_order', 'INSERT') AS ro_ghi_duoc;
-- Chuỗi kết nối cho LVDA (thay HOST và DBNAME, dùng endpoint KHÔNG có "-pooler"):
--   postgresql://lvda_ro:{pw}@HOST/DBNAME?sslmode=require      schema: {SCHEMA}
"""


def changes() -> str:
    return f"""-- Tạo thay đổi ở nguồn để thử đồng bộ tăng dần của LVDA. Chạy bằng user chủ database, chạy lại bao nhiêu lần cũng được.
-- 1) Cập nhật ~1% dòng của mọi bảng dim/fct (đổi updated_at về hiện tại)
DO $$
DECLARE r record; k int := (random() * 96)::int;
BEGIN
  FOR r IN SELECT c.table_name FROM information_schema.columns c
           JOIN information_schema.tables t USING (table_schema, table_name)
           WHERE c.table_schema = '{SCHEMA}' AND c.column_name = 'updated_at' AND t.table_type = 'BASE TABLE'
             AND (c.table_name LIKE '%\\_dim\\_%' OR c.table_name LIKE '%\\_fct\\_%') AND c.table_name NOT LIKE '%\\_v1'
  LOOP
    EXECUTE format('UPDATE {SCHEMA}.%I SET updated_at = now() WHERE id %% 97 = %s', r.table_name, k);
  END LOOP;
END $$;

-- 2) Đổi giá vài sản phẩm, thêm 50 đơn bán mới kèm dòng đơn
UPDATE {SCHEMA}.merch_dim_product SET list_price = round(list_price * 1.05, 2), updated_at = now() WHERE id <= 20;
WITH m AS (SELECT max(id) AS mx FROM {SCHEMA}.sales_fct_order)
INSERT INTO {SCHEMA}.sales_fct_order (id, customer_id, store_id, salesperson_id, channel_id, ordered_at, order_total, status, updated_at)
SELECT m.mx + g, 1 + g * 37 % 5000, 1 + g % 120, 1 + g % 900, 1 + g % 20, now(), 150000 + g * 1000, 'Mới', now()
FROM m, generate_series(1, 50) AS g;
WITH o AS (SELECT id FROM {SCHEMA}.sales_fct_order ORDER BY id DESC LIMIT 50), m AS (SELECT max(id) AS mx FROM {SCHEMA}.sales_fct_order_line)
INSERT INTO {SCHEMA}.sales_fct_order_line (id, order_id, product_id, line_created_at, quantity, unit_price, discount_amount, updated_at)
SELECT m.mx + row_number() OVER (), o.id, 1 + o.id % 2000, now(), 2, 75000, 0, now() FROM o, m;

-- 3) Xóa một phiếu CSKH (đồng bộ tăng dần không thấy dòng bị xóa: LVDA sẽ báo bản sao nhiều dòng hơn nguồn)
DELETE FROM {SCHEMA}.cs_fct_callback WHERE id = (SELECT max(id) FROM {SCHEMA}.cs_fct_callback);
"""


def main() -> None:
    OUT.mkdir(exist_ok=True)
    for f in OUT.glob("*.sql"):
        f.unlink()
    files = [("00_schema_and_core.sql", core(), 5)]
    for i, d in enumerate(DOMAINS, start=1):
        body, n = domain(d, i)
        files.append((f"{i:02d}_{d['p']}.sql", body, n))
    total = 0
    with open(OUT / "warehouse_all.sql", "w", encoding="utf-8") as allf:
        allf.write("-- Warehouse mẫu Tập đoàn bán lẻ VN. Chạy: psql \"<chuỗi kết nối chủ database>\" -f warehouse_all.sql\n"
                   "SET client_encoding = 'UTF8';\n\n")
        for name, body, n in files:
            (OUT / name).write_text("SET client_encoding = 'UTF8';\n" + body, encoding="utf-8")
            allf.write(body + "\n")
            total += n
    (OUT / "90_readonly_role.sql").write_text(readonly_role(), encoding="utf-8")
    (OUT / "91_changes.sql").write_text(changes(), encoding="utf-8")
    rows = sum(ROWS.values())
    print(f"{total} bảng, ~{rows:,} dòng sinh trực tiếp (chưa tính bảng tổng hợp) → {OUT}")
    for name, _, n in files:
        print(f"  {name:28s} {n:3d} bảng  {(OUT / name).stat().st_size / 1024:6.1f} KB")


if __name__ == "__main__":
    main()
