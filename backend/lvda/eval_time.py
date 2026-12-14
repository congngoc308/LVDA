"""Bộ đo hiểu mốc thời gian: hơn 100 cách nói (đúng chuẩn, gõ sai, không dấu, tiếng Anh, ngày lễ, từ chuyên ngành, thiếu năm).

    python -m lvda.eval_time            # luật M0 so với luật + lịch (không gọi mô hình)
    python -m lvda.eval_time --model    # thêm đường mô hình (LLM, không có thì JEV) cho câu luật không bắt được

Mốc "hôm nay" cố định 26/09/2026 (thứ Bảy), dữ liệu có từ 01/01/2023, để kết quả không đổi theo ngày chạy.
Kết quả mong đợi: (ngày đầu, ngày sau ngày cuối) dạng ISO; "ask" = phải hỏi lại; None = câu không có thời gian.
"""

from __future__ import annotations

import argparse
import sys
import time
from collections import defaultdict
from datetime import date
from typing import Any

ANCHOR = date(2026, 9, 26)
DATA = {"start": date(2023, 1, 1), "end": ANCHOR}


def R(s: str, e: str) -> tuple[str, str]:
    return (s, e)


# (câu hỏi, mong đợi, nhóm). Nhóm: rule (luật phải tự làm được), calendar (dịp trong năm), model (cần mô hình đọc),
# ask (phải hỏi lại), none (không có thời gian)
CASES: list[tuple[str, Any, str]] = [
    ("doanh thu tháng 7/2025", R("2025-07-01", "2025-08-01"), "rule"),
    ("doanh thu tháng 7 năm 2025", R("2025-07-01", "2025-08-01"), "rule"),
    ("doanh thu thang 7 nam 2025", R("2025-07-01", "2025-08-01"), "rule"),
    ("doanh thu quý 2/2025", R("2025-04-01", "2025-07-01"), "rule"),
    ("doanh thu quý 3 năm 2024", R("2024-07-01", "2024-10-01"), "rule"),
    ("doanh thu năm 2024", R("2024-01-01", "2025-01-01"), "rule"),
    ("doanh thu năm 2023", R("2023-01-01", "2024-01-01"), "rule"),
    ("doanh thu nửa đầu năm 2025", R("2025-01-01", "2025-07-01"), "rule"),
    ("doanh thu 6 tháng cuối năm 2024", R("2024-07-01", "2025-01-01"), "rule"),
    ("doanh thu tháng trước", R("2026-08-01", "2026-09-01"), "rule"),
    ("doanh thu thang truoc", R("2026-08-01", "2026-09-01"), "rule"),
    ("doanh thu tháng vừa rồi", R("2026-08-01", "2026-09-01"), "rule"),
    ("doanh thu tháng này", R("2026-09-01", "2026-10-01"), "rule"),
    ("doanh thu tháng trước nữa", R("2026-07-01", "2026-08-01"), "rule"),
    ("doanh thu năm nay", R("2026-01-01", "2027-01-01"), "rule"),
    ("doanh thu năm ngoái", R("2025-01-01", "2026-01-01"), "rule"),
    ("doanh thu năm kia", R("2024-01-01", "2025-01-01"), "rule"),
    ("doanh thu quý trước", R("2026-04-01", "2026-07-01"), "rule"),
    ("doanh thu quý này", R("2026-07-01", "2026-10-01"), "rule"),
    ("doanh thu hôm qua", R("2026-09-25", "2026-09-26"), "rule"),
    ("doanh thu hôm nay", R("2026-09-26", "2026-09-27"), "rule"),
    ("doanh thu hôm kia", R("2026-09-24", "2026-09-25"), "rule"),
    ("doanh thu tuần trước", R("2026-09-14", "2026-09-21"), "rule"),
    ("doanh thu tuần rồi", R("2026-09-14", "2026-09-21"), "rule"),
    ("doanh thu tuần này", R("2026-09-21", "2026-09-28"), "rule"),
    ("doanh thu 30 ngày qua", R("2026-08-28", "2026-09-27"), "rule"),
    ("doanh thu 7 ngày gần nhất", R("2026-09-20", "2026-09-27"), "rule"),
    ("doanh thu 90 ngày gần nhất", R("2026-06-29", "2026-09-27"), "rule"),
    ("doanh thu 3 tháng gần đây", R("2026-06-27", "2026-09-27"), "rule"),
    ("doanh thu 12 tháng qua", R("2025-09-27", "2026-09-27"), "rule"),
    ("doanh thu từ đầu năm đến nay", R("2026-01-01", "2026-09-27"), "rule"),
    ("doanh thu từ đầu tháng đến nay", R("2026-09-01", "2026-09-27"), "rule"),
    ("doanh thu từ 1/3/2025 đến 15/3/2025", R("2025-03-01", "2025-03-16"), "rule"),
    ("doanh thu ngày 5/3/2025", R("2025-03-05", "2025-03-06"), "rule"),
    ("doanh thu ngày 1/1/2026", R("2026-01-01", "2026-01-02"), "rule"),
    ("doanh thu tháng 3", R("2026-03-01", "2026-04-01"), "rule"),
    ("doanh thu tháng 11", R("2025-11-01", "2025-12-01"), "rule"),
    ("doanh thu quý 4", R("2025-10-01", "2026-01-01"), "rule"),
    ("doanh thu 03/2025", R("2025-03-01", "2025-04-01"), "rule"),
    ("doanh thu tháng 12 năm 2024", R("2024-12-01", "2025-01-01"), "rule"),
    ("doanh thu tháng 2 năm 2026", R("2026-02-01", "2026-03-01"), "rule"),
    ("doanh thu từ tháng 1 đến tháng 3 năm 2025", R("2025-01-01", "2025-04-01"), "rule"),
    ("doanh thu năm 2025 so với năm 2024", R("2025-01-01", "2026-01-01"), "rule"),
    # dịp trong năm (luật + lịch, không gọi mô hình)
    ("doanh thu tết 2025", R("2025-01-27", "2025-02-03"), "calendar"),
    ("doanh thu tet 2025", R("2025-01-27", "2025-02-03"), "calendar"),
    ("doanh thu tháng tết năm 2024", R("2024-02-01", "2024-03-01"), "calendar"),
    ("doanh thu dịp tết 2026", R("2026-02-15", "2026-02-22"), "calendar"),
    ("doanh thu mùa tết 2026", R("2026-02-15", "2026-02-22"), "calendar"),
    ("doanh thu ngày tết 2023", R("2023-01-22", "2023-01-25"), "calendar"),
    ("doanh thu tết âm lịch năm 2025", R("2025-01-27", "2025-02-03"), "calendar"),
    ("doanh thu tết nguyên đán 2026", R("2026-02-15", "2026-02-22"), "calendar"),
    ("doanh thu black friday 2025", R("2025-11-28", "2025-11-29"), "calendar"),
    ("doanh thu black friday năm 2024", R("2024-11-22", "2024-11-23"), "calendar"),
    ("doanh thu cyber monday 2024", R("2024-11-25", "2024-11-26"), "calendar"),
    ("doanh thu trung thu 2025", R("2025-10-06", "2025-10-07"), "calendar"),
    ("doanh thu dịp trung thu năm ngoái", R("2025-09-22", "2025-10-07"), "calendar"),
    ("doanh thu giáng sinh 2024", R("2024-12-24", "2024-12-26"), "calendar"),
    ("doanh thu noel năm ngoái", R("2025-12-24", "2025-12-26"), "calendar"),
    ("doanh thu ngày 8/3 năm 2025", R("2025-03-08", "2025-03-09"), "calendar"),
    ("doanh thu lễ 30/4 năm 2025", R("2025-04-30", "2025-05-02"), "calendar"),
    ("doanh thu 30/4 năm 2025", R("2025-04-30", "2025-05-02"), "calendar"),
    ("doanh thu dịp 2/9 năm 2025", R("2025-09-01", "2025-09-04"), "calendar"),
    ("doanh thu ngày 20/11 năm 2024", R("2024-11-20", "2024-11-21"), "calendar"),
    ("doanh thu valentine 2026", R("2026-02-14", "2026-02-15"), "calendar"),
    ("doanh thu dịp lễ tình nhân 2025", R("2025-02-14", "2025-02-15"), "calendar"),
    ("doanh thu 11/11 năm 2025", R("2025-11-11", "2025-11-12"), "calendar"),
    ("doanh thu giỗ tổ 2025", R("2025-04-07", "2025-04-08"), "calendar"),
    ("doanh thu tết đoan ngọ 2025", R("2025-05-31", "2025-06-01"), "calendar"),
    ("doanh thu rằm tháng 7 năm 2025", R("2025-09-06", "2025-09-07"), "calendar"),
    ("doanh thu ông táo 2026", R("2026-02-10", "2026-02-11"), "calendar"),
    ("doanh thu tết này", R("2026-02-15", "2026-02-22"), "calendar"),
    ("doanh thu thanh minh 2025", R("2025-04-04", "2025-04-05"), "calendar"),
    # câu luật không đọc được: gõ sai, tiếng Anh, chữ số viết bằng chữ, từ chuyên ngành
    ("doanh thu thág trc", R("2026-08-01", "2026-09-01"), "model"),
    ("doanh thu thg 7/2025", R("2025-07-01", "2025-08-01"), "model"),
    ("doanh thu tháng bảy năm 2025", R("2025-07-01", "2025-08-01"), "model"),
    ("doanh thu quý hai năm 2025", R("2025-04-01", "2025-07-01"), "model"),
    ("doanh thu năm hai nghìn không trăm hai mươi tư", R("2024-01-01", "2025-01-01"), "model"),
    ("revenue last month", R("2026-08-01", "2026-09-01"), "model"),
    ("revenue last year", R("2025-01-01", "2026-01-01"), "model"),
    ("revenue in March 2025", R("2025-03-01", "2025-04-01"), "model"),
    ("sales this quarter", R("2026-07-01", "2026-10-01"), "model"),
    ("revenue last 30 days", R("2026-08-28", "2026-09-27"), "model"),
    ("doanh thu YTD", R("2026-01-01", "2026-09-27"), "model"),
    ("doanh thu MTD", R("2026-09-01", "2026-09-27"), "model"),
    ("doanh thu Q2 2025", R("2025-04-01", "2025-07-01"), "model"),
    ("doanh thu q3/2024", R("2024-07-01", "2024-10-01"), "model"),
    ("doanh thu 2 tuần qua", R("2026-09-13", "2026-09-27"), "model"),
    ("doanh thu nửa năm gần đây", R("2026-03-27", "2026-09-27"), "model"),
    ("doanh thu tếtt 2025", R("2025-01-27", "2025-02-03"), "model"),
    ("doanh thu lũy kế từ đầu năm", R("2026-01-01", "2026-09-27"), "model"),
    # thiếu năm mà dữ liệu có nhiều năm: phải hỏi lại, không đoán
    ("có bao nhiêu khách hàng trong tháng tết", "ask", "ask"),
    ("doanh thu black friday", "ask", "ask"),
    ("doanh thu trung thu", "ask", "ask"),
    ("doanh thu dịp noel", "ask", "ask"),
    ("doanh thu ngày tết", "ask", "ask"),
    ("tết đoan ngọ có bao nhiêu đơn được bán", "ask", "ask"),
    ("doanh thu tết lào", "ask", "ask"),
    # không có thời gian
    ("doanh thu theo bang", None, "none"),
    ("top 10 sản phẩm bán chạy", None, "none"),
    ("có bao nhiêu khách hàng", None, "none"),
    ("giá trị đơn trung bình", None, "none"),
    ("doanh thu theo danh mục", None, "none"),
    ("số người bán ở SP", None, "none"),
    ("tỷ lệ hủy đơn", None, "none"),
    ("khách hàng nào mua nhiều nhất", None, "none"),
    ("có bao nhiêu sản phẩm", None, "none"),
    ("doanh thu gộp là gì", None, "none"),
]


