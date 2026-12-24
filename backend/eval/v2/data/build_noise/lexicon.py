"""Word lists of the noise generator (eval data only, never used by the LVDA pipeline).

Every replacement keeps the meaning: abbreviations and English terms are the ones Vietnamese analysts type in chat;
entity variants keep the entity recognisable (case, accents, one-letter slips, the usual short forms).
"""

from __future__ import annotations

# ---------------------------------------------------------------- abbreviations / teencode (phrase -> variants)
# Longest phrases first at match time. Guards (e.g. 'sản phẩm' -> 'sp' never next to the state SP) live in operators.py.
ABBREV: dict[str, list[str]] = {
    "doanh thu": ["dt", "d.thu"],
    "doanh số": ["ds"],
    "số lượng": ["sl"],
    "khách hàng": ["kh", "khách"],
    "đơn hàng": ["đh", "don"],
    "không": ["ko", "k", "hok", "hông"],
    "gì": ["j", "gi"],
    "bao nhiêu": ["bn", "bnhiu", "bao nhiu", "bnhiêu", "nhiêu"],
    "tháng": ["thg"],  # never a bare 'th': 'theo th' also reads 'theo thứ' (weekday)
    "trung bình": ["tb", "trbinh"],
    "sản phẩm": ["sp", "sphẩm"],
    "được": ["dc", "đc", "đk"],
    "với": ["vs", "w"],
    "như thế nào": ["ntn", "ntnao"],
    "thế nào": ["ntn", "thế nào z"],
    "vậy": ["v", "z", "dị"],
    "rồi": ["r", "rùi"],
    "mình": ["mk", "m", "mik"],
    "người": ["ng"],
    "nhiều": ["nhìu", "nhiu"],
    "trước": ["trc"],
    "thanh toán": ["tt", "thtoán"],
    "thời gian": ["tg", "thgian"],
    "phần trăm": ["%"],
    "giúp": ["giùm", "júp", "jup"],
    "thôi": ["thui"],
    "nhé": ["nha", "nhe", "nhá"],
    "bạn": ["b"],
    "cho mình": ["cho m", "cho t", "cho mk", "cho tớ"],
    "hôm nay": ["hnay", "hum nay"],
    "hôm qua": ["hqua", "hum qua"],
    "thì sao": ["thì s", "thì sao z"],
    "vận chuyển": ["vc", "vchuyển"],
    "người bán": ["ng bán"],
    "đánh giá": ["đg", "đ.giá"],
    "trong": ["trg"],
    "nhân viên": ["nv"],
    "hóa đơn": ["hđ"],
    "hoá đơn": ["hđ"],
    "tài khoản": ["tk"],
    "thành phố": ["tp"],
    "giá trị": ["gtri", "gt"],
    "hệ thống": ["ht"],
    "tỉ lệ": ["tlệ"],
    "tỷ lệ": ["tlệ"],
    "biết": ["bít", "bik"],
    "cảm ơn": ["thanks", "tks"],
    "khoảng": ["khoảg"],
}

