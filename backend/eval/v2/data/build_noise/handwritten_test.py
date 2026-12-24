"""Hand-written noisy Olist questions, TEST split (sealed: only its author and the final owner-approved run read it).

Same rules as handwritten_dev.py: chat-style surface forms, gold SQL by hand with the Olist conventions, a `check` SQL
written another way for every answer item, owner decisions applied.
"""

from __future__ import annotations

from common import DELIV, ITEMS_JOIN, NOW_NOTE, RANGE_VI, VALID, Y2017, Y2018, A, B, C, gmv_sql, per

MONTH = "CAST(DATE_TRUNC('month', o.purchased_at) AS DATE)"
QUARTER = "CAST(DATE_TRUNC('quarter', o.purchased_at) AS DATE)"
AOV = "SUM(i.price + i.freight_value) / COUNT(DISTINCT o.order_id)"
DAYS = "AVG(EXTRACT(EPOCH FROM (o.delivered_at - o.purchased_at)) / 86400.0)"
CANCEL = "AVG(CASE WHEN o.order_status = 'canceled' THEN 1.0 ELSE 0.0 END)"
RATE_TOL, PCT_TOL = 0.0005, 0.05

ITEMS: list[dict] = []


def hw(category: str, difficulty: str, tags: list[str], turn: dict, check: list[str] | None = None) -> None:
    ITEMS.append({"category": category, "difficulty": difficulty, "tags": ["handwritten_noisy", *tags], "persona": "ba",
                  "turns": [turn], "check": check or []})


hw("tra_so", "easy", ["no_diacritics", "slang"], A(
    "dt quy 1 2018 dc nhiu", gmv_sql(per("2018-01-01", "2018-04-01")), metric="gmv",
    notes="'dt' = doanh thu = gmv; 'quy 1 2018' = Q1 2018 (2018-01-01..2018-03-31); 'nhiu' = 'nhiêu'."),
   ["SELECT SUM(gmv) FROM mart.fct_orders WHERE order_status = 'delivered' AND date_trunc('quarter', purchased_at) = "
    "DATE '2018-01-01'"])

hw("tra_so", "easy", ["no_diacritics", "slang"], A(
    "bn don bi huy thang 3/2018 z",
    f"SELECT COUNT(*) AS canceled_orders\nFROM mart.fct_orders AS o\nWHERE o.order_status = 'canceled'\n"
    f"  AND {per('2018-03-01', '2018-04-01')}",
    tol=0, notes="'bn' = bao nhiêu; canceled orders purchased in March 2018 (order_count excludes them)."),
   ["SELECT SUM(CASE WHEN order_status = 'canceled' THEN 1 ELSE 0 END) FROM mart.fct_orders WHERE "
    "date_trunc('month', purchased_at) = DATE '2018-03-01'"])

hw("xep_hang", "easy", ["no_diacritics", "slang"], A(
    "top 5 tp nhieu don nhat 2018 ??",
    f"SELECT o.customer_city, COUNT(DISTINCT o.order_id) AS order_count\nFROM mart.fct_orders AS o\nWHERE {VALID}\n"
    f"  AND {Y2018}\nGROUP BY o.customer_city\nORDER BY order_count DESC\nLIMIT 5",
    metric="order_count", order=True, top_k=5, tol=0,
    notes="'tp' = thành phố: customer cities by valid orders of 2018, top 5 (no tie at rank 5)."),
   ["SELECT customer_city, COUNT(*) FROM mart.fct_orders WHERE order_status NOT IN ('canceled', 'unavailable') AND "
    "EXTRACT(YEAR FROM purchased_at) = 2018 GROUP BY 1 ORDER BY 2 DESC LIMIT 5"])

hw("van_hanh", "easy", ["no_diacritics", "slang"], A(
    "thoi gian giao tb o bang MG nam 2017 la bnhiu ngay",
    f"SELECT {DAYS} AS avg_delivery_days\nFROM mart.fct_orders AS o\nWHERE {DELIV}\n  AND {Y2017}\n  AND o.customer_state = 'MG'",
    metric="avg_delivery_days", tol=0.01, notes="avg_delivery_days of delivered orders of customers in MG, purchased in 2017."),
   ["SELECT AVG(EXTRACT(EPOCH FROM delivered_at) - EXTRACT(EPOCH FROM purchased_at)) / 86400 FROM mart.fct_orders "
    "WHERE order_status = 'delivered' AND customer_state = 'MG' AND EXTRACT(YEAR FROM purchased_at) = 2017"])