def evaluate(question: str, *, calendar: bool, models: bool) -> Any:
    """→ (start, end) | "ask" | None theo đường được bật."""
    from lvda.rag import m0, timeparse

    _, a = m0.normalize(question)
    main = m0.parse_time(a, ANCHOR)["main"]
    if not calendar:
        return (main["start"], main["end"]) if main else None
    info = timeparse.understand_time(None, question, a, main, ANCHOR, None, data=DATA, models=models, memory=False)
    if info is None:
        return (main["start"], main["end"]) if main else None
    if info.get("main"):
        return (info["main"]["start"], info["main"]["end"])
    if info.get("ask") or (info.get("unsure") and info.get("phrase")):
        return "ask"
    return (main["start"], main["end"]) if main else None


def run(models: bool) -> dict[str, Any]:
    modes = {"Luật M0": {"calendar": False, "models": False}, "Luật + lịch": {"calendar": True, "models": False}}
    if models:
        modes["Luật + lịch + mô hình"] = {"calendar": True, "models": True}
    report: dict[str, Any] = {}
    for name, kw in modes.items():
        by: dict[str, list[int]] = defaultdict(lambda: [0, 0])
        wrong = []
        t0 = time.perf_counter()
        for q, want, cat in CASES:
            got = evaluate(q, **kw)
            ok = got == want
            by[cat][0] += ok
            by[cat][1] += 1
            if not ok:
                wrong.append((q, want, got))
        total = sum(v[0] for v in by.values())
        report[name] = {"ok": total, "n": len(CASES), "by": dict(by), "wrong": wrong, "s": round(time.perf_counter() - t0, 1)}
    return report


def main() -> int:
    p = argparse.ArgumentParser(prog="lvda.eval_time")
    p.add_argument("--model", action="store_true", help="bật đường mô hình (tốn token)")
    p.add_argument("--wrong", action="store_true", help="in các câu sai")
    p.add_argument("--database", type=int, default=1, help="dùng khóa LLM/JEV của database này (hoặc khóa dùng chung)")
    args = p.parse_args()
    from lvda import llm_keys

    llm_keys.current_db.set(args.database)
    rep = run(args.model)
    cats = ["rule", "calendar", "model", "ask", "none"]
    print(f"{'':24}" + "".join(f"{c:>10}" for c in cats) + f"{'tổng':>10}")
    for name, r in rep.items():
        cells = "".join(f"{r['by'][c][0]:>5}/{r['by'][c][1]:<4}" for c in cats)
        print(f"{name:24}{cells}{r['ok']:>5}/{r['n']}  ({r['s']} s)")
    if args.wrong:
        for name, r in rep.items():
            print(f"\n{name}: sai {len(r['wrong'])}")
            for q, want, got in r["wrong"]:
                print(f"  {q!r}: cần {want}, ra {got}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