# ---------------------------------------------------------------- English mixed in (phrase -> English)
ENGLISH: dict[str, list[str]] = {
    "doanh thu hàng hóa": ["product revenue"],
    "doanh thu gộp": ["GMV", "gross revenue"],
    "doanh thu": ["revenue"],
    "số đơn hàng": ["số order", "order count"],
    "số đơn": ["số order", "số orders"],
    "đơn hàng": ["order"],
    "số khách hàng": ["số customer", "customer count"],
    "khách hàng": ["customer"],
    "theo tháng": ["by month", "monthly"],
    "theo quý": ["by quarter", "quarterly"],
    "theo ngày": ["by day", "daily"],
    "theo tuần": ["by week", "weekly"],
    "theo bang": ["by state", "theo state"],
    "theo danh mục": ["by category", "theo category"],
    "danh mục": ["category", "cate"],
    "ngành hàng": ["category"],
    "trung bình": ["avg", "average"],
    "tỉ lệ hủy": ["cancel rate"],
    "tỷ lệ hủy": ["cancel rate"],
    "tỉ lệ giao trễ": ["late delivery rate", "tỉ lệ giao late"],
    "tỷ lệ giao trễ": ["late delivery rate"],
    "phí vận chuyển": ["freight", "phí ship"],
    "phí ship": ["shipping fee"],
    "người bán": ["seller"],
    "sản phẩm": ["product"],
    "điểm đánh giá": ["review score", "rating"],
    "đánh giá": ["review"],
    "so sánh": ["compare"],
    "thanh toán": ["payment"],
    "thời gian giao hàng": ["delivery time"],
    "thời gian giao": ["delivery time"],
    "giao hàng": ["delivery"],
    "cao nhất": ["highest", "max"],
    "thấp nhất": ["lowest", "min"],
    "nhiều nhất": ["most", "max"],
    "tăng trưởng": ["growth"],
    "phân bố": ["distribution"],
    "tỉ trọng": ["share"],
    "trạng thái": ["status"],
    "hóa đơn": ["invoice", "bill"],
    "hoá đơn": ["invoice", "bill"],
    "kênh": ["channel"],
    "phiếu hỗ trợ": ["ticket", "support ticket"],
    "nhân viên": ["staff", "employee"],
    "thành phố": ["city"],
    "tài khoản khách hàng": ["customer account"],
    "lô hàng": ["shipment"],
    "chi tiêu quảng cáo": ["ad spend"],
    "quảng cáo": ["ads"],
    "tiền hoàn": ["refund"],
    "hoàn tiền": ["refund"],
    "dòng đơn hàng": ["order line", "line item"],
    "mỗi ngày": ["per day", "daily"],
    "mỗi": ["per"],
    "số khách": ["số customer"],
    "số người bán": ["số seller"],
    "giá trị": ["value"],
    "món hàng": ["item"],
    "tháng này": ["this month"],
    "tháng trước": ["last month"],
    "năm nay": ["this year"],
    "năm ngoái": ["last year"],
    "quý trước": ["last quarter"],
    "quý này": ["this quarter"],
    "hôm qua": ["yesterday"],
    "hôm nay": ["today"],
    "tuần trước": ["last week"],
    "tuần này": ["this week"],
    "tổng": ["total"],
}

# ---------------------------------------------------------------- telegraphic style: function words that can go
# Context rules (only before a date, only before an entity) are in operators.py. Never here: negation, 'đã', 'chưa',
# 'với' (so với), 'và', 'theo', 'mỗi', 'từ', 'đến', 'trên', 'dưới', 'nào', reference words (đó, ấy, kia, này, thứ).
DROPPABLE = ["giúp mình", "giúp tôi", "cho mình xem", "cho mình", "cho tôi", "bạn ơi", "giúp", "vậy", "nhé", "nha", "ạ",
             "nhỉ", "hãy", "là", "của", "các", "những", "thì", "được", "có", "rồi", "cái"]
DROP_BEFORE_DATE = ["trong"]      # 'trong năm 2018' -> 'năm 2018'
DROP_BEFORE_ENTITY = ["ở", "bằng", "tại"]  # 'doanh thu ở Campinas' -> 'doanh thu Campinas'

# ---------------------------------------------------------------- words whose surface carries the meaning
NEGATION = {"không", "chưa", "chẳng", "chả", "đừng", "chớ", "khỏi"}
NUMBER_WORDS = {"một", "hai", "ba", "bốn", "tư", "năm", "lăm", "sáu", "bảy", "bẩy", "tám", "chín", "mười", "mươi", "trăm",
                "nghìn", "ngàn", "triệu", "tỷ", "tỉ", "chục", "linh", "lẻ", "nửa", "rưỡi"}
DATE_UNITS = {"năm", "tháng", "quý", "ngày", "tuần", "giờ"}
# comparison, direction, superlatives, scope: excluded from the operators that can land on another real word
# (wrong tone, phonetic swaps, keyboard slips, word splits) and from dropping
CRITICAL = {"nhất", "cao", "thấp", "tăng", "giảm", "trên", "dưới", "trước", "sau", "hơn", "ít", "nhiều", "đầu", "cuối",
            "mới", "cũ", "trễ", "sớm", "đúng", "sai", "hủy", "huỷ", "mua", "bán", "chỉ", "cả", "và", "hoặc", "hay", "từ",
            "đến", "tới", "so", "với", "mỗi", "theo", "lớn", "nhỏ", "lại", "đó", "ấy", "kia", "này", "thứ", "nào", "bỏ",
            "loại", "trừ", "ngoài", "thêm", "gồm", "tính", "đã", "giao", "hạn", "lần", "kỳ", "kì", "vòng", "riêng", "nữa",
            "còn", "vẫn", "quay", "gộp", "lãi", "lời", "lỗ", "sao", "mấy", "gì", "ai", "đâu", "nam", "nữ", "vừa", "qua",
            "gần", "đây", "nay", "ngoái", "tuổi"}

