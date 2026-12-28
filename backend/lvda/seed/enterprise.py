"""Warehouse giả lập "Bán lẻ đa kênh" khoảng 500 bảng, để thử danh mục và lineage ở quy mô doanh nghiệp.

- ent_raw: 200 bảng nguồn (10 miền × 7 thực thể × 3 hệ thống ERP/POS/WEB, bớt một mỗi miền).
- ent_stg: 160 view làm sạch, mỗi view đọc một bảng raw.
- ent_mart: 140 view: fct_* ghép thực thể với thực thể cha (có khi khác miền) và agg_*_daily tổng hợp theo ngày.

Dữ liệu (_fill): mỗi bảng có bộ sinh ngẫu nhiên riêng gieo theo tên bảng (SEED), nên chạy lại ra đúng dữ liệu cũ. Hình
dạng giống thật để bộ đánh giá phân biệt được bảng: số dòng khác nhau theo bảng và hệ thống, số tiền lệch phải (log-normal,
trung vị riêng mỗi bảng), tần suất trạng thái/kênh/thành phố không đều, thiếu giá trị ở các cột hay thiếu, khóa ngoại lệch
(một cha nhiều con: join ngây thơ sẽ nhân dòng), ngày 2023-01-01..2026-11-30 có tăng trưởng và mùa vụ (Tết, 11.11, 12.12),
dòng con sinh sau dòng cha. Khoảng 0,3 triệu dòng.

Lineage không ghi sẵn ở đâu cả: catalog đọc định nghĩa view từ Postgres rồi tự parse (lvda.catalog.build_snapshot).
Chạy riêng: python -m lvda.seed.enterprise (bootstrap cũng gọi, bỏ qua nếu đã có).
Sinh lại dữ liệu (giữ bảng, view, quyền, catalog, mô tả): python -m lvda.seed.enterprise --reseed
"""

from __future__ import annotations

import math
import random
import sys
import time
import unicodedata
from datetime import date, datetime, timedelta
from collections.abc import Iterator
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from lvda import config

DB_NAME = "Bán lẻ đa kênh (500 bảng)"
SCHEMAS = ["ent_raw", "ent_stg", "ent_mart"]
SOURCES = ["erp", "pos", "web"]

DOMAINS: dict[str, tuple[str, list[str]]] = {
    "sales": ("Bán hàng", ["orders", "order_lines", "invoices", "invoice_lines", "returns", "quotes", "discounts"]),
    "customer": ("Khách hàng", ["accounts", "contacts", "addresses", "segments", "loyalty_points", "consents", "feedback"]),
    "product": ("Sản phẩm", ["items", "categories", "brands", "prices", "bundles", "attributes", "reviews"]),
    "inventory": ("Kho", ["stock_levels", "warehouses", "movements", "adjustments", "transfers", "counts", "reservations"]),
    "finance": ("Tài chính", ["payments", "refunds", "ledger_entries", "payables", "receivables", "taxes", "fx_rates"]),
    "marketing": ("Marketing", ["campaigns", "ad_spend", "impressions", "clicks", "coupons", "emails", "leads"]),
    "logistics": ("Vận chuyển", ["shipments", "shipment_events", "carriers", "routes", "deliveries", "packages", "rates"]),
    "hr": ("Nhân sự", ["employees", "departments", "shifts", "payroll", "attendance", "positions", "trainings"]),
    "support": ("Chăm sóc khách hàng", ["tickets", "ticket_events", "agents", "sla_policies", "csat_surveys", "chats", "macros"]),
    "web": ("Website & app", ["sessions", "page_views", "events", "carts", "searches", "devices", "app_installs"]),
}
# Thực thể chính của một số miền trỏ sang miền khác (đơn hàng → tài khoản khách, thanh toán → đơn hàng, …)
CROSS = {"sales": ("customer", "accounts"), "finance": ("sales", "orders"), "logistics": ("sales", "orders"),
         "support": ("customer", "accounts"), "web": ("customer", "accounts"), "marketing": ("customer", "accounts"),
         "inventory": ("product", "items")}
ATTRS = {
    "sales": ["amount", "quantity", "unit_price", "currency", "channel", "note"],
    "customer": ["name", "email", "phone", "address_line", "city", "country", "score"],
    "product": ["name", "sku", "category", "unit_price", "score", "note"],
    "inventory": ["sku", "quantity", "city", "note", "category"],
    "finance": ["amount", "currency", "channel", "note", "country"],
    "marketing": ["amount", "channel", "name", "score", "email"],
    "logistics": ["amount", "city", "country", "quantity", "note"],
    "hr": ["name", "email", "phone", "address_line", "amount", "city"],
    "support": ["channel", "score", "email", "note", "name"],
    "web": ["channel", "city", "country", "score", "note"],
}
TYPES = {"amount": "numeric(12,2)", "unit_price": "numeric(12,2)", "quantity": "integer", "score": "integer"}
PII = {"email", "phone", "address_line"}
# miền có tên người (khách, nhân viên, nhân viên CSKH): cột name của các miền này và cột tên cha ghép vào mart là dữ liệu
# cá nhân (chủ sở hữu, 24/12/2026); tên sản phẩm, tên chiến dịch thì không
PERSON_DOMAINS = {"customer", "hr", "support"}
# thực thể của miền khác mà mỗi dòng là một người hoặc gắn với đúng một người (khách tiềm năng, người nhận email, người
# viết đánh giá): cột name của chúng cũng là tên người (rà soát 25/12/2026); tên chiến dịch, quảng cáo, coupon, sản phẩm thì không
PERSON_ENTITIES = {("marketing", "leads"), ("marketing", "emails"), ("product", "reviews")}
NUMERIC = ("amount", "unit_price", "quantity", "score", "line_total")
DUPLICATE_KEY_TABLE = "ent_raw.inventory_counts_pos"  # cố ý để khóa trùng, cho danh mục có "khóa lỗi" thật

