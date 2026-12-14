"""Đo khâu phân loại (T1 lượt hội thoại, M2 ý định) để quyết định có cần JEV không.

Phần T1 (turn_set.json): tỷ lệ câu tự quyết bằng câu mẫu trên máy và độ đúng của từng tầng (máy, JEV, LLM).
Phần M2:
1. Bộ câu có nhãn (intent_set.json + routing_set.json, database Olist): độ chính xác chung, độ chính xác của riêng các
   câu do bộ phân loại (LLM hoặc Cross-Encoder) quyết, và độ hiệu chỉnh xác suất (ECE: xác suất nói 0,9 thì có đúng
   ~90% không).
2. Câu hỏi thật trong N ngày (mọi database): bao nhiêu câu phải nhờ bộ phân loại, phân bố xác suất, tỉ lệ bị 👎.

Chạy: python -m eval.routing_eval [--days 7]   (từ thư mục backend, cần API key LLM để đo đường LLM)

Gợi ý quyết định: cân nhắc JEV khi câu do bộ phân loại quyết đúng dưới 90%, hoặc ECE trên 0,10, hoặc khâu này
chiếm phần lớn độ trễ/chi phí của câu hỏi.
"""

from __future__ import annotations

import json
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

from lvda import db, llm_keys
from lvda.rag import m0
from lvda.rag.m2_m3 import route

HERE = Path(__file__).parent
BUCKETS = [(0.0, 0.5), (0.5, 0.7), (0.7, 0.8), (0.8, 0.9), (0.9, 1.01)]


def labeled() -> list[dict]:
    rows = json.loads((HERE / "intent_set.json").read_text(encoding="utf-8"))
    rows += json.loads((HERE / "routing_set.json").read_text(encoding="utf-8"))
    return [{"q": r["q"], "intent": r["intent"]} for r in rows]


def run_labeled(database_id: int = 1) -> dict:
    llm_keys.current_db.set(database_id)  # dùng khóa đã cắm cho database này nếu có
    out = []
    for r in labeled():
        st = m0.analyze(database_id, r["q"], None)
        st["ctx"] = {"database_id": database_id}
        t = time.perf_counter()
        d = route(st)
        out.append({**r, "got": d["intent"], "p": float(d.get("p") or 0), "adapter": d["adapter"],
                    "ms": round((time.perf_counter() - t) * 1000), "tokens": d.get("tokens", 0)})
    by_rules = [x for x in out if x["adapter"] == "rules"]
    by_model = [x for x in out if x["adapter"] != "rules"]
    ok = lambda xs: sum(x["got"] == x["intent"] for x in xs)  # noqa: E731
    calib = []
    ece = 0.0
    for lo, hi in BUCKETS:
        xs = [x for x in by_model if lo <= x["p"] < hi]
        if xs:
            acc, conf = ok(xs) / len(xs), sum(x["p"] for x in xs) / len(xs)
            ece += len(xs) / max(len(by_model), 1) * abs(acc - conf)
            calib.append({"bucket": f"{lo:.1f}–{min(hi, 1):.1f}", "n": len(xs), "accuracy": round(acc, 3), "mean_p": round(conf, 3)})
    return {
        "total": len(out), "accuracy": round(ok(out) / len(out), 3),
        "by_rules": {"n": len(by_rules), "accuracy": round(ok(by_rules) / max(len(by_rules), 1), 3)},
        "by_classifier": {"n": len(by_model), "accuracy": round(ok(by_model) / max(len(by_model), 1), 3),
                          "adapters": dict(Counter(x["adapter"] for x in by_model)),
                          "avg_ms": round(sum(x["ms"] for x in by_model) / max(len(by_model), 1)),
                          "tokens": sum(int(x["tokens"] or 0) for x in by_model)},
        "calibration": calib, "ece": round(ece, 3),
        "errors": [{k: x[k] for k in ("q", "intent", "got", "p", "adapter")} for x in out if x["got"] != x["intent"]],
    }


def run_turn(database_id: int = 1) -> dict:
    """T1: bao nhiêu câu tự quyết trên máy, đúng bao nhiêu; phần còn lại JEV/LLM quyết đúng bao nhiêu."""
    from lvda.rag import turn

    llm_keys.current_db.set(database_id)
    prev = {"status": "answered", "question": "doanh thu gộp năm 2018", "answer": {"text": "Doanh thu gộp năm 2018: 8,4 triệu BRL."}}
    out = []
    for r in json.loads((HERE / "turn_set.json").read_text(encoding="utf-8")):
        t = time.perf_counter()
        d = turn.classify(r["q"], prev if r["has_prev"] else None, database_id)
        out.append({**r, "got": d["label"], "stage": d["stage"], "adapter": d["adapter"], "p": d.get("p"),
                    "ms": round((time.perf_counter() - t) * 1000)})
    ok = lambda xs: sum(x["got"] == x["label"] for x in xs)  # noqa: E731
    stages = {}
    for s in ("local", "jev", "llm", "local-fallback"):
        xs = [x for x in out if x["stage"] == s]
        if xs:
            stages[s] = {"n": len(xs), "accuracy": round(ok(xs) / len(xs), 3), "avg_ms": round(sum(x["ms"] for x in xs) / len(xs))}
    return {"total": len(out), "accuracy": round(ok(out) / len(out), 3), "stages": stages,
            "errors": [{k: x[k] for k in ("q", "label", "got", "stage", "adapter", "p")} for x in out if x["got"] != x["label"]]}


def real_usage(days: int) -> dict:
    rows = db.fetch_all("""SELECT database_id, usage->'steps' AS steps, feedback, status, final_verdict
                           FROM app.qa_runs WHERE input_kind = 'question' AND created_at > now() - make_interval(days => %s)
                             AND usage ? 'steps'""", (days,))
    per: dict[str, dict] = defaultdict(lambda: {"n": 0, "down": 0, "low_zone": 0, "p": [], "intents": Counter()})
    total_ms = m2_ms = 0.0
    for r in rows:
        steps = r["steps"] or []
        total_ms += sum(float(s.get("ms") or 0) for s in steps)
        m2 = next((s for s in steps if str(s.get("step", "")).startswith("M2")), None)
        if not m2:
            continue
        m2_ms += float(m2.get("ms") or 0)
        a = "rules" if m2.get("adapter") == "rules" else ("llm" if str(m2.get("adapter", "")).startswith("llm") else "cross-encoder")
        g = per[a]
        g["n"] += 1
        g["p"].append(float(m2.get("p") or 0))
        g["low_zone"] += m2.get("zone") == "low"
        g["intents"][m2.get("intent")] += 1
        g["down"] += bool(r["feedback"] and r["feedback"].get("correct") is False)
    return {
        "days": days, "questions": len(rows),
        "m2_share_of_latency": round(m2_ms / total_ms, 3) if total_ms else None,
        "by_adapter": {k: {"n": v["n"], "thumbs_down": v["down"], "low_zone": v["low_zone"],
                           "mean_p": round(sum(v["p"]) / len(v["p"]), 3) if v["p"] else None,
                           "intents": dict(v["intents"])} for k, v in per.items()},
    }


def main() -> None:
    days = int(sys.argv[sys.argv.index("--days") + 1]) if "--days" in sys.argv else 7
    report = {"turn": run_turn(), "labeled": run_labeled(), "real": real_usage(days)}
    out = HERE / "results" / "routing-latest.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    print(json.dumps(report, ensure_ascii=False, indent=1, default=str))


if __name__ == "__main__":
    main()
