"""Rebasing a run onto a newer dataset (`--reuse-from`): copy records of unchanged conversations, run the rest."""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from eval.v2.harness import reuse, schema  # noqa: E402


def conv(iid, qs, gold="SELECT 1", **kw):
    return {"id": iid, "db_id": 1, "split": "dev", "category": "tra_so", "difficulty": "easy", "tags": [], "persona": "ba",
            "turns": [{"q": q, "expect": "answer", "gold_sql": gold} for q in qs], "provenance": {}, **kw}


@pytest.fixture
def src(tmp_path):
    d = tmp_path / "base"
    (d / "data").mkdir(parents=True)
    old = [conv("a", ["số đơn 2017"]), conv("b", ["doanh thu 2018", "còn 2017?"]), conv("c", ["điểm đánh giá"])]
    (d / "data" / "set_dev.jsonl").write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in old) + "\n", encoding="utf-8")
    (d / "manifest.json").write_text(json.dumps({"run_id": "base", "config_hash": "H"}), encoding="utf-8")
    (d / "worker_config.json").write_text(json.dumps({"data_files": [str(tmp_path / "live" / "set_dev.jsonl")]}), encoding="utf-8")
    lines = []
    for it in old:
        for r in range(3):
            lines.append({"item": it["id"], "item_hash": schema.item_hash(it), "run": r, "config_hash": "H",
                          "turns": [{"q": t["q"], "executions": [{"kind": "answer", "sql": "SELECT 2"}]} for t in it["turns"]]})
    (d / "records.jsonl").write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n", encoding="utf-8")
    (d / "rehydrated.json").write_text(json.dumps({"b|1|1|0": {"columns": ["n"], "rows": [[7]]}}), encoding="utf-8")
    return d


def test_unchanged_questions_are_reused_with_new_hashes(src):
    new = [conv("a", ["số đơn 2017"], gold="SELECT 42"), conv("b", ["doanh thu 2018", "còn 2017?"], notes="fixed"),
           conv("c", ["điểm đánh giá trung bình"])]
    copied, summ = reuse.plan(src, new, "H", 3)
    assert summ["reused"] == 2 and summ["rerun"] == 1 and summ["rerun_ids"] == ["c"]
    assert len(copied) == 6 and {r["item"] for r in copied} == {"a", "b"}
    a = next(r for r in copied if r["item"] == "a")
    assert a["item_hash"] == schema.item_hash(new[0]) and a["reused_from"]["run"] == "base"
    b1 = next(r for r in copied if r["item"] == "b" and r["run"] == 1)
    assert b1["turns"][1]["executions"][0]["data"] == [[7]] and b1["turns"][1]["executions"][0]["rehydrated"]


def test_renamed_item_matches_by_questions(src):
    copied, summ = reuse.plan(src, [conv("a2", ["số đơn 2017"])], "H", 3)
    assert summ["reused"] == 1 and copied[0]["reused_from"]["item"] == "a"


def test_other_persona_or_fewer_runs(src):
    _, summ = reuse.plan(src, [conv("a", ["số đơn 2017"], persona="engineer")], "H", 3)
    assert summ["rerun"] == 1
    copied, summ = reuse.plan(src, [conv("a", ["số đơn 2017"])], "H", 5)  # the source has runs 0-2 only
    assert summ["partial"] == 1 and len(copied) == 3


def test_configuration_change_refuses(src):
    with pytest.raises(reuse.ReuseRefused):
        reuse.plan(src, [conv("a", ["số đơn 2017"])], "OTHER", 3)