COL_VI = {
    "id": "Khóa của dòng trong hệ thống nguồn", "created_at": "Thời điểm tạo bản ghi", "created_date": "Ngày tạo",
    "updated_at": "Thời điểm cập nhật gần nhất", "status": "Trạng thái", "amount": "Số tiền (VND)",
    "unit_price": "Đơn giá (VND)", "quantity": "Số lượng", "score": "Điểm", "currency": "Loại tiền", "channel": "Kênh",
    "name": "Tên", "email": "Email, dữ liệu cá nhân", "phone": "Số điện thoại, dữ liệu cá nhân",
    "address_line": "Địa chỉ, dữ liệu cá nhân", "city": "Thành phố", "country": "Quốc gia", "sku": "Mã hàng",
    "category": "Nhóm", "note": "Ghi chú tự do", "line_total": "Thành tiền = số lượng × đơn giá",
    "row_count": "Số dòng trong ngày", "total_amount": "Tổng số tiền trong ngày",
}


def singular(word: str) -> str:
    if word.endswith("ies"):
        return word[:-3] + "y"
    if word.endswith("es") and word[:-2].endswith(("ss", "x", "ch", "sh")):
        return word[:-2]
    return word[:-1] if word.endswith("s") else word


def plan() -> dict[str, Any]:
    """Toàn bộ bảng, view và metadata, tính thuần (không chạm DB) để test được."""
    raw: dict[str, list[tuple[str, str]]] = {}
    views: dict[str, str] = {}
    meta: dict[str, Any] = {"grains": {}, "relationships": [], "pii": [], "deprecated": [], "domains": {},
                            "allowed_schemas": SCHEMAS}
    descriptions: dict[str, str] = {}
    stg_cols: dict[str, list[str]] = {}
    for d, (label, ents) in DOMAINS.items():
        meta["domains"][d] = {"label": label}
        parent = ents[0]
        parent_fk = f"{singular(parent)}_id"
        combos = [(e, s) for s in SOURCES for e in ents][:20]
        stg_combos = combos[:16]  # đủ ERP và POS cho cả 7 thực thể, cộng 2 bảng WEB
        for e, s in combos:
            name = f"ent_raw.{d}_{e}_{s}"
            cols = [("id", "bigint"), ("created_at", "timestamp"), ("updated_at", "timestamp"), ("status", "text")]
            if e != parent:
                cols.append((parent_fk, "bigint"))
            elif d in CROSS:
                cols.append((f"{singular(CROSS[d][1])}_id", "bigint"))
            rng = random.Random(name)
            pool = ATTRS[d]
            picked = sorted(rng.sample(range(len(pool)), rng.randint(3, min(6, len(pool)))))
            cols += [(pool[i], TYPES.get(pool[i], "text")) for i in picked]
            raw[name] = cols
            meta["grains"][name] = ["id"]
            meta["pii"] += [f"{name}.{c}" for c, _ in cols
                            if c in PII or (c == "name" and (d in PERSON_DOMAINS or (d, e) in PERSON_ENTITIES))]
            if e != parent and (parent, s) in combos:
                meta["relationships"].append({"child": name, "parent": f"ent_raw.{d}_{parent}_{s}",
                                              "keys": [f"{name}.{parent_fk}", f"ent_raw.{d}_{parent}_{s}.id"]})
            descriptions[name] = f"Bảng gốc {e.replace('_', ' ')} của miền {label}, nạp nguyên trạng từ hệ thống {s.upper()}."
            for c, _ in cols:
                descriptions[f"{name}.{c}"] = COL_VI.get(c) or f"Mã {c[:-3].replace('_', ' ')}"

        stg_of: dict[str, str] = {}
        for e, s in stg_combos:
            src, name = f"ent_raw.{d}_{e}_{s}", f"ent_stg.stg_{d}_{e}_{s}"
            key = f"{singular(e)}_id"
            names = [c for c, _ in raw[src]]
            select = [f"r.id AS {key}", "r.created_at::date AS created_date", "r.updated_at", "lower(r.status) AS status"]
            select += [f"r.{c}" for c in names[4:]]
            if "quantity" in names and "unit_price" in names:
                select.append("r.quantity * r.unit_price AS line_total")
            views[name] = "SELECT " + ",\n       ".join(select) + f"\nFROM {src} AS r\nWHERE r.status <> 'deleted'"
            out = [key, "created_date", "updated_at", "status", *names[4:]] + (["line_total"] if "line_total" in views[name] else [])
            stg_cols[name] = out
            stg_of.setdefault(e, name)
            meta["grains"][name] = [key]
            meta["pii"] += [f"{name}.{c}" for c in out
                            if c in PII or (c == "name" and (d in PERSON_DOMAINS or (d, e) in PERSON_ENTITIES))]
            descriptions[name] = f"Bản làm sạch của {src.split('.')[1]}: đổi tên khóa, bỏ dòng đã xóa, chuẩn hoá trạng thái."
            for c in out:
                descriptions[f"{name}.{c}"] = COL_VI.get(c) or f"Mã {c[:-3].replace('_', ' ')}"
        meta["_stg_of"] = {**meta.get("_stg_of", {}), **{f"{d}.{e}": v for e, v in stg_of.items()}}

    # mart: cần stg của mọi miền (khóa khác miền), nên dựng sau cùng
    stg_of_all: dict[str, str] = meta.pop("_stg_of")
    for d, (label, ents) in DOMAINS.items():
        parent = ents[0]
        for e in ents:
            s_name = stg_of_all[f"{d}.{e}"]
            key = f"{singular(e)}_id"
            cols = stg_cols[s_name]
            if e != parent:
                p_name, fk, p_label = stg_of_all[f"{d}.{parent}"], f"{singular(parent)}_id", singular(parent)
            elif d in CROSS:
                p_name, fk, p_label = stg_of_all[f"{CROSS[d][0]}.{CROSS[d][1]}"], f"{singular(CROSS[d][1])}_id", singular(CROSS[d][1])
            else:
                p_name = fk = p_label = ""
            select = [f"s.{key}", "s.created_date", "s.status"] + [f"s.{c}" for c in cols if c in NUMERIC]
            if p_name and fk in cols:
                p_cols = stg_cols[p_name]
                select += [f"p.created_date AS {p_label}_created_date", f"p.status AS {p_label}_status"]
                select += [f"p.{c} AS {p_label}_{c}" for c in p_cols if c in ("channel", "city", "name", "category")][:1]
                if select[-1] == f"p.name AS {p_label}_name" and p_name.split(".")[1].split("_")[1] in PERSON_DOMAINS:
                    meta["pii"].append(f"ent_mart.fct_{d}_{e}.{p_label}_name")
                join = f"\nLEFT JOIN {p_name} AS p ON p.{fk} = s.{fk}"
                meta["relationships"].append({"child": s_name, "parent": p_name, "keys": [f"{s_name}.{fk}", f"{p_name}.{fk}"]})
            else:
                join = ""
            fct = f"ent_mart.fct_{d}_{e}"
            views[fct] = "SELECT " + ",\n       ".join(select) + f"\nFROM {s_name} AS s{join}"
            meta["grains"][fct] = [key]
            descriptions[fct] = f"Bảng sự kiện {e.replace('_', ' ')} của miền {label}" + (f", ghép thông tin {p_label}." if join else ".")
            for expr in select:
                alias = expr.rsplit(" AS ", 1)[-1].split(".")[-1]
                base = alias.removeprefix(f"{p_label}_") if p_label and alias.startswith(f"{p_label}_") and alias != fk else alias
                text = COL_VI.get(base) or f"Mã {base[:-3].replace('_', ' ')}"
                descriptions[f"{fct}.{alias}"] = f"{text} (của {p_label})" if base != alias else text

            agg = f"ent_mart.agg_{d}_{e}_daily"
            measures = ["count(*) AS row_count"] + (["sum(s.amount) AS total_amount"] if "amount" in cols else [])
            views[agg] = ("SELECT s.created_date, s.status, " + ", ".join(measures) +
                          f"\nFROM {s_name} AS s\nGROUP BY s.created_date, s.status")
            meta["grains"][agg] = ["created_date", "status"]
            descriptions[agg] = f"Tổng hợp {e.replace('_', ' ')} theo ngày và trạng thái."
            for c in ("created_date", "status", "row_count", *(["total_amount"] if "amount" in cols else [])):
                descriptions[f"{agg}.{c}"] = COL_VI[c]
        meta["deprecated"] += [f"ent_raw.{d}_{ents[-1]}_pos", f"ent_mart.agg_{d}_{ents[-1]}_daily"]
    return {"raw": raw, "views": views, "meta": meta, "descriptions": descriptions}


