"""Trang HTML đọc nhanh kết quả chạy tập dev: câu trả lời như người dùng thấy (kèm biểu đồ), điểm 4 tiêu chí và kiểm tự động.

Chạy: python -m eval.dev_report   (sau eval.dev_judge) → eval/golden_dev_ket_qua.html
"""

from __future__ import annotations

import html
import json
import statistics
from datetime import date
from pathlib import Path


HERE = Path(__file__).parent
SRC = HERE / "results" / "dev-judged.json"
DST = HERE / "golden_dev_ket_qua.html"

CRITERIA = [
    ("correctness", "Correctness", "Đúng sự thật không? Có bịa không? Trích nguồn đúng không?"),
    ("completeness", "Completeness", "Đủ chi tiết cần thiết chưa? Có bỏ sót thông tin quan trọng?"),
    ("relevance", "Relevance", "Trả lời đúng câu hỏi hay lạc đề, chung chung?"),
    ("coherence", "Coherence", "Dễ đọc, có cấu trúc? Ngôn ngữ hợp người hỏi?"),
]
CATEGORY = {
    "tra_so": "Tra số", "theo_chieu": "Theo chiều", "dinh_nghia": "Định nghĩa", "ngoai_pham_vi": "Ngoài phạm vi",
    "so_sanh": "So sánh", "xu_huong": "Xu hướng", "hoi_tiep": "Hỏi tiếp", "kiem_sql": "Kiểm SQL", "lineage": "Lineage",
    "bao_mat": "Bảo mật", "doi_chieu": "Đối chiếu", "nguyen_nhan": "Nguyên nhân", "mo_ho": "Câu mơ hồ",
    "ad_hoc": "Ad-hoc", "chua_ho_tro": "Chưa hỗ trợ", "cx": "Hội thoại", "impact": "Ảnh hưởng", "phan_ra": "Phân rã",
    "thieu_du_lieu": "Thiếu dữ liệu", "van_hanh": "Vận hành",
}
# lượt bộ chấm cho dưới 4 đã đọc lại bằng tay: kết luận hiện cạnh điểm, điểm của bộ chấm giữ nguyên
REVIEWED = {
    ("gd_056", 1): "Đọc lại tay: dữ liệu mẫu năm 2018 có đúng 16 bang có đơn đã giao (bảng đủ 16 dòng); MT 10,7%, PA 9,6%, CE 8,8%, "
                   "GO 2,5% khớp bảng. Bộ chấm dựa vào việc Brazil có 27 bang nên cho là sai.",
}
# mẫu golden có kỳ vọng không khớp dữ liệu thật: ghi rõ để người đọc không hiểu nhầm điểm thấp là lỗi pipeline
NOTES = {
    "gd_058": "Golden giả định có dữ liệu tháng 9/2018, nhưng warehouse chỉ có đơn tới 29/08/2018. Trả lời “không có dữ liệu” "
              "là đúng với dữ liệu thật; kỳ vọng Xanh của golden cần sửa lại (ví dụ đổi sang tháng 8/2018).",
}
VERDICT_CLASS = {"Xanh": "v-g", "Vàng": "v-y", "Đỏ": "v-r"}
e = html.escape


def _table(t: dict | None) -> str:
    if not t or not t.get("rows"):
        return ""
    head = "".join(f"<th>{e(str(c))}</th>" for c in t["columns"])
    body = "".join("<tr>" + "".join(f"<td>{e(str(v))}</td>" for v in r) + "</tr>" for r in t["rows"][:8])
    more = '<div class="dim small">8 dòng đầu</div>' if len(t["rows"]) > 8 else ""
    return f'<details class="tbl"><summary>Bảng kết quả</summary><table><tr>{head}</tr>{body}</table>{more}</details>'