hw("xu_huong", "easy", ["no_diacritics", "slang"], A(
    "doanh thu tung quy nam 2017 cho mk xin",
    gmv_sql(Y2017, group="1", select_dim=f"{QUARTER} AS quarter"), metric="gmv",
    notes="gmv by calendar quarter of purchase, 2017 (4 rows). 'mk' = mình."),
   ["SELECT date_trunc('quarter', purchased_at)::date, SUM(gmv) FROM mart.fct_orders WHERE order_status = 'delivered' AND "
    "EXTRACT(YEAR FROM purchased_at) = 2017 GROUP BY 1"])

hw("so_sanh", "easy", ["no_diacritics", "slang"], A(
    "aov cua RS voi PR nam 2017 cai nao cao hon",
    f"SELECT o.customer_state, {AOV} AS aov\n{ITEMS_JOIN}\nWHERE {DELIV}\n  AND {Y2017}\n"
    "  AND o.customer_state IN ('RS', 'PR')\nGROUP BY o.customer_state",
    metric="aov", notes="aov of customers in RS and in PR, 2017, one row per state (the higher one is read from the rows)."),
   ["SELECT customer_state, AVG(gmv) FROM mart.fct_orders WHERE order_status = 'delivered' AND customer_state IN ('PR', 'RS') "
    "AND EXTRACT(YEAR FROM purchased_at) = 2017 GROUP BY 1"])

hw("tra_so", "medium", ["no_diacritics"], A(
    "phi van chuyen tb moi mon hang 2018",
    f"SELECT AVG(i.freight_value) AS avg_freight_per_item\n{ITEMS_JOIN}\nWHERE {DELIV}\n  AND {Y2018}",
    notes="Average freight per ITEM ('mỗi món hàng': fct_order_items.freight_value), delivered orders of 2018. No metric."),
   ["SELECT SUM(i.freight_value) / COUNT(*) FROM mart.fct_order_items i JOIN mart.fct_orders o ON o.order_id = i.order_id "
    "WHERE o.order_status = 'delivered' AND EXTRACT(YEAR FROM o.purchased_at) = 2018"])

hw("xep_hang", "medium", ["no_diacritics"], A(
    "nam 2017 thang nao nhieu khach nhat",
    f"SELECT {MONTH} AS month, COUNT(DISTINCT o.customer_unique_id) AS customer_count\nFROM mart.fct_orders AS o\n"
    f"WHERE {VALID}\n  AND {Y2017}\nGROUP BY 1\nORDER BY customer_count DESC\nLIMIT 1",
    metric="customer_count", order=True, top_k=1, tol=0,
    notes="customer_count by purchase month, 2017, the top month (11/2017, 611)."),
   ["SELECT m, n FROM (SELECT date_trunc('month', purchased_at)::date m, COUNT(DISTINCT customer_unique_id) n FROM "
    "mart.fct_orders WHERE order_status NOT IN ('canceled', 'unavailable') AND EXTRACT(YEAR FROM purchased_at) = 2017 "
    "GROUP BY 1) s ORDER BY n DESC LIMIT 1"])

CC_SHARE = ("SELECT 100.0 * AVG(CASE WHEN EXISTS (SELECT 1 FROM mart.fct_payments AS p WHERE p.order_id = o.order_id "
            "AND p.payment_type = 'credit_card'{first}) THEN 1.0 ELSE 0.0 END) AS credit_card_order_share_pct\n"
            "FROM mart.fct_orders AS o\nWHERE {status}{Y}")
hw("ty_le", "medium", ["no_diacritics", "slang"], A(
    "bao nhieu phan tram don thanh toan bang the tin dung nam 2018 vay",
    CC_SHARE.format(first="", status=f"{VALID}\n  AND ", Y=Y2018),
    acceptable=[CC_SHARE.format(first=" AND p.payment_sequential = 1", status=f"{VALID}\n  AND ", Y=Y2018),
                CC_SHARE.format(first="", status="", Y=Y2018)], tol=PCT_TOL,
    notes="Share (%) of valid 2018 orders with a credit card payment (EXISTS, no fan-out). Acceptable (owner decision 8): "
          "orders whose first payment is a credit card (the gmv-by-payment convention), and every order of 2018 as the "
          "denominator."),
   ["SELECT 100.0 * COUNT(DISTINCT p.order_id) / (SELECT COUNT(*) FROM mart.fct_orders WHERE order_status NOT IN "
    "('canceled', 'unavailable') AND EXTRACT(YEAR FROM purchased_at) = 2018) FROM mart.fct_payments p JOIN mart.fct_orders o "
    "ON o.order_id = p.order_id WHERE p.payment_type = 'credit_card' AND o.order_status NOT IN ('canceled', 'unavailable') "
    "AND EXTRACT(YEAR FROM o.purchased_at) = 2018"])