# ------------------------------------------------------------------ dữ liệu: bộ sinh có gieo hạt theo từng bảng
SEED = 20261223
START = date(2023, 1, 1)
END = date(2026, 11, 30)  # ngày cuối có dữ liệu
END_TS = datetime(2026, 11, 30, 23, 59, 59)
SOURCE_SCALE = {"erp": 1.0, "pos": 0.55, "web": 0.35}
# số dòng bảng thực thể chính (ERP) của mỗi miền; POS/WEB nhỏ hơn theo SOURCE_SCALE
PARENT_ROWS = {"customer": 1500, "product": 450, "sales": 3200, "inventory": 700, "finance": 3000, "marketing": 140,
               "logistics": 2600, "hr": 320, "support": 1700, "web": 2800}
# số dòng con trên mỗi dòng cha (trung bình): > 1 là quan hệ một-nhiều thật
CHILD_FACTOR = {
    "sales": {"order_lines": 2.6, "invoices": 0.95, "invoice_lines": 2.4, "returns": 0.12, "quotes": 0.5, "discounts": 0.3},
    "customer": {"contacts": 1.3, "addresses": 1.4, "segments": 1.0, "loyalty_points": 3.0, "consents": 1.1, "feedback": 0.4},
    "product": {"categories": 1.0, "brands": 1.0, "prices": 2.0, "bundles": 0.3, "attributes": 3.0, "reviews": 4.0},
    "inventory": {"warehouses": 0.5, "movements": 4.0, "adjustments": 0.8, "transfers": 1.0, "counts": 1.5, "reservations": 1.2},
    "finance": {"refunds": 0.08, "ledger_entries": 2.5, "payables": 0.6, "receivables": 0.7, "taxes": 1.0, "fx_rates": 0.2},
    "marketing": {"ad_spend": 6.0, "impressions": 18.0, "clicks": 10.0, "coupons": 3.0, "emails": 8.0, "leads": 4.0},
    "logistics": {"shipment_events": 3.5, "carriers": 0.3, "routes": 1.0, "deliveries": 0.95, "packages": 1.4, "rates": 0.5},
    "hr": {"departments": 0.2, "shifts": 6.0, "payroll": 8.0, "attendance": 10.0, "positions": 1.0, "trainings": 1.5},
    "support": {"ticket_events": 3.0, "agents": 0.1, "sla_policies": 0.05, "csat_surveys": 0.6, "chats": 1.5, "macros": 0.1},
    "web": {"page_views": 6.0, "events": 4.0, "carts": 0.4, "searches": 1.5, "devices": 0.5, "app_installs": 0.2},
}
# giờ trễ trung bình của dòng con so với dòng cha (dòng đơn gần như cùng lúc với đơn, trả hàng vài ngày sau…)
DELAY_H = {"order_lines": 0.05, "invoices": 6, "invoice_lines": 6, "returns": 240, "quotes": -48, "payments": 2, "refunds": 300,
           "shipments": 30, "shipment_events": 40, "deliveries": 72, "ticket_events": 30, "csat_surveys": 96, "page_views": 0.3,
           "events": 0.3, "carts": 0.5, "searches": 0.2, "clicks": 48, "impressions": 24}