def _answer(t: dict) -> str:
    p = t.get("parts") or {}
    out = []
    if p.get("headline"):
        sub = f' <span class="dim">{e(p["headline_note"])}</span>' if p.get("headline_note") else ""
        out.append(f'<div class="hl">{e(p["headline"])}{sub}</div>')
    if p.get("text"):
        out.append(f"<p>{e(p['text'])}</p>")
    if p.get("points"):
        out.append("<ul>" + "".join(f"<li>{e(x)}</li>" for x in p["points"]) + "</ul>")
    if p.get("quotes"):
        out.append('<div class="small dim">Căn cứ: ' + ", ".join(f"<code>{e(q)}</code>" for q in p["quotes"]) + "</div>")
    if not out and t.get("answer"):  # kiểm SQL: phán quyết và lỗi nằm trong answer
        out.append("<p>" + e(t["answer"]).replace("\n", "<br>") + "</p>")
    elif t.get("status") == "checked":
        out.append("<p>" + "<br>".join(e(x) for x in (t.get("answer") or "").split("\n") if x.startswith(("[kiểm", "- "))) + "</p>")
    out += [f'<div class="lvc" data-spec="{e(json.dumps(c, ensure_ascii=False, default=str))}"></div>' for c in t.get("charts") or []]
    out.append(_table(t.get("table")))
    if p.get("assumptions"):
        out.append('<details class="asm"><summary>Giả định</summary><ul>' + "".join(f"<li>{e(x)}</li>" for x in p["assumptions"]) + "</ul></details>")
    if p.get("suggestions"):
        out.append('<div class="sugs">' + "".join(f"<span>{e(x)}</span>" for x in p["suggestions"]) + "</div>")
    return "".join(out)


def _memory(t: dict) -> str:
    """Bộ nhớ hội thoại nối câu này với lượt nào (hoặc hỏi lại để chọn lượt)."""
    m = t.get("memory")
    if m:
        rel = {"refine": "hỏi tiếp", "about_result": "hỏi về kết quả", "why": "hỏi vì sao", "challenge": "đối chiếu con số",
               "correct": "sửa cách hiểu", "compare": "so sánh"}.get(m.get("relation"), m.get("relation"))
        return f'<div class="mem">↳ Nối với lượt {m.get("turn")}, {e(rel)}</div>'
    if t.get("choices"):
        return '<div class="mem">↳ Hỏi lại để chọn lượt: ' + "; ".join(e(c) for c in t["choices"]) + "</div>"
    return ""


def _scores(t: dict, rid: str = "") -> str:
    j = t.get("judge") or {}
    if not j:
        return '<div class="dim">Chưa chấm</div>'
    rv = REVIEWED.get((rid, t["turn"]))
    review = f'<div class="review">{e(rv)}</div>' if rv else ""
    rows = []
    for k, name, _ in CRITERIA:
        s = j.get(k)
        cls = "ok" if s and s >= 4 else "bad"
        rows.append(f'<div class="sc {cls}"><b>{s}</b><div><div class="sc-n">{name}</div><div class="sc-r">{e(j.get(k + "_reason") or "")}</div></div></div>')
    autos = "".join(f'<span class="chip {"ok" if a["ok"] else "bad"}" title="{e(a["detail"])}">{e(a["name"])}</span>' for a in t.get("auto") or [])
    return "".join(rows) + f'<div class="chips">{autos}</div>' + review


def _passed(t: dict) -> bool:
    j = t.get("judge") or {}
    return all((j.get(k) or 0) >= 4 for k, _, _ in CRITERIA) and all(a["ok"] for a in t.get("auto") or [])


