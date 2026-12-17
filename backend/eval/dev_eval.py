"""Chạy pipeline trên tập dev của golden set (golden_v0_50_dev.jsonl) và ghi câu trả lời từng lượt để chấm.

Không đọc tập test. Lượt sau nối lượt trước bằng context_run_id (như nút "Hỏi tiếp"). Persona BA chạy với vai trò viewer,
DE với vai trò engineer.

Chạy: python -m eval.dev_eval [--only gd_041,gd_044]   (từ thư mục backend)
Kết quả: eval/results/dev-latest.json và dev-latest.md
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from lvda.agent.pipeline import answer_question
from lvda.rag import graph

HERE = Path(__file__).parent
DEV = HERE / "golden_v0_50_dev.jsonl"
OUT = HERE / "results"

VERDICT = {"green": "Xanh", "yellow": "Vàng", "red": "Đỏ"}


def answer_text(run: dict) -> str:
    """Câu trả lời như người dùng thấy: số chính, đoạn chữ, các ý, giả định, gợi ý hỏi tiếp."""
    a = run.get("answer") or {}
    parts = [f"[số chính] {a['headline']}" if a.get("headline") else None, a.get("text")]
    parts += [f"- {p}" for p in a.get("points") or []]
    parts += [f"(giả định) {x}" for x in a.get("assumptions") or []]
    parts += [f"(gợi ý) {x}" for x in a.get("suggestions") or []]
    kinds = {"line": "đường", "area": "miền", "stacked_area": "miền chồng", "bar": "cột", "hbar": "cột ngang xếp hạng",
             "grouped_bar": "cột nhóm", "stacked_bar": "cột chồng", "stacked_bar_100": "cột chồng 100%", "heatmap": "bản đồ nhiệt",
             "scatter": "điểm phân tán", "histogram": "histogram", "dumbbell": "dumbbell", "waterfall": "thác nước",
             "slope": "dốc thứ hạng"}
    for c in a.get("charts") or []:
        labels = ((c.get("x") or {}).get("values") if isinstance(c.get("x"), dict) else None) or \
            [s.get("label") for s in c.get("steps") or c.get("items") or c.get("points") or []]
        marked = ", ".join(str(labels[i]) for i in c.get("highlight") or [] if i < len(labels))
        series = c.get("series") or []
        parts.append(f"[biểu đồ {kinds.get(c.get('kind'), c.get('kind'))}] {c.get('title')}: {len(labels)} điểm"
                     + (f", {len(series)} chuỗi" if len(series) > 1 else "")
                     + (f", đánh dấu {marked}" if marked else "") + (f", {c['threshold']['label'].lower()}" if c.get("threshold") else ""))
    if run.get("input_kind") == "sql":  # chế độ kiểm SQL: giao diện hiện phán quyết và từng lỗi
        v = ((run.get("attempts") or [{}])[0].get("verification") or {})
        parts.append(f"[kiểm SQL] {VERDICT.get(run.get('final_verdict') or '', run.get('final_verdict'))}")
        parts += [f"- {f.get('message_vi') or f.get('title')}" for f in v.get("findings") or []]
    return "\n".join(str(p) for p in parts if p)


def evidence(run: dict) -> dict:
    """Dữ kiện đứng sau câu trả lời mà người dùng không thấy trực tiếp, để bộ chấm đối chiếu số: bảng gốc của phép tính trên kết
    quả vừa có, kết quả từng phần của câu nhiều chỉ số, các con số đã tính của câu hỏi nguyên nhân."""
    it = run.get("interpretation") or {}
    a = run.get("answer") or {}
    out = {}
    if it.get("base_table"):
        out["bảng gốc (lượt trước)"] = {"columns": it["base_table"].get("columns"), "rows": (it["base_table"].get("rows") or [])[:30]}
    if it.get("compare_table"):
        out["bảng xếp hạng kia"] = it["compare_table"]
    if it.get("part_results"):
        out["kết quả từng phần"] = [{"câu": p["question"], "kết quả": p.get("result") and
                                    {"columns": p["result"].get("columns"), "rows": (p["result"].get("rows") or [])[:5]}}
                                   for p in it["part_results"]]
    if a.get("evidence"):
        out["dữ kiện đã tính"] = a["evidence"][:12]
    if a.get("queries"):
        out["truy vấn đã chạy"] = [{"nhãn": q["label"], "sql": q["sql"][:400]} for q in a["queries"][:4]]
    if a.get("definition_card"):
        out["thẻ định nghĩa"] = a["definition_card"]
    return out


def run_item(item: dict, database_id: int) -> list[dict]:
    role = "viewer" if item["persona"] == "BA" else "engineer"
    orig, orig_ask = graph._role, graph.ask
    graph._role = lambda _db, _uid: role  # chỉ trong lượt chạy đánh giá
    # không dùng cache: lần chạy trước có thể đã lưu câu trả lời cũ, che mất thay đổi của pipeline
    graph.ask = lambda *a, **kw: orig_ask(*a, **{**kw, "no_cache": True})
    # như người dùng thật gõ trong một phiên: chỉ gửi cuộc hội thoại, không chỉ định lượt trước. Bộ nhớ hội thoại tự xác định
    # câu mới nói về lượt nào (trước đây script gửi context_run_id mọi lượt, tức giả như lần nào cũng bấm “Hỏi tiếp”)
    out, cid = [], None
    try:
        for t in item["turns"]:
            t0 = time.perf_counter()
            try:
                run = answer_question(database_id, None, t["question"], conversation_id=cid)
                err = None
            except Exception as e:  # noqa: BLE001
                run, err = {}, f"{type(e).__name__}: {e}"
            ms = round((time.perf_counter() - t0) * 1000)
            chart_ms = None
            if (run.get("answer") or {}).get("charts_pending"):
                # như giao diện: câu trả lời hiện xong mới gọi chọn biểu đồ (không tính vào thời gian trả lời)
                from lvda import db
                from lvda.agent import chart

                t1 = time.perf_counter()
                row = db.fetch_one("SELECT id, question, status, final_verdict, answer, result, interpretation FROM app.qa_runs "
                                   "WHERE id = %s", (run["id"],))
                run["answer"] = {**run["answer"], "charts": chart.refine(row) or run["answer"].get("charts"), "charts_pending": False}
                chart_ms = round((time.perf_counter() - t1) * 1000)
            interp = run.get("interpretation") or {}
            usage = run.get("usage") or {}
            out.append({
                "turn": t["turn"], "question": t["question"],
                "expected": {k: t.get(k) for k in ("expected_type", "metric", "expected_verdict", "expected_behavior")},
                "status": run.get("status"), "intent": run.get("intent"), "metric": interp.get("metric_id"),
                "turn_label": (interp.get("turn") or {}).get("label"), "route": interp.get("route"),
                "time_label": (interp.get("time") or {}).get("label") if isinstance(interp.get("time"), dict) else None,
                "verdict": VERDICT.get(run.get("final_verdict") or "", run.get("final_verdict")),
                "answer": answer_text(run), "sql": run.get("final_sql"),
                "rows": len(((run.get("result") or {}).get("rows")) or []),
                "table": {"columns": (run.get("result") or {}).get("columns") or [],
                          "rows": ((run.get("result") or {}).get("rows") or [])[:40],
                          "total_rows": len((run.get("result") or {}).get("rows") or [])} if run.get("result") else None,
                "evidence": evidence(run),
                "charts": (run.get("answer") or {}).get("charts") or [],
                "parts": {k: (run.get("answer") or {}).get(k) for k in ("headline", "headline_note", "text", "points", "assumptions",
                                                                         "suggestions", "quotes")},
                "expected_full": {k: t.get(k) for k in ("expected_type", "metric", "scope", "expected_verdict", "expected_behavior",
                                                        "follow_up")},
                "reference": item.get("reference_answer"),
                "memory": {k: (interp.get("reference") or {}).get(k) for k in ("turn", "relation", "confidence", "source")}
                if interp.get("reference") else None,
                "choices": [c["label"] for c in ((run.get("answer") or {}).get("choices") or [])],
                "llm": f"{usage.get('llm')}/{usage.get('model')}", "llm_calls": usage.get("llm_calls"),
                "ms": ms, "chart_ms": chart_ms, "error": err or run.get("error"),
            })
            cid = run.get("conversation_id") or cid
    finally:
        graph._role, graph.ask = orig, orig_ask
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="")
    ap.add_argument("--database", type=int, default=1)
    args = ap.parse_args()
    only = {x.strip() for x in args.only.split(",") if x.strip()}
    items = [json.loads(line) for line in DEV.open(encoding="utf-8")]
    if only:
        items = [x for x in items if x["id"] in only]
    results = []
    for it in items:
        turns = run_item(it, args.database)
        results.append({"id": it["id"], "persona": it["persona"], "category": it["category"], "turns": turns})
        for t in turns:
            print(f"{it['id']}#{t['turn']} {t['ms']:>6} ms {t['status']}/{t['intent']}/{t['turn_label']} {t['verdict']} | {t['question'][:60]}",
                  flush=True)
    OUT.mkdir(exist_ok=True)
    name = "dev-latest" if not only else "dev-partial"
    (OUT / f"{name}.json").write_text(json.dumps(results, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    lines = []
    for r in results:
        lines.append(f"## {r['id']} ({r['persona']}, {r['category']})")
        for t in r["turns"]:
            e = t["expected"]
            lines.append(f"**{t['turn']}. {t['question']}**  ")
            lines.append(f"kỳ vọng: {e['expected_type']}, {e['metric'] or '-'}, {e['expected_verdict']}; {e['expected_behavior'] or ''}  ")
            lines.append(f"thực tế: {t['status']}, {t['intent']}, {t['turn_label']}, {t['metric'] or '-'}, {t['verdict'] or '-'}, "
                         f"{t['ms']} ms, {t['llm']} x{t['llm_calls']}{', LỖI ' + t['error'] if t['error'] else ''}")
            lines.append("")
            lines.append("> " + (t["answer"] or "(trống)").replace("\n", "\n> "))
            lines.append("")
    (OUT / f"{name}.md").write_text("\n".join(lines), encoding="utf-8")
    ms = sorted(t["ms"] for r in results for t in r["turns"])
    print(f"turns {len(ms)}, p50 {ms[len(ms) // 2]} ms, p95 {ms[int(len(ms) * 0.95) - 1]} ms")


if __name__ == "__main__":
    main()