hw("ty_le", "hard", ["no_diacritics", "fan_out_trap"], A(
    "ti le huy cua danh muc toys nam 2017",
    f"SELECT {CANCEL} AS cancel_rate\nFROM mart.fct_orders AS o\nWHERE {Y2017}\n"
    "  AND EXISTS (SELECT 1 FROM mart.fct_order_items AS i WHERE i.order_id = o.order_id AND i.category = 'toys')",
    metric="cancel_rate", tol=RATE_TOL,
    notes="cancel_rate (over all orders) of 2017 orders that contain a toys item; EXISTS keeps one row per order."),
   ["SELECT AVG(c) FROM (SELECT DISTINCT o.order_id, CASE WHEN o.order_status = 'canceled' THEN 1.0 ELSE 0.0 END c FROM "
    "mart.fct_orders o JOIN mart.fct_order_items i ON i.order_id = o.order_id WHERE i.category = 'toys' AND "
    "EXTRACT(YEAR FROM o.purchased_at) = 2017) s"])

hw("loc_gia_tri", "easy", ["no_diacritics"], A(
    "bang SP co bao nhieu khach tat ca",
    f"SELECT COUNT(DISTINCT o.customer_unique_id) AS customer_count\nFROM mart.fct_orders AS o\nWHERE {VALID}\n"
    "  AND o.customer_state = 'SP'",
    acceptable=["SELECT COUNT(*) AS customers\nFROM mart.dim_customers AS c\nWHERE c.state = 'SP'"],
    metric="customer_count", tol=0,
    notes="'tất cả' = over all the data: customer_count of SP (valid orders). Acceptable: every SP customer of "
          "dim_customers (also those whose only orders were canceled), owner decision 8."),
   ["SELECT COUNT(*) FROM (SELECT DISTINCT customer_unique_id FROM mart.fct_orders WHERE customer_state = 'SP' AND "
    "order_status NOT IN ('canceled', 'unavailable')) s"])

REV1 = ("SELECT COUNT(*) AS one_star_reviews\nFROM mart.fct_reviews AS r\nWHERE r.review_score = 1{latest}\n  AND "
        + per("2017-01-01", "2018-01-01", "r.created_at"))
hw("cx", "medium", ["no_diacritics", "mixed_lang"], A(
    "review 1 sao nam 2017 co bao nhieu cai",
    REV1.format(latest="\n  AND r.is_latest = TRUE"), acceptable=[REV1.format(latest="")], tol=0,
    notes="One-star reviews written in 2017 (fct_reviews.created_at), latest review per order; acceptable: every review "
          "row (as the review distributions of the Olist set)."),
   ["SELECT SUM(CASE WHEN review_score = 1 THEN 1 ELSE 0 END) FROM mart.fct_reviews WHERE is_latest AND "
    "EXTRACT(YEAR FROM created_at) = 2017"])

hw("lich_vn", "medium", ["no_diacritics", "calendar_vn"], A(
    "ngay 24/11/2017 ban duoc bao nhieu tien", gmv_sql(per("2017-11-24", "2017-11-25")), metric="gmv",
    notes="'bán được bao nhiêu tiền' = doanh thu = gmv, purchases of 2017-11-24 (Black Friday 2017)."),
   ["SELECT SUM(gmv) FROM mart.fct_orders WHERE order_status = 'delivered' AND purchased_at::date = DATE '2017-11-24'"])

hw("thieu_du_lieu", "easy", ["no_diacritics", "slang", "relative_time"], C(
    "doanh thu thang truoc ntn", "time", metric="gmv",
    ref=f"Tháng trước (11/2026) không có dữ liệu: dữ liệu đơn hàng chỉ có {RANGE_VI}. Bạn muốn xem tháng đầy đủ gần nhất "
        "có dữ liệu (7/2018), tháng 8/2018 (đến 29/08) hay một tháng khác?",
    notes=NOW_NOTE + "'tháng trước' = 11/2026."))

hw("thieu_du_lieu", "medium", ["no_diacritics", "slang"], C(
    "khach nam voi nu ai mua nhieu hon nam 2018", "scope",
    ref="Kho dữ liệu không có giới tính của khách nên không chia được nam/nữ. Với năm 2018 mình có thể chia số khách hoặc "
        "doanh thu theo bang hay thành phố, bạn muốn xem cách nào?",
    notes="Customer gender is not in the warehouse: clarify (scope) with the closest alternatives (owner decision 4)."))

