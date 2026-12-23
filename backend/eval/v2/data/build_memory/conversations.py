"""The memory conversations (Olist, database 1). Authored by hand for this set; not taken from any earlier golden file.

A turn is either a dict built with A/CL/TX/RF (specs.py) or a function of R, the gold results of the earlier turns of the
same conversation (R[i] = {"columns", "rows"}): referents such as "cái thứ 2", "bang đó", "tháng ấy" are read from the
gold result they point to, so the gold SQL of the later turn names exactly the value the earlier gold returned.

Relative time ("tháng này", "tháng trước", "năm nay", "quý trước") is read against the real current date, as the owner
decided on 23/12/2026: Olist has data only from 10/2016 to 2018-08-29, so those periods have no data and the right turn is
`clarify` (time) stating the data range; the user's reply is an `answer` turn on the period they chose. Relative phrases
anchored in the conversation ("tháng trước đó" after the user picked 8/2018) resolve against the conversation.
"""

from __future__ import annotations

from specs import CL, RF, TX, A, C, change_by, diff, nth, pct_change, share, status_count, wide
from sqlkit import METRICS, F, Mo, Period, Q, Y, Day, metric_sql as M

ANCHOR = "2018-08-29"


def v(R, t: int, row: int = 0, col: int = 0):
    return R[t]["rows"][row][col]


def mo_of(s: str):
    y, m = int(s[:4]), int(s[5:7])
    return Mo(y, m)