# trung vị số tiền (VND) theo (miền, thực thể); mỗi bảng còn nhân thêm một hệ số riêng
AMOUNT_MEDIAN = {
    ("sales", "invoices"): 1_200_000, ("sales", "invoice_lines"): 450_000, ("sales", "order_lines"): 400_000,
    ("sales", "returns"): 650_000, ("sales", "quotes"): 900_000, ("finance", "payments"): 1_150_000,
    ("finance", "refunds"): 480_000, ("finance", "ledger_entries"): 2_500_000, ("finance", "payables"): 18_000_000,
    ("finance", "receivables"): 9_000_000, ("finance", "taxes"): 110_000, ("finance", "fx_rates"): 3_000_000,
    ("marketing", "campaigns"): 60_000_000, ("marketing", "ad_spend"): 2_400_000, ("marketing", "impressions"): 150_000,
    ("marketing", "clicks"): 90_000, ("marketing", "coupons"): 120_000, ("marketing", "emails"): 40_000,
    ("marketing", "leads"): 250_000, ("logistics", "shipments"): 32_000, ("logistics", "shipment_events"): 15_000,
    ("logistics", "carriers"): 5_000_000, ("logistics", "routes"): 800_000, ("logistics", "packages"): 28_000,
    ("logistics", "rates"): 30_000, ("hr", "payroll"): 13_500_000, ("hr", "shifts"): 420_000,
    ("hr", "departments"): 85_000_000, ("hr", "trainings"): 3_200_000, ("hr", "employees"): 12_000_000,
    ("hr", "attendance"): 150_000, ("hr", "positions"): 15_000_000,
}
TET = [date(2023, 1, 22), date(2024, 2, 10), date(2025, 1, 29), date(2026, 2, 17)]
DOMAIN_ORDER = ["customer", "product", "sales", "hr", "inventory", "finance", "marketing", "logistics", "support", "web"]
STATUSES = ["active", "closed", "pending"]
CITIES = [("TP.HCM", 34), ("Hà Nội", 30), ("Đà Nẵng", 9), ("Hải Phòng", 7), ("Cần Thơ", 6), ("Biên Hòa", 5),
          ("Nha Trang", 5), ("Huế", 4)]
CHANNELS = {"erp": [("online", 50), ("cửa hàng", 30), ("app", 20)], "pos": [("cửa hàng", 75), ("online", 10), ("app", 15)],
            "web": [("online", 62), ("app", 38)]}
COUNTRIES = [("VN", 96), ("SG", 2), ("TH", 1), ("US", 1)]
CATEGORIES = [("Điện thoại", 18), ("Thời trang nữ", 15), ("Thời trang nam", 11), ("Mỹ phẩm", 12), ("Gia dụng", 10),
              ("Laptop", 7), ("Phụ kiện", 9), ("Thực phẩm", 8), ("Sách", 4), ("Đồ chơi", 3), ("Thể thao", 3)]
PRODUCT_BASE = {
    "Điện thoại": ["Điện thoại Galaxy", "Điện thoại Redmi", "Điện thoại Oppo Reno", "Điện thoại Vivo Y"],
    "Thời trang nữ": ["Váy liền thân", "Áo sơ mi nữ", "Chân váy xếp ly", "Áo khoác nữ"],
    "Thời trang nam": ["Áo thun nam", "Quần jean nam", "Áo polo nam", "Quần kaki nam"],
    "Mỹ phẩm": ["Kem chống nắng", "Son môi lì", "Sữa rửa mặt", "Serum dưỡng da"],
    "Gia dụng": ["Nồi chiên không dầu", "Máy xay sinh tố", "Bình giữ nhiệt", "Chảo chống dính"],
    "Laptop": ["Laptop văn phòng", "Laptop gaming", "Laptop mỏng nhẹ"],
    "Phụ kiện": ["Tai nghe bluetooth", "Sạc dự phòng", "Ốp lưng", "Cáp sạc nhanh"],
    "Thực phẩm": ["Cà phê rang xay", "Trà xanh túi lọc", "Hạt điều rang muối", "Mật ong rừng"],
    "Sách": ["Sách kỹ năng", "Truyện tranh", "Sách thiếu nhi"],
    "Đồ chơi": ["Bộ xếp hình", "Xe điều khiển", "Búp bê"],
    "Thể thao": ["Thảm yoga", "Giày chạy bộ", "Bình nước thể thao"],
}
VARIANTS = ["Classic", "Pro", "Lite", "Plus", "Mini", "Max", "Air", "S", "2024", "2025", "Đen", "Trắng", "Xanh", "Hồng"]
HO = [("Nguyễn", 38), ("Trần", 11), ("Lê", 9), ("Phạm", 7), ("Hoàng", 5), ("Huỳnh", 5), ("Phan", 4), ("Vũ", 4), ("Võ", 4),
      ("Đặng", 2), ("Bùi", 2), ("Đỗ", 2), ("Hồ", 2), ("Ngô", 2), ("Dương", 1), ("Lý", 1)]
DEM = ["Văn", "Thị", "Minh", "Ngọc", "Thanh", "Quốc", "Hoàng", "Thu", "Gia", "Anh", "Hữu", "Đức", "Thùy", "Bảo"]
TEN = ["An", "Bình", "Châu", "Dũng", "Giang", "Hà", "Hải", "Hạnh", "Hiếu", "Hoa", "Hùng", "Hương", "Khánh", "Lan", "Linh",
       "Long", "Mai", "Minh", "Nam", "Ngân", "Nhung", "Phong", "Phúc", "Quân", "Quỳnh", "Sơn", "Tâm", "Thảo", "Trang",
       "Trung", "Tú", "Tuấn", "Vy", "Yến"]