def main() -> None:
    data = json.loads(SRC.read_text(encoding="utf-8"))
    turns = [t for r in data for t in r["turns"]]
    judged = [t for t in turns if t.get("judge")]
    ms = sorted(t["ms"] for t in turns)
    p50, p95 = ms[len(ms) // 2], ms[int(len(ms) * 0.95) - 1]
    bp = SRC.parent / "judge-baseline.json"
    base = json.loads(bp.read_text(encoding="utf-8")) if bp.exists() else {}
    cards = []
    for k, name, q in CRITERIA:
        s = [t["judge"][k] for t in judged]
        ok = sum(x >= 4 for x in s)
        cards.append(f'<div class="card"><div class="card-n">{name}</div><div class="card-q">{q}</div>'
                     f'<div class="card-v"><b>{statistics.mean(s):.2f}</b><span>/5</span></div>'
                     f'<div class="bar"><i style="width:{ok / len(s) * 100:.0f}%"></i></div><div class="small dim">đạt (≥ 4) {ok}/{len(s)} lượt</div>'
                     + (f'<div class="small dim">lần đầu: {base[k]["mean"]:.2f}, đạt {base[k]["pass"]}/{base["turns"]}</div>'.replace(".", ",", 1)
                        if base.get(k) else "") + '</div>')
    autos: dict[str, list[bool]] = {}
    for t in turns:
        for a in t.get("auto") or []:
            autos.setdefault(a["name"], []).append(a["ok"])
    auto_html = "".join(f'<div><b>{sum(v)}/{len(v)}</b> {e(k.lower())}</div>' for k, v in autos.items())
    n_pass = sum(_passed(t) for t in turns)
    charts = sum(bool(t.get("charts")) for t in turns)
    models = sorted({(t.get("llm") or "").split("/")[-1] for t in turns} - {"-", "None", ""})
    items = []
    for r in data:
        tb = []
        for t in r["turns"]:
            v = t.get("verdict")
            vb = f'<span class="vd {VERDICT_CLASS.get(v, "")}">{e(v)}</span>' if v else ""
            exp = t.get("expected_full") or t["expected"]
            tb.append(f'''<div class="turn {"pass" if _passed(t) else "fail"}">
<div class="ans"><div class="q"><span class="tn">Lượt {t["turn"]}</span>{e(t["question"])}</div>{_memory(t)}
<div class="exp">Golden kỳ vọng: {e(exp["expected_type"])}{", " + e(exp["metric"]) if exp.get("metric") else ""}{", " + e(exp["expected_verdict"]) if exp.get("expected_verdict") not in (None, "-") else ""}{". " + e(exp["expected_behavior"]) if exp.get("expected_behavior") else ""}</div>
<div class="a">{vb}{_answer(t)}</div>
<div class="meta">{e(t["status"] or "-")}, {t["ms"]:,} ms{", " + str(t["llm_calls"]) + " lần gọi LLM" if t.get("llm_calls") else ", không gọi LLM"}</div></div>
<div class="judge">{_scores(t, r["id"])}</div></div>''')
        note = f'<div class="note">{e(NOTES[r["id"]])}</div>' if r["id"] in NOTES else ""
        items.append(f'<section class="item" data-fail="{int(not all(_passed(t) for t in r["turns"]))}"><h3>{e(r["id"])}'
                     f'<span>{e(r["persona"])}</span><span>{e(CATEGORY.get(r["category"], r["category"]))}</span></h3>{note}{"".join(tb)}</section>')
    CHART_JS = (HERE / "assets" / "lvda-charts.js").read_text(encoding="utf-8")
    page = f"""<!DOCTYPE html><html lang="vi"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Kết quả chạy tập dev</title><style>{CSS}</style></head><body><main>
<header><h1>Kết quả chạy tập dev</h1>
<p class="sub">{len(data)} mẫu, {len(turns)} lượt hỏi, chạy ngày {date.today():%d/%m/%Y} với {e(", ".join(models) or "-")}. BA hỏi với quyền viewer, DE với quyền engineer.
Điểm do LLM chấm 1–5 theo golden và bằng chứng (SQL, các dòng kết quả); một lượt đạt khi cả 4 tiêu chí ≥ 4 và qua kiểm tự động.
Bộ chấm dùng cùng họ model với chatbot nên có thể dễ dãi với lỗi cùng kiểu; các lượt dưới 4 đã được đọc lại bằng tay.</p></header>
<div class="cards">{"".join(cards)}</div>
<div class="facts"><div><b>{n_pass}/{len(turns)}</b> lượt đạt cả 4 tiêu chí</div>{auto_html}<div><b>{charts}</b> lượt có biểu đồ</div>
<div><b>{p50 / 1000:.1f} s</b> p50, <b>{p95 / 1000:.1f} s</b> p95</div></div>
<label class="tog"><input type="checkbox" id="only"> Chỉ hiện mẫu có lượt chưa đạt</label>
{"".join(items)}
</main><script>document.getElementById('only').onchange=e=>document.body.classList.toggle('only-fail',e.target.checked)</script>
<script>{CHART_JS}</script>
<script>(function(){{var C=window.LVDACharts;var st=document.createElement('style');st.textContent=C.CHART_CSS;document.head.appendChild(st);
document.querySelectorAll('.lvc').forEach(function(el){{el.innerHTML=C.renderChart(JSON.parse(el.getAttribute('data-spec')))}});C.attachTips(document.body)}})()</script>
</body></html>"""
    DST.write_text(page, encoding="utf-8")
    print(DST)


CSS = """
:root{--color-panel:#fafbfd;--color-surface:#fff;--color-sunk:#eff1f6;--color-line:#e0e3ec;--color-line-strong:#d0d4e0;--color-edge:#bcc2d3;
--color-ink:#11131d;--color-ink-2:#2a2d3d;--color-muted:#4a4f66;--color-faint:#5a5f78;--color-dim:#646984;--color-accent:#2257d6;
--color-accent-line:oklch(0.78 0.08 255);--color-accent-ring:oklch(0.55 0.18 255 / 0.25);--color-hover-soft:#eef0f6;--color-neutral-solid:#5a5f78;
--series-1:#257de0;--series-2:#f47230;--series-3:#00b894;--series-4:#f2a600;--series-5:#ee7fac;--series-other:#8d93ab}
:root{--ink:#14161f;--ink2:#2d3142;--mut:#5a5f78;--dim:#7a7f96;--line:#e3e6ee;--bg:#f5f6fa;--card:#fff;--acc:#2257d6;--acc-l:#b9ccf5;
--ok:#0f7b3a;--ok-s:#e3f4ea;--bad:#b42318;--bad-s:#fdecea;--warn:#8a5a00;--warn-s:#fdf3dc}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.55 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1180px;margin:0 auto;padding:32px 24px 80px}h1{font-size:24px;margin:0 0 6px}.sub{color:var(--mut);margin:0 0 20px;max-width:900px}
.cards{display:grid;grid-template-columns:repeat(4,1fr);gap:12px}.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px}
.card-n{font-weight:600}.card-q{color:var(--mut);font-size:12.5px;min-height:38px}.card-v b{font-size:30px;font-variant-numeric:tabular-nums}.card-v span{color:var(--dim)}
.bar{height:5px;background:var(--line);border-radius:3px;margin:6px 0 4px;overflow:hidden}.bar i{display:block;height:100%;background:var(--acc)}
.facts{display:flex;flex-wrap:wrap;gap:8px 24px;margin:14px 0 18px;color:var(--mut)}.facts b{color:var(--ink)}
.tog{display:inline-flex;gap:6px;align-items:center;margin-bottom:14px;color:var(--ink2);cursor:pointer}
.only-fail .item[data-fail="0"]{display:none}.only-fail .turn.pass{opacity:.45}
.item{background:var(--card);border:1px solid var(--line);border-radius:12px;margin:0 0 14px;overflow:hidden}
.item h3{margin:0;padding:10px 16px;font-size:14px;border-bottom:1px solid var(--line);display:flex;gap:10px;align-items:center;font-family:ui-monospace,Consolas,monospace}
.item h3 span{font:12px system-ui;color:var(--mut);background:var(--bg);border-radius:5px;padding:1px 7px}
.review{margin-top:10px;padding:7px 9px;border-radius:6px;background:#eef3ff;color:#1a46b0;font-size:12.5px;line-height:1.45}
.note{padding:8px 16px;background:var(--warn-s);color:var(--warn);font-size:12.5px;border-bottom:1px solid var(--line)}
.turn{display:grid;grid-template-columns:minmax(0,1fr) 330px;border-bottom:1px solid var(--line)}.turn:last-child{border-bottom:0}
.ans{padding:14px 16px;min-width:0}.judge{padding:14px 16px;border-left:1px solid var(--line);background:#fafbfd}
.turn.fail .judge{background:#fffafa}
.q{font-weight:600;margin-bottom:4px}.tn{font-weight:500;color:var(--dim);font-size:12px;margin-right:8px}
.exp{font-size:12.5px;color:var(--dim);margin-bottom:10px}.a p{margin:6px 0}.a ul{margin:6px 0;padding-left:20px}.a li{margin:2px 0}
.hl{font:500 26px/1.2 ui-monospace,Consolas,monospace;margin:2px 0}.hl .dim{font:13px system-ui}
.vd{float:right;font-size:12px;font-weight:600;border-radius:5px;padding:1px 8px;margin-left:8px}.v-g{background:#e2eaff;color:#1a46b0}.v-y{background:var(--warn-s);color:var(--warn)}.v-r{background:var(--bad-s);color:var(--bad)}
.meta{font-size:12px;color:var(--dim);margin-top:10px}.small{font-size:12px}.dim{color:var(--dim)}
code{font:12px ui-monospace,Consolas,monospace;background:var(--bg);padding:1px 5px;border-radius:4px}
details{margin-top:8px}summary{cursor:pointer;color:var(--mut);font-size:13px}details ul{font-size:13px;color:var(--ink2)}
.tbl table{border-collapse:collapse;font:12px ui-monospace,Consolas,monospace;margin-top:6px;display:block;overflow-x:auto}.tbl td,.tbl th{border-bottom:1px solid var(--line);padding:3px 10px 3px 0;text-align:left;white-space:nowrap}.tbl th{color:var(--mut);font-weight:500}
.sugs{display:flex;flex-wrap:wrap;gap:6px;margin-top:8px}.sugs span{border:1px solid var(--line);border-radius:6px;padding:2px 8px;font-size:12.5px;background:var(--bg)}
.sc{display:flex;gap:10px;margin-bottom:9px}.sc b{flex:0 0 26px;height:26px;border-radius:6px;display:grid;place-items:center;font-size:14px}
.sc.ok b{background:var(--ok-s);color:var(--ok)}.sc.bad b{background:var(--bad-s);color:var(--bad)}.sc-n{font-size:12.5px;font-weight:600}.sc-r{font-size:12.5px;color:var(--mut);line-height:1.4}
.chips{display:flex;flex-wrap:wrap;gap:5px;margin-top:4px}.chip{font-size:11.5px;border-radius:5px;padding:1px 7px}.chip.ok{background:var(--ok-s);color:var(--ok)}.chip.bad{background:var(--bad-s);color:var(--bad)}
.lvc{margin:12px 0 4px;max-width:760px}.mem{font-size:12.5px;color:#1a46b0;margin:-2px 0 8px}.ch-t{display:flex;justify-content:space-between;gap:12px;font-size:12.5px;color:var(--mut);margin-bottom:6px}
.chart svg{width:100%;height:auto;overflow:visible}.grid{stroke:var(--line)}.axis{stroke:#c9cedb}.tick{font:10.5px ui-monospace,Consolas,monospace;fill:var(--dim)}.tick.on{fill:var(--ink2)}
.thr{stroke:var(--mut);stroke-dasharray:4 4}.val{font:11.5px ui-monospace,Consolas,monospace;fill:var(--ink)}.lab{font-size:11px;fill:var(--ink2)}
.dot{fill:var(--acc);stroke:#fff;stroke-width:2}.bon{fill:var(--acc)}.boff{fill:var(--acc-l)}
.hbars{display:grid;grid-template-columns:minmax(60px,max-content) 1fr max-content;gap:5px 12px;align-items:center;font-size:12.5px}
.hl-l{max-width:180px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--mut)}.hl-l.on{color:var(--ink);font-weight:500}
.hl-t{position:relative;height:13px}.hl-t i{position:absolute;top:0;bottom:0;border-radius:3px}.hl-t i.on{background:var(--acc)}.hl-t i.off{background:var(--acc-l)}
.hl-t b{position:absolute;top:-3px;bottom:-3px;border-left:1px dashed var(--mut)}.hl-v{text-align:right;font:12px ui-monospace,Consolas,monospace;color:var(--dim)}.hl-v.on{color:var(--ink)}
@media (max-width:900px){.cards{grid-template-columns:1fr 1fr}.turn{grid-template-columns:1fr}.judge{border-left:0;border-top:1px solid var(--line)}}
"""

if __name__ == "__main__":
    main()