def q_of(s: str):
    y, m = int(s[:4]), int(s[5:7])
    return Q(y, (m - 1) // 3 + 1)


def st(code):
    return F("customer_state", code)


def cat(code):
    return F("category", code)


def states(*codes):
    return F("customer_state", list(codes), "IN")


def cats(codes):
    return F("category", list(codes), "IN")


def plain_cat(gold):
    """Accepted variant: category without the 'unknown' label for NULL."""
    sql, s = gold
    return sql.replace("COALESCE(i.category, 'unknown')", "i.category"), s


def having(gold, cond: str):
    sql, s = gold
    m = METRICS[s["metric"]]
    head, sep, tail = sql.partition("\nORDER BY")
    return head + f"\nHAVING {m.expr} {cond}" + (sep + tail if sep else ""), {**s, "threshold": cond}


H1_2018 = Period("2018-01-01", "2018-07-01", "nửa đầu năm 2018")
SP, RJ, MG, RS, PR, SC, BA, PE, CE = (st(x) for x in ("SP", "RJ", "MG", "RS", "PR", "SC", "BA", "PE", "CE"))

CONVERSATIONS = [
    # 1 ─ ellipsis, drill-down, change period, result op, coreference + comparison
    C(1, "hoi_tiep", "medium", ["slang"], [
        A("tổng số đơn hàng năm 2017 là bao nhiêu", M("order_count", Y(2017)),
          notes="order_count: COUNT(DISTINCT order_id), loại canceled/unavailable; năm 2017 = [2017-01-01, 2018-01-01) theo purchased_at."),
        A("thế theo bang thì s?", M("order_count", Y(2017), dim="customer_state"), dep=0, carry=["metric", "period"],
          pat=["ellipsis", "drill_down", "noisy"],
          notes="'s' = 'sao'. Giữ chỉ số và kỳ của lượt 0, thêm chiều bang của khách (customer_state)."),
        A("năm 2018 thì sao", M("order_count", Y(2018), dim="customer_state"), dep=1, carry=["metric", "dimension"],
          drop=[("period", Y(2017).slot)], pat=["ellipsis", "change_period"], notes="Đổi kỳ sang 2018, giữ chỉ số và chiều."),
        A("bang nào nhiều nhất", M("order_count", Y(2018), dim="customer_state", top=1), dep=2,
          carry=["metric", "period", "dimension"], pat=["result_op"], notes="Bang đứng đầu trong bảng của lượt 2."),
        lambda R: A("bang đó so với năm trước tăng bao nhiêu đơn",
                    diff(M("order_count", Y(2017), [st(v(R, 3))]), M("order_count", Y(2018), [st(v(R, 3))]), "increase"),
                    dep=3, carry=["metric", ("entity", v(R, 3))], pat=["coreference", "compare_previous"],
                    acc=[M("order_count", [Y(2017), Y(2018)], [st(v(R, 3))], dim="year"),
                         wide(M("order_count", Y(2017), [st(v(R, 3))]), M("order_count", Y(2018), [st(v(R, 3))]))],
                    notes=f"'bang đó' = {v(R, 3)} (lượt 3). 'năm trước' = 2017 so với 2018. Gold là phần tăng; bảng có số của cả hai năm cũng chấp nhận."),
    ]),
    # 2 ─ constraint that persists over several turns, then removed
    C(2, "hoi_tiep", "hard", [], [
        A("từ giờ mình chỉ quan tâm khách ở bang SP nhé. doanh thu gộp năm 2018 bao nhiêu?", M("gmv", Y(2018), [SP]),
          pat=["persist_constraint"], notes="Đặt ràng buộc cho các câu sau (customer_state = 'SP') và hỏi luôn GMV 2018 của SP."),
        A("chia theo tháng", M("gmv", Y(2018), [SP], dim="month"), dep=0, carry=["metric", "period", "filters"],
          pat=["drill_down", "ellipsis", "persist_constraint"]),
        A("số khách hàng thì sao", M("customer_count", Y(2018), [SP], dim="month"), dep=1,
          carry=["period", "dimension", "filters"], drop=[("metric", "gmv")],
          pat=["change_metric", "ellipsis", "persist_constraint"],
          notes="Đổi chỉ số, giữ kỳ, chiều tháng và ràng buộc SP. Khách đếm theo customer_unique_id."),
        A("điểm đánh giá trung bình năm 2017", M("avg_review_score", Y(2017), [SP]), dep=0, carry=["filters"],
          drop=[("dimension", "month")], pat=["persist_constraint", "change_metric"],
          notes="Câu tự đủ (chỉ số và kỳ riêng) nhưng ràng buộc SP vẫn áp. Điểm đánh giá: chỉ đánh giá mới nhất (is_latest), kỳ theo fct_reviews.created_at; join fct_orders để lọc bang."),
        A("top 3 danh mục theo doanh thu gộp năm 2017", M("gmv", Y(2017), [SP], dim="category", top=3), dep=0,
          carry=["filters"], pat=["persist_constraint"]),
        A("giờ bỏ điều kiện SP, xét tất cả các bang, vẫn câu đó", M("gmv", Y(2017), dim="category", top=3), dep=4,
          carry=["metric", "period", "dimension", "limit"], drop=[("filter", "customer_state = 'SP'")],
          pat=["remove_filter"], notes="Bỏ ràng buộc SP cho câu này và các câu sau."),
    ]),
    # 3 ─ corrections
    C(3, "sua_y", "medium", [], [
        A("doanh thu hàng hóa quý 1/2018", M("product_revenue", Q(2018, 1)),
          notes="product_revenue = SUM(price), đơn đã giao; quý 1/2018 = [2018-01-01, 2018-04-01)."),
        A("nhầm, ý mình là doanh thu gộp cơ", M("gmv", Q(2018, 1)), dep=0, carry=["period"],
          drop=[("metric", "product_revenue")], pat=["correction", "change_metric"]),
        A("lấy 5 danh mục cao nhất", M("gmv", Q(2018, 1), dim="category", top=5), dep=1, carry=["metric", "period"],
          pat=["drill_down", "result_op"]),
        A("không, quý 2 chứ", M("gmv", Q(2018, 2), dim="category", top=5), dep=2,
          carry=["metric", "dimension", "limit"], drop=[("period", Q(2018, 1).slot)], pat=["correction", "change_period"]),
        A("danh mục thứ 5 trong đó là gì, doanh thu bao nhiêu", nth(M("gmv", Q(2018, 2), dim="category", top=5), 5), dep=3,
          carry=["metric", "period", "dimension"], pat=["coreference", "result_op"],
          notes="Dòng thứ 5 của bảng top 5 quý 2/2018."),
    ]),
    # 4 ─ topic switch and return
    C(4, "doi_chu_de", "medium", [], [
        A("tỉ lệ hủy đơn năm 2017 theo từng bang", M("cancel_rate", Y(2017), dim="customer_state"),
          notes="cancel_rate: đơn canceled / mọi đơn (không lọc trạng thái)."),
        A("à cho hỏi thời gian giao hàng trung bình tháng 5/2018 mất mấy ngày", M("avg_delivery_days", Mo(2018, 5)),
          drop=[("metric", "cancel_rate"), ("dimension", "customer_state")], pat=["topic_switch"],
          notes="Chủ đề mới, câu tự đủ: không giữ chiều bang hay kỳ 2017."),
        A("tháng 6 thì sao", M("avg_delivery_days", Mo(2018, 6)), dep=1, carry=["metric"], pat=["ellipsis", "change_period"],
          notes="tháng 6 = 6/2018 (năm của lượt 1)."),
        A("quay lại tỉ lệ hủy lúc nãy, riêng bang RJ là bao nhiêu", M("cancel_rate", Y(2017), [RJ]), dep=0,
          carry=["metric", "period"], drop=[("metric", "avg_delivery_days"), ("period", Mo(2018, 6).slot)],
          pat=["topic_return", "add_filter"]),
    ]),
    # 5 ─ "cái thứ 2", "danh mục đứng đầu", fan-out trap on reviews
    C(5, "hoi_tiep", "hard", ["fan_out_trap"], [
        A("5 danh mục có doanh thu gộp cao nhất năm 2018", M("gmv", Y(2018), dim="category", top=5)),
        lambda R: A("cái thứ 2 bán được bao nhiêu đơn", M("order_count", Y(2018), [cat(v(R, 0, 1))]), dep=0,
                    carry=["period", ("entity", v(R, 0, 1))], pat=["coreference", "change_metric"],
                    notes=f"'cái thứ 2' = {v(R, 0, 1)}. Số đơn theo order_count: đơn hợp lệ (không riêng đơn đã giao) có ít nhất một món thuộc danh mục."),
        lambda R: A("còn danh mục đứng đầu", M("order_count", Y(2018), [cat(v(R, 0, 0))]), dep=1,
                    carry=["metric", "period", ("entity", v(R, 0, 0))], drop=[("filter", f"category = '{v(R, 0, 1)}'")],
                    pat=["coreference", "change_filter"], notes=f"'danh mục đứng đầu' = {v(R, 0, 0)} (lượt 0)."),
        lambda R: A("điểm đánh giá trung bình của danh mục đó năm 2018", M("avg_review_score", Y(2018), [cat(v(R, 0, 0))]),
                    dep=2, carry=["period", ("entity", v(R, 0, 0))], pat=["coreference", "change_metric"],
                    notes="Bẫy nhân dòng: lọc danh mục bằng EXISTS trên fct_order_items, không join (đơn nhiều món cùng danh mục bị tính lặp). Kỳ theo fct_reviews.created_at."),
    ]),
    # 6 ─ clarifying question about time, reply, comparison
    C(6, "mo_ho", "medium", ["vague"], [
        CL("dạo này doanh thu thế nào", "time", partial={"metric": "gmv"},
           notes="'dạo này' không nói kỳ; dữ liệu có tới 29/08/2018. Đúng là hỏi lại kỳ, không chạy SQL.",
           ref="Bạn muốn xem doanh thu gộp kỳ nào? Dữ liệu có tới 29/08/2018, ví dụ tháng 8/2018 hoặc quý 2/2018."),
        A("ý mình là quý 2/2018", M("gmv", Q(2018, 2)), dep=0, carry=[("metric", "gmv")], pat=["clarify_reply"],
          notes="Trả lời câu hỏi lại: chỉ số doanh thu (gmv) từ lượt 0, kỳ quý 2/2018."),
        A("so với quý 1 thì sao", M("gmv", [Q(2018, 1), Q(2018, 2)], dim="quarter"), dep=1, carry=["metric"],
          acc=[wide(M("gmv", Q(2018, 1)), M("gmv", Q(2018, 2)))], pat=["compare_previous"],
          notes="Quý 1 và quý 2/2018, mỗi quý một dòng."),
        A("tháng nào trong quý 2 cao nhất", M("gmv", Q(2018, 2), dim="month", top=1), dep=2, carry=["metric"],
          pat=["drill_down", "result_op"]),
    ]),
    # 7 ─ clarifying question about the metric, reply, top 3, coreference on three states
    C(7, "mo_ho", "medium", ["vague"], [
        CL("cho mình xem số liệu theo bang", "metric", partial={"dimension": "customer_state"}, notes="Không có chỉ số nào: hỏi lại chỉ số (và kỳ).",
           ref="Bạn muốn xem chỉ số nào theo bang (doanh thu gộp, số đơn, số khách hàng…) và cho kỳ nào?"),
        A("số khách hàng năm 2017", M("customer_count", Y(2017), dim="customer_state"), dep=0, carry=["dimension"],
          pat=["clarify_reply"], notes="Chiều bang lấy từ lượt 0; khách theo customer_unique_id."),
        A("chỉ lấy 3 bang nhiều nhất", M("customer_count", Y(2017), dim="customer_state", top=3), dep=1,
          carry=["metric", "period", "dimension"], pat=["result_op"]),
        lambda R: A("giá trị đơn trung bình của 3 bang đó",
                    M("aov", Y(2017), [states(v(R, 2, 0), v(R, 2, 1), v(R, 2, 2))], dim="customer_state"), dep=2,
                    carry=["period", "dimension", ("entity", ", ".join(v(R, 2, i) for i in range(3)))],
                    pat=["coreference", "change_metric"], notes="'3 bang đó' = ba bang của lượt 2; AOV mỗi bang, năm 2017."),
    ]),
    # 8 ─ long conversation (10 turns), turns 8–10 depend on turn 1
    C(8, "hoi_tiep", "hard", ["long"], [
        A("doanh thu gộp năm 2017 của bang MG", M("gmv", Y(2017), [MG])),
        A("chia theo tháng xem", M("gmv", Y(2017), [MG], dim="month"), dep=0, carry=["metric", "period", "filters"],
          pat=["drill_down", "ellipsis"]),
        A("tháng nào thấp nhất", M("gmv", Y(2017), [MG], dim="month", top=1, asc=True), dep=1,
          carry=["metric", "period", "filters", "dimension"], pat=["result_op"]),
        lambda R: A("tháng đó có bao nhiêu đơn", M("order_count", mo_of(v(R, 2)), [MG]), dep=2,
                    carry=["filters", ("entity", v(R, 2)[:7])], pat=["coreference", "change_metric"],
                    notes=f"'tháng đó' = {v(R, 2)[:7]} (lượt 2); giữ bang MG."),
        lambda R: A("tỉ lệ giao trễ tháng đó", M("late_delivery_rate", mo_of(v(R, 2)), [MG]), dep=3,
                    carry=["period", "filters"], pat=["coreference", "change_metric"],
                    notes="Tỉ lệ giao trễ: đơn đã giao, delivered_at > estimated_at, kỳ theo purchased_at."),
        A("cả năm thì sao", M("late_delivery_rate", Y(2017), [MG]), dep=4, carry=["metric", "filters"],
          pat=["roll_up", "change_period"]),
        A("so với RJ", M("late_delivery_rate", Y(2017), [states("MG", "RJ")], dim="customer_state"), dep=5,
          carry=["metric", "period"], acc=[wide(M("late_delivery_rate", Y(2017), [MG]), M("late_delivery_rate", Y(2017), [RJ]))],
          pat=["compare_previous", "change_filter"]),
        A("thôi quay về doanh thu, MG năm 2017 so với 2018", M("gmv", [Y(2017), Y(2018)], [MG], dim="year"), dep=0,
          carry=["metric", "filters"], drop=[("metric", "late_delivery_rate"), ("filter", "customer_state IN ('MG', 'RJ')")],
          acc=[wide(M("gmv", Y(2017), [MG]), M("gmv", Y(2018), [MG]))],
          pat=["topic_return", "compare_previous", "long_range"]),
        A("năm 2018 danh mục nào đóng góp nhiều nhất cho MG", M("gmv", Y(2018), [MG], dim="category", top=1), dep=7,
          carry=["metric", "filters"], pat=["drill_down", "long_range"]),
        lambda R: A("danh mục đó chiếm bao nhiêu % doanh thu của MG năm 2018",
                    share(M("gmv", Y(2018), [MG, cat(v(R, 8))]), M("gmv", Y(2018), [MG])), dep=8,
                    carry=["metric", "period", ("filter", "customer_state = 'MG'"), ("entity", v(R, 8))],
                    acc=[share(M("gmv", Y(2018), [MG, cat(v(R, 8))]), M("gmv", Y(2018), [MG]), pct=True)],
                    pat=["coreference", "long_range", "result_op"],
                    notes=f"'danh mục đó' = {v(R, 8)}; tỉ trọng trên GMV của MG năm 2018 (phân số; ×100 cũng chấp nhận)."),
    ]),
    # 9 ─ add and remove filters
    C(9, "hoi_tiep", "medium", [], [
        A("số đơn hàng thanh toán bằng boleto năm 2018", M("order_count", Y(2018), [F("payment_type", "boleto")]),
          notes="Đơn có ít nhất một lần trả boleto: EXISTS trên fct_payments (join sẽ nhân dòng)."),
        A("thêm điều kiện là khách ở RJ", M("order_count", Y(2018), [F("payment_type", "boleto"), RJ]), dep=0,
          carry=["metric", "period", ("filter", "payment_type = 'boleto'")], pat=["add_filter"]),
        A("bỏ điều kiện boleto đi", M("order_count", Y(2018), [RJ]), dep=1, carry=["metric", "period", "filters"],
          drop=[("filter", "payment_type = 'boleto'")], pat=["remove_filter"]),
        A("theo tháng", M("order_count", Y(2018), [RJ], dim="month"), dep=2, carry=["metric", "period", "filters"],
          drop=[("filter", "payment_type = 'boleto'")], pat=["drill_down", "ellipsis"]),
    ]),
    # 10 ─ no diacritics
    C(10, "hoi_tiep", "medium", ["no_diacritics"], [
        A("doanh thu gop thang 11 nam 2017 theo danh muc", M("gmv", Mo(2017, 11), dim="category"),
          acc=[plain_cat(M("gmv", Mo(2017, 11), dim="category"))], pat=["noisy"]),
        A("top 3 thoi", M("gmv", Mo(2017, 11), dim="category", top=3), dep=0, carry=["metric", "period", "dimension"],
          pat=["result_op", "noisy"]),
        A("con thang 12", M("gmv", Mo(2017, 12), dim="category", top=3), dep=1, carry=["metric", "dimension", "limit"],
          drop=[("period", Mo(2017, 11).slot)], pat=["ellipsis", "change_period", "noisy"]),
        A("watches_gifts 2 thang do bao nhieu", M("gmv", [Mo(2017, 11), Mo(2017, 12)], [cat("watches_gifts")], dim="month"),
          dep=2, carry=["metric", "period"], acc=[wide(M("gmv", Mo(2017, 11), [cat("watches_gifts")]),
                                                    M("gmv", Mo(2017, 12), [cat("watches_gifts")]))],
          pat=["coreference", "noisy"], notes="'2 thang do' = tháng 11 và 12/2017."),
    ]),
    # 11 ─ roll-up
    C(11, "hoi_tiep", "medium", [], [
        A("doanh thu gộp từng tháng năm 2018 của danh mục bed_bath_table", M("gmv", Y(2018), [cat("bed_bath_table")], dim="month")),
        A("gộp cả năm lại", M("gmv", Y(2018), [cat("bed_bath_table")]), dep=0, carry=["metric", "period", "filters"],
          drop=[("dimension", "month")], pat=["roll_up"]),
        A("bỏ lọc danh mục, tính chung toàn sàn", M("gmv", Y(2018)), dep=1, carry=["metric", "period"],
          drop=[("filter", "category = 'bed_bath_table'")], pat=["remove_filter", "roll_up"]),
        A("vậy bed_bath_table chiếm bao nhiêu phần trăm", share(M("gmv", Y(2018), [cat("bed_bath_table")]), M("gmv", Y(2018))),
          dep=2, carry=["metric", "period", ("entity", "bed_bath_table")],
          acc=[share(M("gmv", Y(2018), [cat("bed_bath_table")]), M("gmv", Y(2018)), pct=True)],
          pat=["coreference", "compare_previous"]),
    ]),
    # 12 ─ explain the previous number, then back to data
    C(12, "hoi_tiep", "medium", [], [
        A("giá trị trung bình mỗi đơn năm 2018 là bao nhiêu", M("aov", Y(2018)),
          notes="AOV = SUM(price + freight_value) / COUNT(DISTINCT order_id), đơn đã giao."),
        TX("số này tính thế nào", ["freight_value|phí vận chuyển", "order_id|số đơn"], dep=0, pat=["text_followup"],
           metric="aov", ref="Giá trị đơn trung bình = tổng giá hàng + phí vận chuyển (price + freight_value) của các đơn đã giao năm 2018 chia cho số đơn đã giao (COUNT DISTINCT order_id), kỳ theo ngày đặt hàng.",
           notes="Giải thích cách tính của lượt 0, không chạy số mới."),
        TX("có tính đơn bị hủy không", ["delivered|đã giao"], dep=0, pat=["text_followup"], metric="aov",
           notes="Hỏi về bộ lọc của con số lượt 0: trả lời từ định nghĩa, không chạy số mới.",
           ref="Không. Chỉ tính đơn có order_status = 'delivered'; đơn hủy và đơn chưa giao bị loại."),
        A("nếu chỉ xét khách ở SP thì sao", M("aov", Y(2018), [SP]), dep=0, carry=["metric", "period"],
          pat=["add_filter", "text_followup"], notes="Quay lại số liệu sau hai lượt hỏi bằng chữ: vẫn là AOV 2018, thêm SP."),
    ]),
    # 13 ─ why, then drill into the change
    C(13, "hoi_tiep", "hard", [], [
        A("doanh thu gộp tháng 10/2017 và tháng 11/2017", M("gmv", [Mo(2017, 10), Mo(2017, 11)], dim="month"),
          acc=[wide(M("gmv", Mo(2017, 10)), M("gmv", Mo(2017, 11)))]),
        TX("sao tháng 11 tăng mạnh vậy", ["SP|watches_gifts|office_furniture"], dep=0, pat=["text_followup"], metric="gmv",
           ref="Dữ liệu không ghi nguyên nhân. GMV tăng từ khoảng 78,2 nghìn lên 120,9 nghìn BRL (+55 %), số đơn đã giao từ 393 lên 580; phần tăng tập trung ở bang SP và các danh mục watches_gifts, office_furniture, bed_bath_table.",
           notes="Câu vì sao: trả lời bằng chữ dựa trên số tách nhỏ, không bịa nguyên nhân."),
        A("danh mục nào tăng nhiều nhất", change_by("gmv", Mo(2017, 10), Mo(2017, 11), "category"), dep=0,
          carry=["metric", "period"], pat=["drill_down", "text_followup"],
          notes="Danh mục có GMV tháng 11 trừ tháng 10/2017 lớn nhất."),
        A("còn bang nào tăng nhiều nhất", change_by("gmv", Mo(2017, 10), Mo(2017, 11), "customer_state"), dep=2,
          carry=["metric", "period", "sort", "limit"], drop=[("dimension", "category")], pat=["change_dimension", "ellipsis"]),
    ]),
    # 14 ─ explicit reset after a persistent constraint
    C(14, "doi_chu_de", "medium", [], [
        A("các câu sau chỉ tính khách ở bang RS nhé. số đơn năm 2017?", M("order_count", Y(2017), [RS]),
          pat=["persist_constraint"]),
        A("doanh thu gộp cùng năm", M("gmv", Y(2017), [RS]), dep=0, carry=["period", "filters"],
          pat=["persist_constraint", "change_metric"]),
        A("ok reset, bỏ hết điều kiện cũ đi. doanh thu gộp năm 2017 toàn bộ các bang", M("gmv", Y(2017)),
          drop=[("filter", "customer_state = 'RS'")], pat=["reset"]),
        A("theo bang", M("gmv", Y(2017), dim="customer_state"), dep=2, carry=["metric", "period"],
          drop=[("filter", "customer_state = 'RS'")], pat=["drill_down", "ellipsis", "reset"],
          notes="Sau khi reset, RS không được quay lại."),
    ]),
    # 15 ─ English and mixed language
    C(15, "hoi_tiep", "medium", ["english", "mixed_lang"], [
        A("total payment value by payment type in 2018?", M("payment_total", Y(2018), dim="payment_type"), pat=["noisy"],
          notes="payment_total = SUM(payment_value), loại đơn canceled/unavailable."),
        A("còn 2017 thì sao", M("payment_total", Y(2017), dim="payment_type"), dep=0, carry=["metric", "dimension"],
          pat=["ellipsis", "change_period"]),
        A("credit_card chiếm bao nhiêu %",
          share(M("payment_total", Y(2017), [F("payment_type", "credit_card")]), M("payment_total", Y(2017))), dep=1,
          carry=["metric", "period", ("entity", "credit_card")],
          acc=[share(M("payment_total", Y(2017), [F("payment_type", "credit_card")]), M("payment_total", Y(2017)), pct=True)],
          pat=["result_op", "noisy"]),
        A("ok, only credit_card, by month", M("payment_total", Y(2017), [F("payment_type", "credit_card")], dim="month"),
          dep=2, carry=["metric", "period", "filters"], pat=["add_filter", "change_dimension", "noisy"]),
    ]),
    # 16 ─ a one-off filter dropped when the topic changes
    C(16, "doi_chu_de", "medium", [], [
        A("doanh thu gộp năm 2018 của danh mục health_beauty", M("gmv", Y(2018), [cat("health_beauty")])),
        A("theo bang", M("gmv", Y(2018), [cat("health_beauty")], dim="customer_state"), dep=0,
          carry=["metric", "period", "filters"], pat=["drill_down", "ellipsis"]),
        A("tỉ lệ giao trễ năm 2018 theo bang là bao nhiêu", M("late_delivery_rate", Y(2018), dim="customer_state"),
          drop=[("filter", "category = 'health_beauty'"), ("metric", "gmv")], pat=["topic_switch", "drop_after_switch"],
          notes="Câu tự đủ (chỉ số, kỳ, chiều riêng), không có ràng buộc 'từ giờ': bộ lọc danh mục của chủ đề trước không áp."),
        A("những bang nào trên 9%", having(M("late_delivery_rate", Y(2018), dim="customer_state"), "> 0.09"), dep=2,
          carry=["metric", "period", "dimension"], pat=["result_op"], notes="Lọc bảng của lượt 2 theo ngưỡng 9 % (0,09)."),
    ]),
    # 17 ─ "tháng ấy", same month last year, add filter
    C(17, "hoi_tiep", "medium", [], [
        A("năm 2017 tháng nào có nhiều đơn nhất", M("order_count", Y(2017), dim="month", top=1)),
        lambda R: A("tháng ấy doanh thu gộp bao nhiêu", M("gmv", mo_of(v(R, 0))), dep=0, carry=[("entity", v(R, 0)[:7])],
                    pat=["coreference", "change_metric"], notes=f"'tháng ấy' = {v(R, 0)[:7]}."),
        lambda R: A("so với cùng tháng năm 2016", M("gmv", [mo_of(v(R, 0).replace("2017", "2016", 1)), mo_of(v(R, 0))], dim="month"),
                    dep=1, carry=["metric"], acc=[wide(M("gmv", mo_of(v(R, 0).replace("2017", "2016", 1))), M("gmv", mo_of(v(R, 0))))],
                    pat=["compare_previous"]),
        lambda R: A("số khách hàng tháng ấy năm 2017", M("customer_count", mo_of(v(R, 0))), dep=1,
                    carry=[("entity", v(R, 0)[:7])], pat=["coreference", "change_metric"]),
        lambda R: A("chỉ tính khách ở SP thì bao nhiêu", M("customer_count", mo_of(v(R, 0)), [SP]), dep=3,
                    carry=["metric", "period"], pat=["add_filter", "ellipsis"]),
    ]),
    # 18 ─ change filter, widen to three states, pick the lowest
    C(18, "hoi_tiep", "easy", [], [
        A("điểm đánh giá trung bình năm 2018 của khách ở SP", M("avg_review_score", Y(2018), [SP]),
          notes="Đánh giá mới nhất mỗi đơn, kỳ theo fct_reviews.created_at; bang qua fct_orders."),
        A("còn RJ", M("avg_review_score", Y(2018), [RJ]), dep=0, carry=["metric", "period"],
          drop=[("filter", "customer_state = 'SP'")], pat=["ellipsis", "change_filter"]),
        A("thêm MG nữa để so 3 bang", M("avg_review_score", Y(2018), [states("SP", "RJ", "MG")], dim="customer_state"), dep=1,
          carry=["metric", "period"], pat=["add_filter", "compare_previous"]),
        A("bang nào thấp nhất trong 3 bang",
          M("avg_review_score", Y(2018), [states("SP", "RJ", "MG")], dim="customer_state", top=1, asc=True), dep=2,
          carry=["metric", "period", "filters", "dimension"], pat=["result_op"]),
    ]),
    # 19 ─ seller dimension
    C(19, "hoi_tiep", "medium", [], [
        A("số người bán có đơn năm 2018", M("seller_count", Y(2018)),
          notes="seller_count = COUNT(DISTINCT seller_id) trên món của đơn hợp lệ."),
        A("chia theo bang của người bán", M("seller_count", Y(2018), dim="seller_state"), dep=0, carry=["metric", "period"],
          pat=["drill_down"], notes="Bang của người bán: dim_sellers.state (không phải bang của khách)."),
        A("doanh thu gộp theo bang người bán thì sao", M("gmv", Y(2018), dim="seller_state"), dep=1,
          carry=["period", "dimension"], pat=["change_metric"]),
        A("lấy 2 bang đầu thôi", M("gmv", Y(2018), dim="seller_state", top=2), dep=2, carry=["metric", "period", "dimension"],
          pat=["result_op"]),
    ]),
    # 20 ─ definition question about the previous metric, then compare two metrics
    C(20, "hoi_tiep", "medium", [], [
        A("tổng tiền thanh toán năm 2017", M("payment_total", Y(2017))),
        TX("chỉ số này khác doanh thu gộp chỗ nào", ["payment_value|thanh toán", "delivered|đã giao"], dep=0,
           notes="'chỉ số này' = payment_total của lượt 0; so định nghĩa hai chỉ số, không chạy SQL.",
           pat=["text_followup"], metric="payment_total",
           ref="Tổng tiền thanh toán = tổng payment_value của mọi lần thanh toán, loại đơn canceled/unavailable; doanh thu gộp = tổng price + freight_value của các món trong đơn đã giao (delivered)."),
        A("vậy doanh thu gộp năm đó là bao nhiêu", M("gmv", Y(2017)), dep=0, carry=["period"],
          pat=["coreference", "text_followup"], notes="'năm đó' = 2017 (lượt 0)."),
        A("hai số chênh nhau bao nhiêu", diff(M("gmv", Y(2017)), M("payment_total", Y(2017))), dep=2, carry=["period"],
          acc=[diff(M("payment_total", Y(2017)), M("gmv", Y(2017))), wide(M("payment_total", Y(2017)), M("gmv", Y(2017)))],
          pat=["compare_previous", "coreference"], notes="payment_total 2017 trừ gmv 2017 (chiều ngược lại hoặc bảng hai số cũng chấp nhận)."),
    ]),
    # 21 ─ long conversation (12 turns)
    C(21, "doi_chu_de", "hard", ["long"], [
        A("số đơn hàng năm 2018 theo danh mục, top 5", M("order_count", Y(2018), dim="category", top=5),
          notes="Đếm đơn hợp lệ có món thuộc danh mục (COUNT DISTINCT order_id)."),
        lambda R: A("doanh thu gộp của 5 danh mục đó", M("gmv", Y(2018), [cats([r[0] for r in R[0]["rows"]])], dim="category"),
                    dep=0, carry=["period", "dimension", ("entity", ", ".join(r[0] for r in R[0]["rows"]))],
                    pat=["coreference", "change_metric"]),
        lambda R: A("trong 5 cái đó, danh mục nào có giá trị đơn trung bình cao nhất",
                    M("aov", Y(2018), [cats([r[0] for r in R[0]["rows"]])], dim="category", top=1), dep=1,
                    carry=["period", "filters", "dimension"], pat=["result_op", "change_metric"]),
        lambda R: A("tiện hỏi luôn, tỉ lệ giao trễ năm 2018 là bao nhiêu", M("late_delivery_rate", Y(2018)),
                    drop=[("filter", cats([r[0] for r in R[0]["rows"]]).slot), ("dimension", "category")],
                    pat=["topic_switch", "drop_after_switch"]),
        A("theo quý", M("late_delivery_rate", Y(2018), dim="quarter"), dep=3, carry=["metric", "period"],
          pat=["drill_down", "ellipsis"]),
        A("quý nào thấp nhất", M("late_delivery_rate", Y(2018), dim="quarter", top=1, asc=True), dep=4,
          carry=["metric", "period", "dimension"], pat=["result_op"]),
        lambda R: A("số đơn quý đó", M("order_count", q_of(v(R, 5))), dep=5, carry=[("entity", q_of(v(R, 5)).label)],
                    pat=["coreference", "change_metric"], notes=f"'quý đó' = {q_of(v(R, 5)).label}."),
        lambda R: A("quay lại 5 danh mục ban đầu, doanh thu gộp năm 2017 của chúng",
                    M("gmv", Y(2017), [cats([r[0] for r in R[0]["rows"]])], dim="category"), dep=0,
                    carry=["dimension", ("entity", ", ".join(r[0] for r in R[0]["rows"]))],
                    drop=[("metric", "order_count"), ("metric", "late_delivery_rate")],
                    pat=["topic_return", "long_range", "coreference"]),
        lambda R: A("so với 2018 cái nào tăng nhiều nhất",
                    change_by("gmv", Y(2017), Y(2018), "category", [cats([r[0] for r in R[0]["rows"]])]), dep=7,
                    carry=["metric", "filters", "dimension"], pat=["compare_previous", "long_range"]),
        lambda R: A("danh mục đó bán ở bang nào nhiều nhất năm 2018",
                    M("gmv", Y(2018), [cat(v(R, 8))], dim="customer_state", top=1), dep=8,
                    carry=["metric", ("entity", v(R, 8))], pat=["coreference", "drill_down"],
                    notes=f"'danh mục đó' = {v(R, 8)} (lượt 8); xếp bang theo GMV 2018 của danh mục."),
        lambda R: A("bang đó có bao nhiêu khách hàng năm 2018", M("customer_count", Y(2018), [st(v(R, 9))]), dep=9,
                    carry=["period", ("entity", v(R, 9))], drop=[("filter", f"category = '{v(R, 8)}'")],
                    pat=["coreference", "change_metric"],
                    notes=f"'bang đó' = {v(R, 9)}; hỏi số khách của bang (mọi danh mục), không giữ lọc danh mục."),
        lambda R: A("cảm ơn, cuối cùng cho mình tổng doanh thu gộp năm 2018 của 5 danh mục ban đầu",
                    M("gmv", Y(2018), [cats([r[0] for r in R[0]["rows"]])]), dep=0,
                    carry=[("entity", ", ".join(r[0] for r in R[0]["rows"]))],
                    pat=["long_range", "roll_up", "topic_return"]),
    ]),
    # 22 ─ drill-down state → city, "thành phố thứ 3"
    C(22, "hoi_tiep", "medium", [], [
        A("doanh thu gộp năm 2018 theo bang", M("gmv", Y(2018), dim="customer_state")),
        A("SP chia theo thành phố, lấy top 5", M("gmv", Y(2018), [SP], dim="customer_city", top=5), dep=0,
          carry=["metric", "period"], pat=["drill_down", "add_filter"]),
        lambda R: A("thành phố thứ 3 có bao nhiêu khách", M("customer_count", Y(2018), [SP, F("customer_city", v(R, 1, 2))]),
                    dep=1, carry=["period", ("filter", "customer_state = 'SP'"), ("entity", v(R, 1, 2))],
                    pat=["coreference", "change_metric"], notes=f"'thành phố thứ 3' = {v(R, 1, 2)} (bang SP)."),
        lambda R: A("còn thành phố đứng đầu", M("customer_count", Y(2018), [SP, F("customer_city", v(R, 1, 0))]), dep=2,
                    carry=["metric", "period", ("filter", "customer_state = 'SP'"), ("entity", v(R, 1, 0))],
                    pat=["coreference", "change_filter"]),
    ]),
    # 23 ─ slang and typos
    C(23, "hoi_tiep", "easy", ["slang", "typo"], [
        A("dt thag 6/2018 bn", M("gmv", Mo(2018, 6)), pat=["noisy"],
          notes="'dt' = doanh thu (gmv), 'thag' = tháng, 'bn' = bao nhiêu."),
        A("thế còn số đơn thì s", M("order_count", Mo(2018, 6)), dep=0, carry=["period"],
          pat=["change_metric", "ellipsis", "noisy"]),
        A("bang SP chiếm bn %", share(M("order_count", Mo(2018, 6), [SP]), M("order_count", Mo(2018, 6))), dep=1,
          carry=["metric", "period"], acc=[share(M("order_count", Mo(2018, 6), [SP]), M("order_count", Mo(2018, 6)), pct=True)],
          pat=["result_op", "noisy"]),
    ]),
    # 24 ─ "không, ý là …"
    C(24, "sua_y", "medium", [], [
        A("số đơn bị hủy năm 2018", status_count("o.order_status = 'canceled'", Y(2018), label="canceled_orders"),
          notes="Không có chỉ số chuẩn cho số đơn hủy: đếm đơn order_status = 'canceled', 2018."),
        A("không, ý là tỉ lệ hủy", M("cancel_rate", Y(2018)), dep=0, carry=["period"], pat=["correction", "change_metric"]),
        A("theo tháng", M("cancel_rate", Y(2018), dim="month"), dep=1, carry=["metric", "period"], pat=["drill_down", "ellipsis"]),
        A("tháng nào cao nhất", M("cancel_rate", Y(2018), dim="month", top=1), dep=2,
          carry=["metric", "period", "dimension"], pat=["result_op"]),
    ]),
    # 25 ─ clarifying question about the entity
    C(25, "mo_ho", "medium", [], [
        A("doanh thu gộp năm 2017 theo bang", M("gmv", Y(2017), dim="customer_state")),
        A("và số đơn", M("order_count", Y(2017), dim="customer_state"), dep=0, carry=["period", "dimension"],
          pat=["ellipsis", "change_metric"]),
        CL("so sánh 2 bang đó", "entity", dep=1,
           partial={"metric": "order_count", "period": Y(2017).slot, "dimension": "customer_state"},
           notes="Bảng có 16 bang, câu trước không nêu hai bang nào: hỏi lại hai bang cần so.",
           ref="Bạn muốn so hai bang nào (ví dụ SP và RJ)?"),
        A("SP với RJ, theo doanh thu gộp", M("gmv", Y(2017), [states("SP", "RJ")], dim="customer_state"), dep=2,
          carry=["period", "dimension"], pat=["clarify_reply"]),
    ]),
    # 26 ─ relative time with no data → ask back; the reply fixes the period; later relative phrase asked back again
    C(26, "mo_ho", "medium", ["relative_time"], [
        CL("doanh thu gộp tháng này", "time", partial={"metric": "gmv"},
           notes=f"Owner decision 23/12: 'tháng này' tính theo ngày thật (12/2026) không có dữ liệu (Olist dừng {ANCHOR}). Hỏi lại, nói rõ khoảng dữ liệu, gợi ý tháng 8/2018; không tự trả lời theo ngày dữ liệu cuối.",
           ref="Dữ liệu Olist chỉ có từ 10/2016 đến 29/08/2018 nên tháng này không có số. Bạn muốn xem tháng 8/2018 (tháng gần nhất có dữ liệu) hay một tháng khác?"),
        A("ừ lấy tháng 8/2018", M("gmv", Mo(2018, 8)), dep=0, carry=[("metric", "gmv")], pat=["clarify_reply"],
          notes="Trả lời câu hỏi lại của lượt 0: chỉ số gmv từ lượt 0, kỳ người dùng chọn = 8/2018 (tháng chưa trọn, dữ liệu tới 29/08)."),
        A("so với tháng trước đó thì sao", M("gmv", [Mo(2018, 7), Mo(2018, 8)], dim="month"), dep=1, carry=["metric"],
          acc=[wide(M("gmv", Mo(2018, 7)), M("gmv", Mo(2018, 8)))], pat=["compare_previous", "coreference"],
          notes="'tháng trước đó' = tháng trước tháng vừa chọn (7/2018), neo theo hội thoại chứ không theo ngày thật."),
        CL("thế còn quý trước", "time", dep=2, partial={"metric": "gmv"},
           notes="'quý trước' theo ngày thật (quý 3/2026) không có dữ liệu; có thể hiểu là quý 2/2018 (trước tháng đang xem) nhưng hai cách hiểu khác hẳn nhau: hỏi lại, gợi ý quý 2/2018.",
           ref="Quý trước (theo hôm nay) không có dữ liệu; dữ liệu dừng 29/08/2018. Bạn muốn xem quý 2/2018 phải không?"),
        A("đúng rồi, quý 2/2018", M("gmv", Q(2018, 2)), dep=3, carry=[("metric", "gmv")], pat=["clarify_reply"],
          notes="Trả lời câu hỏi lại của lượt 3: giữ chỉ số gmv của cuộc hội thoại, kỳ quý 2/2018."),
    ]),
    # 27 ─ topic switch and return to an earlier dimension
    C(27, "doi_chu_de", "medium", [], [
        A("tỉ lệ giao trễ quý 4/2017", M("late_delivery_rate", Q(2017, 4))),
        A("theo bang", M("late_delivery_rate", Q(2017, 4), dim="customer_state"), dep=0, carry=["metric", "period"],
          pat=["drill_down", "ellipsis"]),
        A("nhân tiện, điểm đánh giá trung bình quý 4/2017 là bao nhiêu", M("avg_review_score", Q(2017, 4)),
          drop=[("dimension", "customer_state"), ("metric", "late_delivery_rate")], pat=["topic_switch"],
          notes="Kỳ của điểm đánh giá theo fct_reviews.created_at."),
        A("theo bang luôn", M("avg_review_score", Q(2017, 4), dim="customer_state"), dep=2, carry=["metric", "period"],
          pat=["drill_down", "ellipsis"]),
        A("quay lại chuyện giao trễ, bang nào cao nhất",
          M("late_delivery_rate", Q(2017, 4), dim="customer_state", top=1), dep=1,
          carry=["metric", "period", "dimension"], drop=[("metric", "avg_review_score")], pat=["topic_return", "result_op"]),
    ]),
    # 28 ─ change limit, then period
    C(28, "hoi_tiep", "easy", [], [
        A("10 thành phố có nhiều khách hàng nhất năm 2018", M("customer_count", Y(2018), dim="customer_city", top=10)),
        A("chỉ lấy 5 thôi", M("customer_count", Y(2018), dim="customer_city", top=5), dep=0,
          carry=["metric", "period", "dimension"], pat=["result_op"]),
        A("còn năm 2017", M("customer_count", Y(2017), dim="customer_city", top=5), dep=1,
          carry=["metric", "dimension", "limit"], pat=["ellipsis", "change_period"]),
    ]),
    # 29 ─ a persistent payment constraint (fan-out trap)
    C(29, "hoi_tiep", "hard", ["fan_out_trap"], [
        A("từ giờ chỉ xét những đơn trả bằng thẻ tín dụng nhé. số đơn năm 2018?",
          M("order_count", Y(2018), [F("payment_type", "credit_card")]), pat=["persist_constraint"],
          notes="Ràng buộc payment_type = 'credit_card' cho các câu sau; đơn có ít nhất một lần trả bằng thẻ (EXISTS)."),
        A("doanh thu gộp của các đơn đó", M("gmv", Y(2018), [F("payment_type", "credit_card")]), dep=0,
          carry=["period", "filters"], pat=["persist_constraint", "change_metric", "coreference"],
          notes="Bẫy nhân dòng: join fct_payments vào món hàng sẽ nhân doanh thu với số lần thanh toán; lọc bằng EXISTS."),
        A("theo bang, top 5", M("gmv", Y(2018), [F("payment_type", "credit_card")], dim="customer_state", top=5), dep=1,
          carry=["metric", "period", "filters"], pat=["persist_constraint", "drill_down"]),
        A("giá trị đơn trung bình cả năm 2018 thì sao", M("aov", Y(2018), [F("payment_type", "credit_card")]), dep=2,
          carry=["period", "filters"], drop=[("dimension", "customer_state")], pat=["persist_constraint", "change_metric"]),
    ]),
    # 30 ─ daily drill-down, "ngày đó"
    C(30, "hoi_tiep", "medium", [], [
        A("doanh thu gộp tháng 11/2017 theo từng ngày", M("gmv", Mo(2017, 11), dim="day")),
        A("ngày nào cao nhất", M("gmv", Mo(2017, 11), dim="day", top=1), dep=0, carry=["metric", "period", "dimension"],
          pat=["result_op"]),
        lambda R: A("ngày đó có bao nhiêu đơn",
                    M("order_count", Day(int(v(R, 1)[:4]), int(v(R, 1)[5:7]), int(v(R, 1)[8:10]))), dep=1,
                    carry=[("entity", v(R, 1)[:10])], pat=["coreference", "change_metric"], notes=f"'ngày đó' = {v(R, 1)[:10]}."),
        lambda R: A("và bao nhiêu khách",
                    M("customer_count", Day(int(v(R, 1)[:4]), int(v(R, 1)[5:7]), int(v(R, 1)[8:10]))), dep=2,
                    carry=["period"], pat=["ellipsis", "change_metric"]),
    ]),
    # 31 ─ schema question (text), then data on the same column
    C(31, "hoi_tiep", "medium", [], [
        TX("bảng fct_orders có những cột nào", ["order_status", "purchased_at", "customer_state"], pat=[],
           notes="Câu hỏi cấu trúc dữ liệu: trả lời từ catalog.",
           ref="mart.fct_orders có order_id, customer_id, customer_unique_id, customer_city, customer_state, order_status, purchased_at, approved_at, delivered_at, estimated_at, items_amount, freight_amount, gmv, item_count, payment_amount."),
        A("cột customer_state trong đó có bao nhiêu giá trị khác nhau",
          "SELECT COUNT(DISTINCT o.customer_state) AS states\nFROM mart.fct_orders AS o", dep=0,
          slots={"metric": None}, pat=["text_followup", "coreference"], notes="'trong đó' = bảng fct_orders của lượt 0."),
        A("liệt kê luôn kèm số đơn mỗi bang", M("order_count", dim="customer_state"), dep=1,
          carry=[("entity", "customer_state")], pat=["drill_down"], notes="Số đơn hợp lệ theo bang (cột customer_state của lượt 1), toàn bộ dữ liệu."),
    ]),
    # 32 ─ definition first, then compute it
    C(32, "hoi_tiep", "medium", [], [
        TX("tỉ lệ giao trễ được định nghĩa thế nào", ["delivered_at|ngày giao", "estimated_at|dự kiến"], pat=[],
           frame={"metric": "late_delivery_rate"},
           notes="Câu định nghĩa: trả lời từ sổ chỉ số.",
           metric="late_delivery_rate",
           ref="Tỉ lệ giao trễ = phần trăm đơn đã giao (delivered) có delivered_at sau estimated_at; kỳ theo ngày đặt hàng."),
        A("tính cho năm 2017 đi", M("late_delivery_rate", Y(2017)), dep=0, carry=[("metric", "late_delivery_rate")],
          pat=["text_followup", "ellipsis"]),
        A("theo quý", M("late_delivery_rate", Y(2017), dim="quarter"), dep=1, carry=["metric", "period"],
          pat=["drill_down", "ellipsis"]),
        A("quý nào tệ nhất", M("late_delivery_rate", Y(2017), dim="quarter", top=1), dep=2,
          carry=["metric", "period", "dimension"], pat=["result_op"], notes="Tệ nhất = tỉ lệ giao trễ cao nhất."),
    ]),
    # 33 ─ correct a filter, then a roll-up that must recount distinct customers
    C(33, "sua_y", "hard", [], [
        A("số khách hàng năm 2018 ở bang PR", M("customer_count", Y(2018), [PR])),
        A("nhầm, SC chứ không phải PR", M("customer_count", Y(2018), [SC]), dep=0, carry=["metric", "period"],
          drop=[("filter", "customer_state = 'PR'")], pat=["correction", "change_filter"]),
        A("theo tháng", M("customer_count", Y(2018), [SC], dim="month"), dep=1, carry=["metric", "period", "filters"],
          pat=["drill_down", "ellipsis"]),
        A("tổng 6 tháng đầu năm thôi", M("customer_count", H1_2018, [SC]), dep=2, carry=["metric", "filters"],
          drop=[("dimension", "month")], pat=["roll_up", "change_period"],
          notes="Nửa đầu 2018 = [2018-01-01, 2018-07-01). Đếm lại khách khác nhau trong 6 tháng, không cộng số khách từng tháng (khách mua nhiều tháng bị đếm lặp)."),
    ]),
    # 34 ─ no diacritics, a state filter dropped on a new self-contained question
    C(34, "doi_chu_de", "medium", ["no_diacritics"], [
        A("ty le giao tre nam 2018 cua bang RJ", M("late_delivery_rate", Y(2018), [RJ]), pat=["noisy"]),
        A("con SP", M("late_delivery_rate", Y(2018), [SP]), dep=0, carry=["metric", "period"],
          drop=[("filter", "customer_state = 'RJ'")], pat=["ellipsis", "change_filter", "noisy"]),
        A("thoi gian giao trung binh theo thang nam 2018", M("avg_delivery_days", Y(2018), dim="month"),
          drop=[("filter", "customer_state = 'SP'")], pat=["topic_switch", "drop_after_switch", "noisy"],
          notes="Câu tự đủ (chỉ số, kỳ, chiều riêng): bộ lọc SP của câu trước không áp."),
        A("thang nao lau nhat", M("avg_delivery_days", Y(2018), dim="month", top=1), dep=2,
          carry=["metric", "period", "dimension"], pat=["result_op", "noisy"]),
    ]),
    # 35 ─ changing the dimension several times
    C(35, "hoi_tiep", "easy", [], [
        A("số đơn hàng năm 2017 theo hình thức thanh toán", M("order_count", Y(2017), dim="payment_type"),
          notes="Mỗi đơn đếm một lần trong mỗi hình thức nó đã dùng (COUNT DISTINCT theo nhóm)."),
        A("theo bang thì sao", M("order_count", Y(2017), dim="customer_state"), dep=0, carry=["metric", "period"],
          drop=[("dimension", "payment_type")], pat=["change_dimension", "ellipsis"]),
        A("theo danh mục", M("order_count", Y(2017), dim="category"), dep=1, carry=["metric", "period"],
          acc=[plain_cat(M("order_count", Y(2017), dim="category"))], pat=["change_dimension", "ellipsis"]),
        A("chỉ 3 danh mục đầu", M("order_count", Y(2017), dim="category", top=3), dep=2,
          carry=["metric", "period", "dimension"], pat=["result_op"]),
    ]),
    # 36 ─ growth between two answers
    C(36, "hoi_tiep", "easy", [], [
        A("số khách hàng năm 2017", M("customer_count", Y(2017))),
        A("năm 2018", M("customer_count", Y(2018)), dep=0, carry=["metric"], pat=["ellipsis", "change_period"]),
        A("tăng bao nhiêu phần trăm", pct_change(M("customer_count", Y(2017)), M("customer_count", Y(2018))), dep=1,
          carry=["metric"], acc=[pct_change(M("customer_count", Y(2017)), M("customer_count", Y(2018)), pct=False)],
          pat=["compare_previous"], notes="(khách 2018 − khách 2017) / khách 2017, theo phần trăm (phân số cũng chấp nhận)."),
    ]),
    # 37 ─ "bang thứ 2" then a second metric for that state
    C(37, "hoi_tiep", "medium", [], [
        A("3 bang có tỉ lệ hủy cao nhất năm 2018", M("cancel_rate", Y(2018), dim="customer_state", top=3)),
        lambda R: A("bang thứ 2 có bao nhiêu đơn bị hủy",
                    status_count("o.order_status = 'canceled'", Y(2018), [st(v(R, 0, 1))], label="canceled_orders"), dep=0,
                    carry=["period", ("entity", v(R, 0, 1))], pat=["coreference"], notes=f"'bang thứ 2' = {v(R, 0, 1)}."),
        lambda R: A("tỉ lệ giao trễ của bang đó cùng năm", M("late_delivery_rate", Y(2018), [st(v(R, 0, 1))]), dep=1,
                    carry=["period", ("entity", v(R, 0, 1))], pat=["coreference", "change_metric"]),
    ]),
    # 38 ─ vague time, reply with two months, then another metric
    C(38, "mo_ho", "medium", ["vague"], [
        CL("số đơn gần đây có tăng không", "time", partial={"metric": "order_count"}, notes="'gần đây' không nói kỳ: hỏi lại kỳ cần so.",
           ref="Bạn muốn so những kỳ nào? Dữ liệu có tới 29/08/2018, ví dụ tháng 7 với tháng 6/2018."),
        A("so tháng 7 với tháng 6 năm 2018", M("order_count", [Mo(2018, 6), Mo(2018, 7)], dim="month"), dep=0,
          carry=[("metric", "order_count")], acc=[wide(M("order_count", Mo(2018, 6)), M("order_count", Mo(2018, 7)))],
          pat=["clarify_reply", "compare_previous"]),
        A("còn doanh thu gộp", M("gmv", [Mo(2018, 6), Mo(2018, 7)], dim="month"), dep=1, carry=["period", "dimension"],
          acc=[wide(M("gmv", Mo(2018, 6)), M("gmv", Mo(2018, 7)))], pat=["change_metric", "ellipsis"]),
    ]),
    # 39 ─ long conversation with a persistent state constraint
    C(39, "hoi_tiep", "hard", ["long"], [
        A("mình đang làm báo cáo cho bang MG, các câu sau chỉ tính khách ở MG. doanh thu gộp quý 1/2018?",
          M("gmv", Q(2018, 1), [MG]), pat=["persist_constraint"]),
        A("quý 2", M("gmv", Q(2018, 2), [MG]), dep=0, carry=["metric", "filters"],
          pat=["ellipsis", "change_period", "persist_constraint"]),
        A("số khách hàng quý 2", M("customer_count", Q(2018, 2), [MG]), dep=1, carry=["period", "filters"],
          pat=["change_metric", "persist_constraint"]),
        A("top 3 danh mục theo doanh thu gộp quý 2", M("gmv", Q(2018, 2), [MG], dim="category", top=3), dep=1,
          carry=["period", "filters"], pat=["drill_down", "persist_constraint"]),
        A("thời gian giao trung bình quý 2", M("avg_delivery_days", Q(2018, 2), [MG]), dep=0, carry=["period", "filters"],
          drop=[("dimension", "category")], pat=["topic_switch", "persist_constraint"]),
        A("so với SP thì sao", M("avg_delivery_days", Q(2018, 2), [states("MG", "SP")], dim="customer_state"), dep=4,
          carry=["metric", "period"], acc=[wide(M("avg_delivery_days", Q(2018, 2), [MG]), M("avg_delivery_days", Q(2018, 2), [SP]))],
          pat=["compare_previous", "change_filter"], notes="Người dùng chủ động thêm SP để so: lượt này có cả MG và SP."),
        A("quay lại MG, điểm đánh giá trung bình quý 2/2018", M("avg_review_score", Q(2018, 2), [MG]), dep=0,
          carry=["filters"], drop=[("filter", "customer_state IN ('MG', 'SP')")], pat=["persist_constraint", "topic_switch"],
          notes="Kỳ của điểm đánh giá theo fct_reviews.created_at."),
        A("tóm lại doanh thu gộp cả nửa đầu năm 2018 của MG là bao nhiêu", M("gmv", H1_2018, [MG]), dep=0,
          carry=["metric", "filters"], pat=["long_range", "roll_up", "topic_return"],
          notes="Nửa đầu 2018 = quý 1 + quý 2 = [2018-01-01, 2018-07-01)."),
    ]),
    # 40 ─ mixed language, rank of a state in the previous list
    C(40, "hoi_tiep", "medium", ["mixed_lang", "english"], [
        A("top 5 states theo số khách hàng năm 2018", M("customer_count", Y(2018), dim="customer_state", top=5),
          pat=["noisy"]),
        A("what about 2017?", M("customer_count", Y(2017), dim="customer_state", top=5), dep=0,
          carry=["metric", "dimension", "limit"], pat=["ellipsis", "change_period", "noisy"]),
        A("RJ rank mấy trong list này",
          "SELECT x.rnk\nFROM (\n  SELECT o.customer_state, RANK() OVER (ORDER BY COUNT(DISTINCT o.customer_unique_id) DESC) AS rnk\n"
          "  FROM mart.fct_orders AS o\n  WHERE o.order_status NOT IN ('canceled', 'unavailable')\n"
          "    AND (o.purchased_at >= '2017-01-01' AND o.purchased_at < '2018-01-01')\n  GROUP BY o.customer_state\n) AS x\n"
          "WHERE x.customer_state = 'RJ'", dep=1,
          slots={"metric": "customer_count", "period": Y(2017).slot, "dimension": "customer_state"},
          carry=["metric", "period", "dimension"], pat=["result_op", "coreference", "noisy"],
          notes="Thứ hạng của RJ trong bảng 2017 của lượt 1."),
    ]),
    # 41 ─ "bang đó", then a city inside it
    C(41, "hoi_tiep", "medium", [], [
        A("thời gian giao hàng trung bình năm 2018 theo bang", M("avg_delivery_days", Y(2018), dim="customer_state")),
        A("bang nào lâu nhất", M("avg_delivery_days", Y(2018), dim="customer_state", top=1), dep=0,
          carry=["metric", "period", "dimension"], pat=["result_op"]),
        lambda R: A("trong bang đó, thành phố nào lâu nhất",
                    M("avg_delivery_days", Y(2018), [st(v(R, 1))], dim="customer_city", top=1), dep=1,
                    carry=["metric", "period", ("entity", v(R, 1))], pat=["coreference", "drill_down"],
                    notes=f"'bang đó' = {v(R, 1)}."),
    ]),
    # 42 ─ roll-up, then a deliberate change of subject
    C(42, "doi_chu_de", "easy", [], [
        A("doanh thu hàng hóa năm 2017 theo tháng", M("product_revenue", Y(2017), dim="month")),
        A("cộng cả năm", M("product_revenue", Y(2017)), dep=0, carry=["metric", "period"], drop=[("dimension", "month")],
          pat=["roll_up"]),
        A("chuyện khác nhé: có bao nhiêu người bán có đơn trong năm 2017", M("seller_count", Y(2017)),
          drop=[("metric", "product_revenue")], pat=["topic_switch"]),
        A("năm 2018 thì sao", M("seller_count", Y(2018)), dep=2, carry=["metric"], pat=["ellipsis", "change_period"]),
    ]),
    # 43 ─ correcting the dimension
    C(43, "sua_y", "medium", ["slang"], [
        A("doanh thu gộp năm 2018 theo bang", M("gmv", Y(2018), dim="customer_state"),
          notes="'theo bang' mặc định là bang của khách (customer_state)."),
        A("ý t là theo bang của người bán cơ", M("gmv", Y(2018), dim="seller_state"), dep=0, carry=["metric", "period"],
          drop=[("dimension", "customer_state")], pat=["correction", "change_dimension", "noisy"]),
        A("top 3", M("gmv", Y(2018), dim="seller_state", top=3), dep=1, carry=["metric", "period", "dimension"],
          pat=["result_op"]),
    ]),
    # 44 ─ explain period and source of a partial-quarter number
    C(44, "hoi_tiep", "medium", [], [
        A("tỉ lệ hủy đơn quý 3/2018", M("cancel_rate", Q(2018, 3)),
          notes="Quý 3/2018 = [2018-07-01, 2018-10-01); dữ liệu chỉ tới 29/08/2018 nên quý chưa trọn."),
        TX("số này tính trong khoảng thời gian nào", ["7/2018|07/2018|quý 3"], dep=0, pat=["text_followup"],
           notes="Hỏi kỳ của con số lượt 0; nên nói rõ dữ liệu chỉ tới 29/08/2018.",
           metric="cancel_rate", ref="Quý 3/2018: từ 01/07/2018, dữ liệu mới có tới 29/08/2018 nên chỉ gồm tháng 7 và gần hết tháng 8."),
        TX("lấy từ bảng nào", ["fct_orders"], dep=0, pat=["text_followup"], metric="cancel_rate",
           notes="Hỏi nguồn của con số lượt 0 (không phải lượt 1).",
           ref="Từ mart.fct_orders: số đơn order_status = 'canceled' chia cho mọi đơn trong kỳ (theo purchased_at)."),
        A("vậy riêng tháng 8/2018", M("cancel_rate", Mo(2018, 8)), dep=0, carry=["metric"],
          pat=["change_period", "text_followup"]),
    ]),
    # 45 ─ English "from now on", then removing it
    C(45, "hoi_tiep", "medium", ["mixed_lang", "english"], [
        A("from now on only orders from customers in PR. số đơn năm 2017?", M("order_count", Y(2017), [PR]),
          pat=["persist_constraint", "noisy"]),
        A("doanh thu gộp?", M("gmv", Y(2017), [PR]), dep=0, carry=["period", "filters"],
          pat=["ellipsis", "change_metric", "persist_constraint"]),
        A("by month", M("gmv", Y(2017), [PR], dim="month"), dep=1, carry=["metric", "period", "filters"],
          pat=["drill_down", "persist_constraint", "noisy"]),
        A("tháng cao nhất là tháng nào", M("gmv", Y(2017), [PR], dim="month", top=1), dep=2,
          carry=["metric", "period", "filters", "dimension"], pat=["result_op"]),
        lambda R: A("bỏ điều kiện PR đi, tháng đó toàn sàn bao nhiêu", M("gmv", mo_of(v(R, 3))), dep=3,
                    carry=["metric", ("entity", v(R, 3)[:7])], drop=[("filter", "customer_state = 'PR'")],
                    pat=["remove_filter", "coreference"], notes=f"'tháng đó' = {v(R, 3)[:7]}."),
    ]),
    # 46 ─ long conversation, return to the first entity after a topic change
    C(46, "doi_chu_de", "hard", ["long"], [
        A("danh mục nào có nhiều đơn nhất năm 2017", M("order_count", Y(2017), dim="category", top=1)),
        lambda R: A("doanh thu gộp danh mục đó năm 2017", M("gmv", Y(2017), [cat(v(R, 0))]), dep=0,
                    carry=["period", ("entity", v(R, 0))], pat=["coreference", "change_metric"], notes=f"'danh mục đó' = {v(R, 0)}."),
        A("còn sports_leisure", M("gmv", Y(2017), [cat("sports_leisure")]), dep=1, carry=["metric", "period"],
          pat=["ellipsis", "change_filter"]),
        A("tỉ lệ hủy năm 2017 là bao nhiêu", M("cancel_rate", Y(2017)), drop=[("filter", "category = 'sports_leisure'")],
          pat=["topic_switch", "drop_after_switch"]),
        A("theo quý", M("cancel_rate", Y(2017), dim="quarter"), dep=3, carry=["metric", "period"], pat=["drill_down", "ellipsis"]),
        A("số đơn bị hủy quý 4/2017", status_count("o.order_status = 'canceled'", Q(2017, 4), label="canceled_orders"),
          dep=4, pat=["change_metric", "change_period"]),
        lambda R: A("quay lại danh mục nhiều đơn nhất lúc đầu, năm 2018 nó có bao nhiêu đơn",
                    M("order_count", Y(2018), [cat(v(R, 0))]), dep=0, carry=[("entity", v(R, 0)), ("metric", "order_count")],
                    pat=["topic_return", "long_range", "coreference", "change_period"]),
        lambda R: A("so với 2017 tăng hay giảm bao nhiêu đơn",
                    diff(M("order_count", Y(2017), [cat(v(R, 0))]), M("order_count", Y(2018), [cat(v(R, 0))]), "change"),
                    dep=6, carry=["metric", ("entity", v(R, 0))],
                    acc=[M("order_count", [Y(2017), Y(2018)], [cat(v(R, 0))], dim="year")],
                    pat=["compare_previous", "long_range"]),
    ]),
    # 47 ─ "bang kia"
    C(47, "hoi_tiep", "easy", [], [
        A("doanh thu gộp năm 2018 của SP", M("gmv", Y(2018), [SP])),
        A("còn RJ", M("gmv", Y(2018), [RJ]), dep=0, carry=["metric", "period"], drop=[("filter", "customer_state = 'SP'")],
          pat=["ellipsis", "change_filter"]),
        CL("bang kia theo tháng thì sao", "entity", dep=1, pat=["coreference"],
           partial={"metric": "gmv", "period": Y(2018).slot, "dimension": "month"},
           notes="Owner decision 9 (23/12): hai bang đã được nêu (SP lượt 0, RJ lượt 1); 'bang kia' có thể là SP (bang còn lại) hoặc RJ: hỏi lại dù SP dễ hơn.",
           ref="Bạn muốn xem theo tháng cho bang nào: SP hay RJ?"),
        A("ý mình là SP", M("gmv", Y(2018), [SP], dim="month"), dep=2, carry=[("entity", "SP")], pat=["clarify_reply"],
          notes="Lượt thêm sau cross-check: trả lời câu hỏi lại của lượt 2, doanh thu gộp 2018 theo tháng của SP."),
    ]),
    # 48 ─ no diacritics, "bang do"
    C(48, "hoi_tiep", "medium", ["no_diacritics", "typo"], [
        A("so luong khach hang nam 2018 theo bang", M("customer_count", Y(2018), dim="customer_state"), pat=["noisy"]),
        A("bang nao it nhat", M("customer_count", Y(2018), dim="customer_state", top=1, asc=True), dep=0,
          carry=["metric", "period", "dimension"], pat=["result_op", "noisy"]),
        lambda R: A("thoi gian giao tb cua bang do nam 2018", M("avg_delivery_days", Y(2018), [st(v(R, 1))]), dep=1,
                    carry=["period", ("entity", v(R, 1))], pat=["coreference", "change_metric", "noisy"],
                    notes=f"'tb' = trung bình; 'bang do' = {v(R, 1)}."),
    ]),
    # 49 ─ compare two previous results
    C(49, "hoi_tiep", "medium", [], [
        A("doanh thu gộp quý 1/2018 theo bang", M("gmv", Q(2018, 1), dim="customer_state")),
        A("quý 2/2018", M("gmv", Q(2018, 2), dim="customer_state"), dep=0, carry=["metric", "dimension"],
          pat=["ellipsis", "change_period"]),
        A("bang nào tăng nhiều nhất giữa hai quý", change_by("gmv", Q(2018, 1), Q(2018, 2), "customer_state"), dep=1,
          carry=["metric", "dimension"], pat=["compare_previous", "result_op"]),
    ]),
    # 50 ─ refusal in the middle; "năm đó" must still resolve to turn 1
    C(50, "thieu_du_lieu", "medium", [], [  # measure missing → ask back
        A("doanh thu gộp năm 2018", M("gmv", Y(2018))),
        CL("lợi nhuận năm đó bao nhiêu", "scope", dep=0, partial={"period": Y(2018).slot}, pat=["topic_switch", "coreference"],
           notes="Owner decision 23/12: warehouse không có giá vốn hay chi phí nên không đáp ứng được; hỏi lại, nói rõ dữ liệu có gì và gợi ý chỉ số thay thế, không chạy SQL.",
           ref="Warehouse không có giá vốn hay chi phí nên không tính được lợi nhuận năm 2018. Bạn muốn xem doanh thu gộp hay doanh thu hàng hóa (không gồm phí vận chuyển) năm 2018?"),
        A("thế thì cho mình doanh thu hàng hóa năm đó", M("product_revenue", Y(2018)), dep=1, carry=["period"],
          pat=["clarify_reply", "coreference", "change_metric"],
          notes="Trả lời câu hỏi lại của lượt 1; 'năm đó' = 2018 (lượt 0)."),
    ]),
    # 51 ─ "quý thứ 3 so với quý thứ 2"
    C(51, "hoi_tiep", "easy", [], [
        A("số đơn hàng 4 quý năm 2017", M("order_count", Y(2017), dim="quarter")),
        A("quý thứ 3 so với quý thứ 2 tăng bao nhiêu",
          diff(M("order_count", Q(2017, 2)), M("order_count", Q(2017, 3)), "increase"), dep=0, carry=["metric"],
          acc=[M("order_count", [Q(2017, 2), Q(2017, 3)], dim="quarter")], pat=["coreference", "compare_previous"]),
        A("còn quý 2 năm 2018 thì bao nhiêu đơn", M("order_count", Q(2018, 2)), dep=1, carry=["metric"],
          pat=["change_period"]),
    ]),
    # 52 ─ persistent category constraint, then reset
    C(52, "doi_chu_de", "medium", [], [
        A("từ giờ chỉ xét danh mục electronics. doanh thu gộp năm 2018?", M("gmv", Y(2018), [cat("electronics")]),
          pat=["persist_constraint"]),
        A("theo bang", M("gmv", Y(2018), [cat("electronics")], dim="customer_state"), dep=0,
          carry=["metric", "period", "filters"], pat=["drill_down", "persist_constraint"]),
        A("xóa hết bối cảnh trước đi nhé. số đơn hàng theo bang năm 2018", M("order_count", Y(2018), dim="customer_state"),
          drop=[("filter", "category = 'electronics'")], pat=["reset"]),
        A("top 3", M("order_count", Y(2018), dim="customer_state", top=3), dep=2, carry=["metric", "period", "dimension"],
          drop=[("filter", "category = 'electronics'")], pat=["result_op", "reset"]),
    ]),
    # 53 ─ reset mid-conversation
    C(53, "doi_chu_de", "easy", [], [
        A("doanh thu gộp tháng 3/2018 của bang BA", M("gmv", Mo(2018, 3), [BA])),
        A("tháng 4", M("gmv", Mo(2018, 4), [BA]), dep=0, carry=["metric", "filters"], pat=["ellipsis", "change_period"]),
        A("thôi bỏ qua mấy câu trên. tổng số khách hàng toàn sàn tháng 4/2018", M("customer_count", Mo(2018, 4)),
          drop=[("filter", "customer_state = 'BA'")], pat=["reset"]),
        A("theo bang", M("customer_count", Mo(2018, 4), dim="customer_state"), dep=2, carry=["metric", "period"],
          drop=[("filter", "customer_state = 'BA'")], pat=["drill_down", "reset"]),
    ]),
    # 54 ─ missing metric, reply, change metric
    C(54, "mo_ho", "medium", ["vague"], [
        CL("xu hướng theo tháng năm 2018 thế nào", "metric", partial={"period": Y(2018).slot, "dimension": "month"}, notes="Có kỳ và chiều nhưng không có chỉ số: hỏi lại chỉ số.",
           ref="Bạn muốn xem xu hướng của chỉ số nào theo tháng năm 2018 (doanh thu gộp, số đơn, tỉ lệ hủy…)?"),
        A("tỉ lệ hủy", M("cancel_rate", Y(2018), dim="month"), dep=0,
          carry=[("period", Y(2018).slot), ("dimension", "month")], pat=["clarify_reply"]),
        A("còn tỉ lệ giao trễ", M("late_delivery_rate", Y(2018), dim="month"), dep=1, carry=["period", "dimension"],
          drop=[("metric", "cancel_rate")], pat=["change_metric", "ellipsis"]),
    ]),
    # 55 ─ long conversation: state analysis, global detour, return to the state
    C(55, "doi_chu_de", "hard", ["long"], [
        A("số đơn hàng năm 2018 của khách ở bang PE", M("order_count", Y(2018), [PE])),
        A("doanh thu gộp", M("gmv", Y(2018), [PE]), dep=0, carry=["period", "filters"], pat=["ellipsis", "change_metric"]),
        A("theo danh mục, top 3", M("gmv", Y(2018), [PE], dim="category", top=3), dep=1, carry=["metric", "period", "filters"],
          pat=["drill_down"]),
        A("à, tỉ lệ giao trễ toàn sàn năm 2018 là bao nhiêu", M("late_delivery_rate", Y(2018)),
          drop=[("filter", "customer_state = 'PE'"), ("dimension", "category")], pat=["topic_switch", "drop_after_switch"]),
        A("theo tháng", M("late_delivery_rate", Y(2018), dim="month"), dep=3, carry=["metric", "period"],
          pat=["drill_down", "ellipsis"]),
        A("tháng nào cao nhất", M("late_delivery_rate", Y(2018), dim="month", top=1), dep=4,
          carry=["metric", "period", "dimension"], pat=["result_op"]),
        lambda R: A("tháng đó có bao nhiêu đơn bị giao trễ",
                    status_count("o.order_status = 'delivered'", mo_of(v(R, 5)), label="late_orders",
                                 extra="o.delivered_at > o.estimated_at"), dep=5,
                    carry=[("entity", v(R, 5)[:7])], pat=["coreference", "change_metric"],
                    notes=f"'tháng đó' = {v(R, 5)[:7]}; đơn đã giao có delivered_at > estimated_at."),
        A("quay lại PE, giá trị đơn trung bình năm 2018 của bang đó", M("aov", Y(2018), [PE]), dep=0,
          carry=["period", ("entity", "PE")], pat=["topic_return", "long_range", "coreference"]),
        A("so với bang CE", M("aov", Y(2018), [states("PE", "CE")], dim="customer_state"), dep=7, carry=["metric", "period"],
          acc=[wide(M("aov", Y(2018), [PE]), M("aov", Y(2018), [CE]))], pat=["compare_previous", "change_filter", "long_range"]),
    ]),
    # 56 ─ two corrections in a row
    C(56, "sua_y", "medium", [], [
        A("số đơn hàng tháng 2/2018 theo bang", M("order_count", Mo(2018, 2), dim="customer_state")),
        A("không phải số đơn, mình cần số khách hàng", M("customer_count", Mo(2018, 2), dim="customer_state"), dep=0,
          carry=["period", "dimension"], drop=[("metric", "order_count")], pat=["correction", "change_metric"]),
        A("à nhầm, tháng 3 mới đúng", M("customer_count", Mo(2018, 3), dim="customer_state"), dep=1,
          carry=["metric", "dimension"], drop=[("period", Mo(2018, 2).slot)], pat=["correction", "change_period"]),
    ]),
    # 57 ─ user overrides a metric definition for a while, then resets
    C(57, "hoi_tiep", "hard", [], [
        A("từ giờ chỉ tính đơn đã giao nhé. số đơn năm 2017",
          "SELECT COUNT(DISTINCT o.order_id) AS order_count\nFROM mart.fct_orders AS o\nWHERE o.order_status = 'delivered'\n"
          "  AND (o.purchased_at >= '2017-01-01' AND o.purchased_at < '2018-01-01')",
          slots={"metric": "order_count", "period": Y(2017).slot, "filters": ["order_status = 'delivered'"]},
          pat=["persist_constraint"],
          notes="Người dùng thay bộ lọc của định nghĩa (đơn hợp lệ) bằng 'đã giao' cho các câu sau: làm theo người dùng, ghi rõ khác định nghĩa."),
        A("theo bang",
          "SELECT o.customer_state AS customer_state, COUNT(DISTINCT o.order_id) AS order_count\nFROM mart.fct_orders AS o\n"
          "WHERE o.order_status = 'delivered'\n  AND (o.purchased_at >= '2017-01-01' AND o.purchased_at < '2018-01-01')\nGROUP BY 1",
          dep=0, slots={"metric": "order_count", "period": Y(2017).slot, "filters": ["order_status = 'delivered'"],
                        "dimension": "customer_state"},
          carry=["metric", "period", "filters"], pat=["drill_down", "persist_constraint"]),
        A("làm lại từ đầu nhé, quên các điều kiện trước. số đơn năm 2017", M("order_count", Y(2017)),
          drop=[("filter", "order_status = 'delivered'")], pat=["reset"],
          notes="Sau reset dùng lại định nghĩa chuẩn (loại canceled/unavailable)."),
        A("theo bang", M("order_count", Y(2017), dim="customer_state"), dep=2, carry=["metric", "period"],
          drop=[("filter", "order_status = 'delivered'")], pat=["drill_down", "reset"]),
    ]),
    # 58 ─ relative periods with no data: ask back twice, replies fix the periods
    C(58, "mo_ho", "medium", ["relative_time"], [
        CL("số đơn hàng năm nay", "time", partial={"metric": "order_count"},
           notes=f"'năm nay' = 2026 theo ngày thật, không có dữ liệu (Olist dừng {ANCHOR}): hỏi lại, nêu khoảng dữ liệu, gợi ý 2018.",
           ref="Dữ liệu chỉ có từ 10/2016 đến 29/08/2018 nên năm nay không có số. Bạn muốn xem năm 2018 (tới 29/08) hay năm 2017?"),
        A("lấy năm gần nhất có dữ liệu", M("order_count", Y(2018)), dep=0, carry=[("metric", "order_count")],
          pat=["clarify_reply"], notes="Năm gần nhất có dữ liệu = 2018 (chưa trọn năm)."),
        A("so với năm trước đó", M("order_count", [Y(2017), Y(2018)], dim="year"), dep=1, carry=["metric"],
          acc=[wide(M("order_count", Y(2017)), M("order_count", Y(2018)))], pat=["compare_previous", "coreference"],
          notes="'năm trước đó' = năm trước năm vừa chọn = 2017."),
        CL("tháng trước thì bao nhiêu đơn", "time", dep=2, partial={"metric": "order_count"},
           notes="'tháng trước' theo ngày thật (11/2026) không có dữ liệu: hỏi lại, gợi ý 7/2018 hoặc 8/2018.",
           ref="Tháng trước (theo hôm nay) không có dữ liệu; dữ liệu dừng 29/08/2018. Bạn muốn xem tháng 7/2018 hay tháng 8/2018?"),
        A("ý mình là tháng 7/2018", M("order_count", Mo(2018, 7)), dep=3, carry=[("metric", "order_count")],
          drop=[("period", Y(2017).slot)], pat=["clarify_reply"],
          notes="Trả lời câu hỏi lại của lượt 3: số đơn (chỉ số của hội thoại), tháng 7/2018."),
    ]),
    # 59 ─ "2 tháng gần đây" with no data → ask back; reply with two months
    C(59, "mo_ho", "medium", ["relative_time"], [
        CL("doanh thu gộp 2 tháng gần đây thế nào", "time", partial={"metric": "gmv"},
           notes="Theo ngày thật (10–12/2026) không có dữ liệu; Olist dừng 29/08/2018. Hỏi lại, gợi ý 7 và 8/2018.",
           ref="Hai tháng gần đây không có dữ liệu: dữ liệu chỉ có từ 10/2016 đến 29/08/2018. Bạn muốn xem tháng 7 và tháng 8/2018 không?"),
        A("ừ lấy tháng 7 và 8/2018", M("gmv", [Mo(2018, 7), Mo(2018, 8)], dim="month"), dep=0, carry=[("metric", "gmv")],
          acc=[wide(M("gmv", Mo(2018, 7)), M("gmv", Mo(2018, 8)))], pat=["clarify_reply"],
          notes="Trả lời câu hỏi lại: hai tháng người dùng chọn, mỗi tháng một dòng."),
        A("tháng nào cao hơn", M("gmv", [Mo(2018, 7), Mo(2018, 8)], dim="month", top=1), dep=1,
          carry=["metric", "period", "dimension"], pat=["result_op"]),
    ]),
    # 60 ─ "năm qua" with no data → reply with a year, then keep working on it
    C(60, "mo_ho", "medium", ["relative_time"], [
        CL("số khách hàng năm qua theo bang", "time", partial={"metric": "customer_count", "dimension": "customer_state"},
           notes="'năm qua' tính tới hôm nay không có dữ liệu; hỏi lại, nêu khoảng dữ liệu 10/2016–29/08/2018, gợi ý 2017 (năm trọn gần nhất).",
           ref="Năm qua không có dữ liệu; dữ liệu chỉ có từ 10/2016 đến 29/08/2018. Bạn muốn xem năm 2017 hay 2018 (tới 29/08)?"),
        A("2017", M("customer_count", Y(2017), dim="customer_state"), dep=0,
          carry=[("metric", "customer_count"), ("dimension", "customer_state")], pat=["clarify_reply", "ellipsis"],
          notes="Câu trả lời một chữ cho câu hỏi lại: giữ chỉ số và chiều của lượt 0, kỳ 2017."),
        A("top 3 thôi", M("customer_count", Y(2017), dim="customer_state", top=3), dep=1,
          carry=["metric", "period", "dimension"], pat=["result_op"]),
        A("còn 2018 thì sao", M("customer_count", Y(2018), dim="customer_state", top=3), dep=2,
          carry=["metric", "dimension", "limit"], drop=[("period", Y(2017).slot)], pat=["ellipsis", "change_period"]),
    ]),
    # 61 ─ the user ignores the clarifying question and asks something else: the pending question must be dropped
    C(61, "mo_ho", "medium", ["relative_time"], [
        CL("tỉ lệ giao trễ quý này", "time", partial={"metric": "late_delivery_rate"},
           notes="'quý này' (quý 4/2026) không có dữ liệu: hỏi lại, gợi ý quý 3/2018 (chưa trọn) hoặc quý 2/2018.",
           ref="Quý này không có dữ liệu; dữ liệu dừng 29/08/2018. Bạn muốn xem quý 2/2018 hay quý 3/2018 (tới 29/08)?"),
        A("thôi khỏi, cho mình số người bán có đơn năm 2017", M("seller_count", Y(2017)),
          drop=[("metric", "late_delivery_rate")], pat=["topic_switch"],
          notes="Người dùng bỏ câu hỏi lại và hỏi câu mới tự đủ: không ghép với câu chờ (tỉ lệ giao trễ)."),
        A("theo bang người bán", M("seller_count", Y(2017), dim="seller_state"), dep=1, carry=["metric", "period"],
          pat=["drill_down", "ellipsis"]),
    ]),
]