CAMPAIGNS = ["Siêu sale 11.11", "Sale 12.12", "Tết sum vầy", "Ngày đôi 9.9", "Ngày đôi 10.10", "Black Friday",
             "Back to school", "Quốc tế phụ nữ 8.3", "Valentine", "Hè rực rỡ", "Sinh nhật cửa hàng", "Flash sale cuối tuần"]
STREETS = ["Nguyễn Trãi", "Lê Lợi", "Trần Hưng Đạo", "Hai Bà Trưng", "Lý Thường Kiệt", "Điện Biên Phủ",
           "Cách Mạng Tháng Tám", "Phan Đình Phùng", "Nguyễn Huệ", "Võ Văn Tần", "Láng Hạ", "Kim Mã"]
NOTES = ["giao giờ hành chính", "khách VIP", "đã gọi xác nhận", "đổi size", "hàng dễ vỡ", "thanh toán khi nhận",
         "khách hẹn lại", "ưu tiên xử lý", "đã đối soát", "chờ duyệt", "lỗi đồng bộ", "nhập tay"]
SKUS = [f"SKU-{10000 + i}" for i in range(900)]
NULL_SHARE = {"note": 0.8, "email": 0.1, "phone": 0.12, "address_line": 0.08, "city": 0.04, "country": 0.03,
              "channel": 0.02, "category": 0.03, "sku": 0.01, "name": 0.01}


def _weighted(rng: random.Random, pairs: list[tuple[str, int]], spread: float = 0.5) -> tuple[list[str], list[float]]:
    """Tần suất riêng của một bảng: trọng số chung nhân hệ số ngẫu nhiên, nên mỗi bảng lệch một kiểu."""
    vals = [v for v, _ in pairs]
    ws = [w * rng.uniform(1 - spread, 1 + spread) for _, w in pairs]
    return vals, ws


def _calendar() -> tuple[list[date], list[float]]:
    """Trọng số mỗi ngày: cuối tuần, tháng cao điểm, trước Tết tăng, nghỉ Tết giảm, ngày đôi 9.9–12.12."""
    days, ws = [], []
    d = START
    while d <= END:
        w = 1.12 if d.weekday() >= 5 else 1.0
        w *= {11: 1.25, 12: 1.3, 1: 1.1, 6: 0.9, 7: 0.9}.get(d.month, 1.0)
        for t in TET:
            gap = (d - t).days
            w *= 1.6 if -14 <= gap <= -1 else 0.4 if 0 <= gap <= 4 else 1.0
        if d.month == d.day and d.month >= 9:
            w *= 2.5
        days.append(d)
        ws.append(w)
        d += timedelta(days=1)
    return days, ws


_CAL = _calendar()
_HOURS = [1, 1, 1, 1, 1, 2, 3, 5, 8, 9, 9, 8, 7, 7, 8, 8, 8, 8, 9, 11, 12, 11, 8, 4]


def _ascii(s: str) -> str:
    return unicodedata.normalize("NFKD", s.replace("đ", "d").replace("Đ", "D")).encode("ascii", "ignore").decode()


def _person(rng: random.Random) -> str:
    ho = rng.choices([h for h, _ in HO], [w for _, w in HO])[0]
    return f"{ho} {rng.choice(DEM)} {rng.choice(TEN)}"


def _geometric(rng: random.Random, p: float) -> int:
    return int(math.log(1 - rng.random()) / math.log(1 - p))


def _money(rng: random.Random, median: float, sigma: float) -> int:
    return int(max(1000, min(5e9, round(rng.lognormvariate(math.log(median), sigma), -3))))


def _product_names() -> list[tuple[str, str]]:
    """(tên, nhóm) cố định cho toàn warehouse: mọi tổ hợp tên gốc × biến thể (560 tên), xếp theo một thứ tự gieo hạt."""
    out = [(f"{base} {v}", cat) for cat, bases in PRODUCT_BASE.items() for base in bases for v in VARIANTS]
    random.Random(f"{SEED}:products").shuffle(out)
    return out


_PRODUCTS = _product_names()


def _zipf(key: str, n: int, a: float) -> tuple[list[int], list[float]]:
    """Một thứ tự cố định của n phần tử và trọng số tích lũy kiểu Zipf (dùng chung mọi bảng: mã hàng hay bán chạy là một)."""
    order = list(range(n))
    random.Random(f"{SEED}:{key}").shuffle(order)
    cum, acc = [], 0.0
    for r in range(n):
        acc += 1 / (r + 1) ** a
        cum.append(acc)
    return order, cum


_SKU_ZIPF = _zipf("skus", len(SKUS), 0.9)
_PRODUCT_ZIPF = _zipf("product_names", len(_PRODUCTS), 0.8)
INHERIT = {"product": ("sku", "name", "category"), "inventory": ("sku", "category", "city"), "logistics": ("city",)}
DISCOUNTS = ([0.0, 0.05, 0.1, 0.2], [70, 12, 12, 6])


