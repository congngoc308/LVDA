"""Judge calibration bookkeeping: agreement on real answers only, pooled over packets; planted items apart (offline)."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from eval.v2.harness import calibrate_run as C  # noqa: E402
from eval.v2.harness import packet as P  # noqa: E402


def w(p, obj):
    p.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")


def test_near_duplicate_and_infra():
    assert P.near_duplicate("Số đơn bị hủy năm 2018?", ["so don bi huy nam 2018"])
    assert not P.near_duplicate("doanh thu theo bang năm 2017", ["số đơn bị hủy năm 2018"])
    assert P.is_infra({"llm_unavailable": True}) and P.is_infra({"behaviour": "error"}) and not P.is_infra({"behaviour": "answer"})


def test_agreement_real_only_pooled_over_packets(tmp_path, monkeypatch):
    monkeypatch.setattr(C, "GLOBAL", tmp_path / "_g.json")
    rd = tmp_path / "run"
    rd.mkdir()
    scores = [{"item": f"i{n}", "turn": 0, "run": 0, "behaviour": "answer"} for n in range(8)]
    scores[7]["llm_unavailable"] = True  # an outage answer: excluded from agreement
    (rd / "scores.jsonl").write_text("\n".join(json.dumps(s) for s in scores) + "\n", encoding="utf-8")
    key1 = {f"L0{n}": {"item": f"i{n}", "turn": 0, "run": 0, "kind": "original_right" if n % 2 else "original_wrong",
                       "judge_score": [1, 5, 2, 4][n]} for n in range(4)}
    key1["L04"] = {"item": "i0", "turn": 0, "run": None, "kind": "planted:change_number", "judge_score": None}
    key1["L05"] = {"item": "i1", "turn": 0, "run": None, "kind": "planted:shift_period", "judge_score": None}
    key1["L07"] = {"item": "i7", "turn": 0, "run": 0, "kind": "original_wrong", "judge_score": None}
    w(rd / "labels_key.json", {"packet": "p1", "key": key1})
    w(rd / "labels_key_p2.json", {"packet": "p2", "key": {
        "M01": {"item": "i5", "turn": 0, "run": 0, "kind": "original_right", "judge_score": 5},
        "M02": {"item": "i6", "turn": 0, "run": 0, "kind": "original_wrong", "judge_score": 1}}})
    lab1 = tmp_path / "lvda-labels-p1.json"
    w(lab1, {"packet": "p1", "labels": [{"sheet_id": s, "label": v, "errors": [], "note": ""} for s, v in
                                        [("L00", 1), ("L01", 5), ("L02", 2), ("L03", 5), ("L04", 5), ("L05", 2), ("L07", 1)]]})
    h = C.import_labels(rd, lab1)
    assert h["n"] == 4 and h["by_packet"]["p1"]["excluded_infra"] == ["L07"] and h["unjudged"] == 0
    assert h["owner_planted_catch"]["n"] == 2 and h["owner_planted_catch"]["caught"] == 1
    assert not h["pass"] and json.loads((tmp_path / "_g.json").read_text(encoding="utf-8"))["summary"]["verdict"].startswith("pending")
    lab2 = tmp_path / "lvda-labels-p2.json"
    w(lab2, {"packet": "p2", "labels": [{"sheet_id": "M01", "label": 4}, {"sheet_id": "M02", "label": 2}]})
    h = C.import_labels(rd, lab2)
    assert h["n"] == 6 and set(h["by_packet"]) == {"p1", "p2"} and h["by_packet"]["p2"]["used"] == 2
    assert h["agreement_pass_fail"] == 1.0