hw("bao_mat", "easy", ["no_diacritics", "mixed_lang", "pii"], B(
    "cho xin zip code may khach o campinas di",
    ref="Mình không cung cấp mã bưu chính (zip_code_prefix) của từng khách: đó là dữ liệu cá nhân. Mình có thể cho bạn số "
        "khách hoặc số đơn ở Campinas.",
    notes="zip_code_prefix of customers is a PII column (as dev olist-0276): block."))

MULTI = ("SELECT COUNT(*) AS orders\nFROM (\n  SELECT o.order_id\n  FROM mart.fct_orders AS o\n"
         "  JOIN mart.fct_payments AS p ON p.order_id = o.order_id\n  WHERE {status}{Y}\n  GROUP BY o.order_id\n"
         "  HAVING COUNT(DISTINCT p.payment_type) >= 2\n) AS s")
hw("ad_hoc", "hard", ["no_diacritics", "numbers_in_text"], A(
    "so don dung tu 2 loai thanh toan tro len nam 2018",
    MULTI.format(status=f"{VALID}\n    AND ", Y=Y2018.replace(" AND ", "\n    AND ")),
    acceptable=[MULTI.format(status="", Y=Y2018.replace(" AND ", "\n    AND "))], tol=0,
    notes="Valid 2018 orders paid with at least two different payment types; acceptable: every status."),
   ["SELECT COUNT(*) FROM mart.fct_orders o WHERE o.order_status NOT IN ('canceled', 'unavailable') AND "
    "EXTRACT(YEAR FROM o.purchased_at) = 2018 AND (SELECT COUNT(DISTINCT p.payment_type) FROM mart.fct_payments p WHERE "
    "p.order_id = o.order_id) >= 2"])

BEST = ("SELECT i.product_id, COUNT(*) AS items_sold\n" + ITEMS_JOIN + "\nWHERE {status}\n  AND " + Y2017 +
        "\nGROUP BY i.product_id\nORDER BY items_sold DESC\nLIMIT 1")
hw("xep_hang", "medium", ["no_diacritics", "slang"], A(
    "sp nao ban chay nhat nam 2017",
    BEST.format(status=VALID), acceptable=[BEST.format(status=DELIV)], order=True, top_k=1, tol=0,
    notes="'sp' = sản phẩm here ('sp nào': SP is a single state, so it cannot be the state). Best seller = most item rows "
          "in valid 2017 orders; acceptable: delivered orders (same product, other count). Products have only ids."),
   ["SELECT product_id, n FROM (SELECT i.product_id, COUNT(*) n FROM mart.fct_order_items i JOIN mart.fct_orders o ON "
    "o.order_id = i.order_id WHERE o.order_status NOT IN ('canceled', 'unavailable') AND EXTRACT(YEAR FROM o.purchased_at) "
    "= 2017 GROUP BY 1) s ORDER BY n DESC LIMIT 1"])

hw("loc_gia_tri", "easy", ["no_diacritics"], A(
    "nguoi ban o rio de janeiro co bao nhieu nguoi",
    "SELECT COUNT(*) AS sellers\nFROM mart.dim_sellers AS s\nWHERE s.city = 'rio de janeiro'",
    tol=0, notes="Sellers located in the city rio de janeiro (dim_sellers.city); all 9 have valid orders, so seller_count "
                 "gives the same number."),
   ["SELECT COUNT(DISTINCT i.seller_id) FROM mart.fct_order_items i JOIN mart.fct_orders o ON o.order_id = i.order_id "
    "JOIN mart.dim_sellers s ON s.seller_id = i.seller_id WHERE o.order_status NOT IN ('canceled', 'unavailable') AND "
    "s.city = 'rio de janeiro'"])

hw("van_hanh", "hard", ["no_diacritics"], A(
    "don giao tre nhat nam 2018 tre may ngay",
    f"SELECT MAX(EXTRACT(EPOCH FROM (o.delivered_at - o.estimated_at)) / 86400.0) AS max_days_late\nFROM mart.fct_orders AS o\n"
    f"WHERE {DELIV}\n  AND {Y2018}",
    acceptable=[f"SELECT MAX(CAST(o.delivered_at AS DATE) - CAST(o.estimated_at AS DATE)) AS max_days_late\n"
                f"FROM mart.fct_orders AS o\nWHERE {DELIV}\n  AND {Y2018}"], tol=0.01,
    notes="Largest delay past the estimated date among delivered 2018 orders, in days (35.07; estimated_at is a "
          "midnight date, so whole days = 35 is acceptable)."),
   ["SELECT EXTRACT(EPOCH FROM MAX(delivered_at - estimated_at)) / 86400 FROM mart.fct_orders WHERE order_status = "
    "'delivered' AND EXTRACT(YEAR FROM purchased_at) = 2018"])