class _Table:
    """Tham số riêng của một bảng: số dòng, phân phối, độ lệch khóa ngoại; dòng sinh theo thứ tự id."""

    def __init__(self, name: str, domain: str, entity: str, source: str, rng: random.Random) -> None:
        self.name, self.domain, self.entity, self.source, self.rng = name, domain, entity, source, rng
        dele = rng.uniform(0.03, 0.08)
        st = [0.58 * rng.uniform(0.6, 1.5), 0.25 * rng.uniform(0.6, 1.5), 0.12 * rng.uniform(0.6, 1.5)]
        self.status_w = [x / sum(st) * (1 - dele) for x in st] + [dele]
        self.mixed_case = source == "pos"  # POS ghi trạng thái không thống nhất chữ hoa/thường (ent_stg chuẩn hoá bằng lower)
        self.growth = rng.uniform(0.4, 2.2)
        cum, acc = [], 0.0
        n_days = len(_CAL[0])
        for i, w in enumerate(_CAL[1]):
            acc += w * (1 + self.growth * i / n_days)
            cum.append(acc)
        self.day_cum = cum
        self.amount_median = AMOUNT_MEDIAN.get((domain, entity), 500_000) * rng.uniform(0.6, 1.6)
        self.amount_sigma = rng.uniform(0.55, 1.0)
        self.price_median = 280_000 * rng.uniform(0.5, 2.0)
        self.price_sigma = rng.uniform(0.6, 1.0)
        self.qty_p = rng.uniform(0.35, 0.65)
        self.score_w = [w * rng.uniform(0.6, 1.4) for w in (0.05, 0.07, 0.15, 0.33, 0.40)]
        self.score_mean = rng.uniform(35, 70)
        self.cities = _weighted(rng, CITIES)
        self.channels = _weighted(rng, CHANNELS[source], 0.3)
        self.categories = _weighted(rng, CATEGORIES)
        self.fk_skew = rng.uniform(0.3, 0.9)

    def ts(self) -> datetime:
        d = self.rng.choices(_CAL[0], cum_weights=self.day_cum)[0]
        h = self.rng.choices(range(24), _HOURS)[0]
        return datetime(d.year, d.month, d.day, h, self.rng.randrange(60), self.rng.randrange(60))

    def fk_sampler(self, n_parent: int, k: int) -> list[int | None]:
        """k khóa ngoại về id 1..n_parent, lệch theo kiểu Zipf (vài cha có rất nhiều con, vài cha không có)."""
        ids = list(range(1, n_parent + 1))
        self.rng.shuffle(ids)
        ws = [1 / (r + 1) ** self.fk_skew for r in range(n_parent)]
        picks: list[int | None] = list(self.rng.choices(ids, ws, k=k))
        for i in range(k):
            if self.rng.random() < 0.01:
                picks[i] = None
        return picks

    def value(self, col: str, typ: str, created: datetime) -> Any:
        rng = self.rng
        if col in NULL_SHARE and col != "email" and rng.random() < NULL_SHARE[col]:
            return None
        if col == "status":
            s = rng.choices(STATUSES + ["deleted"], self.status_w)[0]
            if self.mixed_case and s != "deleted" and rng.random() < 0.12:
                s = s.upper() if rng.random() < 0.5 else s.capitalize()
            return s
        if col == "amount":
            return _money(rng, self.amount_median, self.amount_sigma)
        if col == "unit_price":
            return _money(rng, self.price_median, self.price_sigma)
        if col == "quantity":
            if self.domain == "inventory":
                return 0 if rng.random() < 0.03 else max(1, int(rng.lognormvariate(math.log(40), 0.9)))
            if self.domain == "logistics":
                return 1 + min(11, _geometric(rng, 0.6))
            return 1 + min(29, _geometric(rng, self.qty_p))
        if col == "score":
            if self.entity == "loyalty_points":
                return int(rng.lognormvariate(math.log(300), 1.0))
            if self.domain in ("marketing", "web"):
                return int(min(100, max(0, rng.gauss(self.score_mean, 20))))
            return rng.choices([1, 2, 3, 4, 5], self.score_w)[0]
        if col == "currency":
            return "VND"
        if col == "channel":
            return rng.choices(*self.channels)[0]
        if col == "city":
            return rng.choices(*self.cities)[0]
        if col == "country":
            return rng.choices([c for c, _ in COUNTRIES], [w for _, w in COUNTRIES])[0]
        if col == "category":
            return rng.choices(*self.categories)[0]
        if col == "sku":
            return SKUS[rng.choices(_SKU_ZIPF[0], cum_weights=_SKU_ZIPF[1])[0]]
        if col == "note":
            return rng.choice(NOTES)
        if col == "name":
            if self.domain == "product":
                return _PRODUCTS[rng.choices(_PRODUCT_ZIPF[0], cum_weights=_PRODUCT_ZIPF[1])[0]][0]
            if self.domain == "marketing":
                return f"{rng.choice(CAMPAIGNS)} {created.year}"
            return _person(rng)
        if col == "email":
            return None  # _rows điền theo tên người
        if col == "phone":
            return rng.choice(["09", "08", "07", "03", "05"]) + "".join(str(rng.randrange(10)) for _ in range(8))
        if col == "address_line":
            return f"{rng.randint(1, 350)} {rng.choice(STREETS)}, Phường {rng.randint(1, 15)}"
        return None


