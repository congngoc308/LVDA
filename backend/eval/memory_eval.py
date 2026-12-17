"""Đánh giá riêng bộ nhớ hội thoại trên eval/memory_dev.jsonl (tập dev, viết riêng, không lấy câu từ golden test).

Mỗi lượt chấm bốn thứ, chỉ những thứ lượt đó có kỳ vọng:
- target: lượt đích bộ nhớ chọn (null = câu mới).
- relation: quan hệ với lượt đích nằm trong danh sách chấp nhận.
- must / must_not: cụm phải có / không được có trong câu đã hiểu (câu tự đủ nghĩa hoặc câu đã viết lại), so trên chữ không dấu;
  một mục có thể ghi nhiều cách viết, ngăn bằng “|”.
- constraints: số ràng buộc đang áp sau lượt này.

Chạy: python -m eval.memory_eval [--only mem_03] [--database 1]   (từ thư mục backend)
Kết quả: eval/results/memory-latest.json và memory-latest.md
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from lvda import conversations
from lvda.agent.pipeline import answer_question
from lvda.rag import graph
from lvda.rag.turn import _ascii

HERE = Path(__file__).parent
DEV = HERE / "memory_dev.jsonl"
OUT = HERE / "results"


def _has(text: str, item: str) -> bool:
    return any(alt.strip() and alt.strip() in text for alt in _ascii(item.lower()).split("|"))


def check(t: dict, run: dict, cid: str | None) -> dict:
    it = run.get("interpretation") or {}
    ref = it.get("reference") or {}
    understood = it.get("understood_as") or it.get("rewritten_question") or run.get("question") or ""
    text = _ascii(understood.lower())
    marks: dict[str, bool] = {}
    if "target" in t:
        marks["target"] = ref.get("turn") == t["target"] if ref.get("run_id") else t["target"] is None
    if t.get("relation"):
        marks["relation"] = (ref.get("relation") or "new") in t["relation"]
    if t.get("must"):
        marks["must"] = all(_has(text, m) for m in t["must"])
    if t.get("must_not"):
        marks["must_not"] = not any(_has(text, m) for m in t["must_not"])
    if "constraints" in t:
        marks["constraints"] = len(conversations.get_state(cid)["constraints"]) == t["constraints"]
    return {"understood": understood, "ref": {k: ref.get(k) for k in ("turn", "relation", "confidence", "source", "constraints")},
            "marks": marks, "ok": all(marks.values())}


def run_item(item: dict, database_id: int) -> list[dict]:
    orig_ask = graph.ask
    graph.ask = lambda *a, **kw: orig_ask(*a, **{**kw, "no_cache": True})  # cache có thể che thay đổi của bộ nhớ
    out, cid = [], None
    try:
        for i, t in enumerate(item["turns"], 1):
            t0 = time.perf_counter()
            try:
                run, err = answer_question(database_id, None, t["q"], conversation_id=cid), None
            except Exception as e:  # noqa: BLE001
                run, err = {}, f"{type(e).__name__}: {e}"
            cid = run.get("conversation_id") or cid
            r = check(t, run, cid)
            out.append({"turn": i, "question": t["q"], "status": run.get("status"), "ms": round((time.perf_counter() - t0) * 1000),
                        "error": err, **r})
    finally:
        graph.ask = orig_ask
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="")
    ap.add_argument("--database", type=int, default=1)
    args = ap.parse_args()
    only = {x.strip() for x in args.only.split(",") if x.strip()}
    items = [json.loads(line) for line in DEV.open(encoding="utf-8") if line.strip()]
    items = [x for x in items if not only or x["id"] in only]
    results, per = [], {}
    for it in items:
        turns = run_item(it, int(it.get("database") or args.database))  # hội thoại lấy từ warehouse khác ghi database riêng
        results.append({"id": it["id"], "note": it.get("note"), "turns": turns})
        for t in turns:
            for k, v in t["marks"].items():
                per.setdefault(k, []).append(v)
            print(f"{it['id']}#{t['turn']} {'OK ' if t['ok'] else 'SAI'} {t['ref']} | {t['understood'][:80]}", flush=True)
    OUT.mkdir(exist_ok=True)
    name = "memory-latest" if not only else "memory-partial"
    (OUT / f"{name}.json").write_text(json.dumps(results, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    lines = ["| tiêu chí | đúng |", "|---|---|"]
    lines += [f"| {k} | {sum(v)}/{len(v)} |" for k, v in per.items()]
    turns = [t for r in results for t in r["turns"]]
    lines.append(f"| lượt đúng hết | {sum(t['ok'] for t in turns)}/{len(turns)} |")
    for r in results:
        lines += ["", f"## {r['id']}: {r['note']}"]
        for t in r["turns"]:
            bad = [k for k, v in t["marks"].items() if not v]
            lines.append(f"- {t['turn']}. {t['question']} → {t['understood']} ({t['ref']}){' SAI: ' + ', '.join(bad) if bad else ''}")
    (OUT / f"{name}.md").write_text("\n".join(lines), encoding="utf-8")
    print("\n".join(lines[: len(per) + 3]))


if __name__ == "__main__":
    main()