# ---------------------------------------------------------------- entities per database: surface -> recognisable variants
# Matching is case-sensitive on the clean question for codes, case-insensitive otherwise.
OLIST_STATES = ["SP", "RJ", "MG", "RS", "PR", "SC", "BA", "ES", "DF", "GO", "PE", "CE", "PA", "MT", "MA", "AM"]
OLIST_ENTITIES: dict[str, list[str]] = {
    "São Paulo": ["sao paolo", "sao paulo", "Sao Paulo", "são paulo"],
    "Sao Paulo": ["sao paolo", "sao paulo"],
    "Rio de Janeiro": ["rio de janero", "rio de janeiro", "Rio De Janeiro"],
    "Belo Horizonte": ["belo horizont", "belo horizonte"],
    "Porto Alegre": ["porto alegri", "portoalegre"],
    "Campinas": ["campinas", "campinaz", "campinass"],
    "Guarulhos": ["guarulho", "guarulhos"],
    "Curitiba": ["curitba", "curitiba"],
    "Salvador": ["salvado", "salvador"],
    "Sorocaba": ["sorocabá", "sorocaba"],
    "Bahia": ["bahia", "bahiaa"],
    "Minas Gerais": ["minas gerai", "minas"],
    "boleto": ["bolêto", "boletto", "Boleto"],
    "voucher": ["vocher", "voucer", "vouchers"],
    "credit_card": ["credit card", "creditcard", "credit_cards"],
    "debit_card": ["debit card", "debitcard"],
    "thẻ tín dụng": ["thẻ td", "the tin dung", "credit card", "thẻ credit"],
    "thẻ ghi nợ": ["thẻ debit", "the ghi no", "debit card"],
    "health_beauty": ["health beauty", "health & beauty", "heath_beauty"],
    "sports_leisure": ["sports leisure", "sport_leisure"],
    "electronics": ["electronic", "electronis"],
    "bed_bath_table": ["bed bath table", "bed_bath"],
    "watches_gifts": ["watches gifts", "watch_gifts"],
    "office_furniture": ["office furniture", "office_furnitures"],
    "Tết": ["tết", "tet", "TẾT", "tếtt"],
    "Black Friday": ["black friday", "blackfriday", "Black friday"],
    "Trung thu": ["trung thu", "trung thuu"],
}
RETAIL_CODES = ["ERP", "POS", "WEB", "CSAT", "VND", "SKU"]
RETAIL_ENTITIES: dict[str, list[str]] = {
    "Đà Nẵng": ["da nang", "danang", "Đà Nẳng", "đà nẵng"],
    "Hà Nội": ["ha noi", "HN", "hà nôi", "hanoi"],
    "TP.HCM": ["tphcm", "hcm", "tp hcm", "TPHCM", "tp.hcm"],
    "Hải Phòng": ["hai phong", "hải phong"],
    "Cần Thơ": ["can tho", "cần thơ", "cantho"],
    "Nha Trang": ["nha trang", "nhatrang"],
    "Biên Hòa": ["bien hoa", "biên hoà"],
    "Huế": ["hue", "huế"],
    "cửa hàng": ["cua hang", "store", "cửa hàg"],
    "online": ["onl", "Online", "onlinee"],
    "app": ["App", "APP", "ap"],
    "Laptop gaming Pro": ["laptop gamming pro", "Laptop Gaming pro"],
}
GENERIC_CODES = ["AOV", "GMV", "BRL", "YTD", "KPI", "CSAT"]

# ---------------------------------------------------------------- trailing junk (no digits, no negation, no new meaning)
JUNK = ["??", "???", "?!", "...", "..", " =))", " :v", " :))", " 😅", " 🙏", " 🤔", " ạ", " nhé", " nha", " gấp", " ơi",
        " ...", " ??"]