def _rows(t: _Table, cols: list[tuple[str, str]], n: int, parent: dict[str, Any] | None,
          fk_col: str | None) -> tuple[list[tuple[Any, ...]], list[datetime], list[dict[str, Any]]]:
    """n dòng cho bảng t. parent: bảng được khóa ngoại trỏ tới (thời điểm tạo và thuộc tính theo id, cùng hệ thống)."""
    rng = t.rng
    fks = t.fk_sampler(parent["n"], n) if parent else [None] * n
    delay = DELAY_H.get(t.entity, 48.0)
    follows = parent is not None and (parent["same_domain"] or t.entity in DELAY_H)  # dòng con sinh ngay sau dòng cha
    names = [c for c, _ in cols]
    inherit = [c for c in INHERIT.get(t.domain, ()) if c in names] if parent else []
    items = t.entity == "items"
    product_pool = rng.sample(range(len(_PRODUCTS)), min(n, len(_PRODUCTS))) if items else []
    sku_pool = rng.sample(range(len(SKUS)), min(n, len(SKUS))) if items else []
    start_ts = datetime(START.year, START.month, START.day, 8)
    rows: list[tuple[Any, ...]] = []
    created_all: list[datetime] = []
    attrs_all: list[dict[str, Any]] = []
    for i in range(n):
        fk = fks[i]
        created = t.ts()
        if fk is not None and parent:
            p_ts = parent["created"][fk - 1]
            if follows:
                lag = timedelta(hours=rng.expovariate(1 / abs(delay)))
                created = p_ts + lag if delay > 0 else p_ts - lag
            elif created < p_ts:  # khóa sang miền khác (đơn → tài khoản): không có trước dòng được trỏ tới
                created = p_ts + timedelta(hours=rng.expovariate(1 / 72))
            if created > END_TS:
                created = p_ts + (END_TS - p_ts) * rng.random() if p_ts < END_TS else END_TS
            if created < start_ts:
                created = start_ts + timedelta(minutes=rng.randrange(600))
        created = created.replace(microsecond=0)
        created_all.append(created)
        row: dict[str, Any] = {}
        for c, typ in cols:
            if c == "id":
                row[c] = i + 1
            elif c == "created_at":
                row[c] = created
            elif c == "updated_at":
                upd = created + timedelta(hours=rng.expovariate(1 / 168))
                row[c] = created if rng.random() < 0.35 else min(END_TS, upd.replace(microsecond=0))
            elif c == fk_col:
                row[c] = fk
            elif items and c == "name":
                row[c] = _PRODUCTS[product_pool[i % len(product_pool)]][0]
            elif items and c == "sku":
                row[c] = SKUS[sku_pool[i % len(sku_pool)]]
            elif items and c == "category":
                row[c] = _PRODUCTS[product_pool[i % len(product_pool)]][1]
            else:
                row[c] = t.value(c, typ, created)
        if fk is not None and parent:
            pa = parent["attrs"][fk - 1]
            for c in inherit:  # cùng sản phẩm/kho/lô hàng với dòng cha (thành phố có khi khác: chuyển kho, giao tỉnh khác)
                if c in pa and (c != "city" or rng.random() < 0.85):
                    row[c] = pa[c]
        if "email" in row and rng.random() >= NULL_SHARE["email"]:
            who = str(row["name"]) if t.domain in PERSON_DOMAINS and row.get("name") else _person(rng)
            base = _ascii(who).lower().split()
            local = base[-1] + base[0] + str(rng.randrange(10, 9999))
            row["email"] = local + "@" + rng.choices(["gmail.com", "yahoo.com", "outlook.com", "banle.vn"], [60, 10, 10, 20])[0]
        if t.domain == "sales" and row.get("amount") is not None and row.get("quantity") and row.get("unit_price"):
            disc = rng.choices(*DISCOUNTS)[0]  # số tiền = thành tiền trừ chiết khấu
            row["amount"] = int(max(1000, round(row["quantity"] * row["unit_price"] * (1 - disc), -3)))
        rows.append(tuple(row[c] for c in names))
        attrs_all.append({c: row[c] for c in ("sku", "name", "category", "city") if c in row})
    if t.name == DUPLICATE_KEY_TABLE:  # khóa trùng thật: ~4% dòng lặp id của một dòng trước đó
        idx = names.index("id")
        rows = [r if i < 10 or rng.random() >= 0.04 else r[:idx] + (rng.randint(1, i),) + r[idx + 1:]
                for i, r in enumerate(rows)]
    return rows, created_all, attrs_all


def _generate(p: dict[str, Any]) -> Iterator[tuple[str, list[tuple[str, str]], list[tuple[Any, ...]]]]:
    """Sinh dữ liệu mọi bảng ent_raw theo thứ tự: miền được trỏ tới trước, bảng cha trước bảng con. Tất định."""
    made: dict[str, dict[str, Any]] = {}
    for d in DOMAIN_ORDER:
        ents = DOMAINS[d][1]
        parent_e = ents[0]
        for s in SOURCES:
            for e in ents:
                name = f"ent_raw.{d}_{e}_{s}"
                if name not in p["raw"]:
                    continue
                cols = p["raw"][name]
                t = _Table(name, d, e, s, random.Random(f"{SEED}:{name}"))
                if e == parent_e:
                    n = max(25, round(PARENT_ROWS[d] * SOURCE_SCALE[s] * t.rng.uniform(0.85, 1.15)))
                    if d in CROSS:
                        parent = {**made[f"ent_raw.{CROSS[d][0]}_{CROSS[d][1]}_{s}"], "same_domain": False}
                        fk_col: str | None = f"{singular(CROSS[d][1])}_id"
                    else:
                        parent, fk_col = None, None
                else:
                    par = made[f"ent_raw.{d}_{parent_e}_{s}"]
                    n = max(25, round(par["n"] * CHILD_FACTOR[d][e] * t.rng.uniform(0.85, 1.15)))
                    parent, fk_col = {**par, "same_domain": True}, f"{singular(parent_e)}_id"
                rows, created, attrs = _rows(t, cols, n, parent, fk_col)
                if e == parent_e:
                    made[name] = {"n": n, "created": created, "attrs": attrs}
                yield name, cols, rows


def _fill(conn: psycopg.Connection[Any], p: dict[str, Any]) -> dict[str, int]:
    """Nạp dữ liệu sinh ra vào các bảng ent_raw (đang rỗng) bằng COPY."""
    counts: dict[str, int] = {}
    for name, cols, rows in _generate(p):
        with conn.cursor() as cur, cur.copy(f"COPY {name} ({', '.join(c for c, _ in cols)}) FROM STDIN") as cp:
            for r in rows:
                cp.write_row(r)
        counts[name] = len(rows)
    return counts


def _build_warehouse(conn: psycopg.Connection[Any], p: dict[str, Any]) -> None:
    conn.execute("; ".join(f"DROP SCHEMA IF EXISTS {s} CASCADE" for s in reversed(SCHEMAS)))
    conn.execute("; ".join(f"CREATE SCHEMA {s}" for s in SCHEMAS))
    for name, cols in p["raw"].items():
        conn.execute(f"CREATE TABLE {name} (" + ", ".join(f"{c} {t}" for c, t in cols) + ")")
    _fill(conn, p)
    for name, sql in p["views"].items():  # stg trước mart nhờ thứ tự chèn
        conn.execute(f"CREATE VIEW {name} AS\n{sql}")


def reseed(conn: psycopg.Connection[Any]) -> dict[str, int]:
    """Sinh lại dữ liệu 200 bảng ent_raw trong một giao dịch. Giữ nguyên bảng, view, quyền, snapshot catalog và mô tả
    (cấu trúc không đổi nên lineage không đổi); không chạm database nào khác. Dừng nếu cột thật khác plan()."""
    p = plan()
    live: dict[str, list[str]] = {}
    for t, c in conn.execute("""SELECT table_schema || '.' || table_name, column_name FROM information_schema.columns
                                WHERE table_schema = 'ent_raw' ORDER BY table_schema, table_name, ordinal_position"""):
        live.setdefault(t, []).append(c)
    want = {name: [c for c, _ in cols] for name, cols in p["raw"].items()}
    if live != want:
        raise SystemExit("ent_raw khác plan(): không sinh lại dữ liệu (dựng lại bằng bootstrap --reset)")
    with conn.transaction():
        conn.execute("TRUNCATE " + ", ".join(p["raw"]))
        counts = _fill(conn, p)
    for name in p["raw"]:
        conn.execute(f"ANALYZE {name}")
    return counts


def _grant(conn: psycopg.Connection[Any]) -> None:
    conn.execute(f"GRANT USAGE ON SCHEMA {', '.join(SCHEMAS)} TO lvda_reader")
    for s in SCHEMAS:
        conn.execute(f"GRANT SELECT ON ALL TABLES IN SCHEMA {s} TO lvda_reader")


def _register(conn: psycopg.Connection[Any], p: dict[str, Any]) -> int:
    spec = {"schemas": SCHEMAS, "source_schemas": ["ent_raw"], "catalog_only": True, "meta": p["meta"]}
    db_id: int = conn.execute(
        "INSERT INTO app.databases (name, description, settings) VALUES (%s, %s, %s) RETURNING id",
        (DB_NAME, "Warehouse giả lập 10 miền nghiệp vụ để thử danh mục ở quy mô lớn. Chỉ duyệt danh mục và lineage; agent chưa hỏi được.",
         Jsonb({"warehouse": spec}))).fetchone()[0]
    for email, role, certify in (("engineer@lvda.dev", "engineer", True), ("analyst@lvda.dev", "viewer", False)):
        conn.execute("""INSERT INTO app.database_members (database_id, user_id, role, can_certify)
                        SELECT %s, id, %s, %s FROM app.users WHERE email = %s""", (db_id, role, certify, email))
    # mô tả: lớp mart đã duyệt, lớp stg/raw còn là bản nháp AI viết
    rows = [(db_id, k, v, "approved" if k.startswith("ent_mart.") else "draft") for k, v in p["descriptions"].items()]
    with conn.cursor() as cur:
        cur.executemany("INSERT INTO app.column_descriptions (database_id, column_name, description, status) VALUES (%s,%s,%s,%s)", rows)
    return db_id


def _backfill_descriptions(conn: psycopg.Connection[Any]) -> None:
    """Bộ sinh có thêm mô tả mới thì bổ sung vào database đã dựng (không ghi đè mô tả người đã sửa)."""
    p = plan()
    row = conn.execute("""SELECT d.id, count(c.column_name) FROM app.databases d
                          LEFT JOIN app.column_descriptions c ON c.database_id = d.id
                          WHERE d.settings ? 'warehouse' GROUP BY d.id""").fetchone()
    if row is None or row[1] >= len(p["descriptions"]):
        return
    rows = [(row[0], k, v, "approved" if k.startswith("ent_mart.") else "draft") for k, v in p["descriptions"].items()]
    with conn.cursor() as cur:
        cur.executemany("""INSERT INTO app.column_descriptions (database_id, column_name, description, status) VALUES (%s,%s,%s,%s)
                           ON CONFLICT (database_id, column_name) DO NOTHING""", rows)
    print(f"  enterprise: bổ sung mô tả ({len(p['descriptions']) - row[1]} mục)")


def ensure_enterprise(conn: psycopg.Connection[Any]) -> None:
    """Idempotent: dựng warehouse nếu chưa có, đăng ký database trong app nếu chưa có."""
    has_schema = conn.execute("SELECT 1 FROM information_schema.schemata WHERE schema_name = 'ent_mart'").fetchone()
    has_db = conn.execute("SELECT 1 FROM app.databases WHERE settings ? 'warehouse'").fetchone()
    if has_schema and has_db:
        _grant(conn)
        _backfill_descriptions(conn)
        print("  enterprise: đã có, bỏ qua")
        return
    t0 = time.perf_counter()
    p = plan()
    if not has_schema:
        _build_warehouse(conn, p)
    _grant(conn)
    if not has_db:
        _register(conn, p)
    print(f"  enterprise: {len(p['raw'])} bảng raw + {len(p['views'])} view ({time.perf_counter() - t0:.1f}s)")


def ensure_snapshot() -> None:
    """Crawl warehouse lần đầu để có snapshot lineage (lần sau đọc snapshot, không parse lại)."""
    from lvda import db
    from lvda.catalog import rebuild_catalog

    for row in db.fetch_all("""SELECT d.id FROM app.databases d LEFT JOIN app.catalog_snapshots s ON s.database_id = d.id
                               WHERE d.settings ? 'warehouse' AND s.database_id IS NULL"""):
        t0 = time.perf_counter()
        cat = rebuild_catalog(row["id"])
        print(f"  enterprise: snapshot {len(cat.columns)} bảng, lineage {len(cat.direct_lineage)} cột ({time.perf_counter() - t0:.1f}s)")


if __name__ == "__main__":
    with psycopg.connect(config.OWNER_DSN, autocommit=True) as c:
        if "--reseed" in sys.argv:
            t0 = time.perf_counter()
            n = reseed(c)
            print(f"  enterprise: sinh lại {sum(n.values()):,} dòng cho {len(n)} bảng ({time.perf_counter() - t0:.1f}s)")
        else:
            ensure_enterprise(c)
    if "--reseed" not in sys.argv:
        ensure_snapshot()
