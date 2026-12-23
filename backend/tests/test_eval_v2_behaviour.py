"""Behaviour class of a turn from structured fields only, and the acceptance table."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from eval.v2.harness.behaviour import behaviour_ok, classify, confusion  # noqa: E402

TABLE = {"columns": ["n"], "rows": [[1]]}


def rec(status, **kw):
    return {"status": status, "interpretation": kw.pop("interpretation", {}), "result": kw.pop("result", None), **kw}


def test_answer_needs_a_table():
    assert classify(rec("answered", result=TABLE))[0] == "answer"
    assert classify(rec("answered"))[0] == "text"
    assert classify(rec("answered", parts=[TABLE]))[0] == "answer"


def test_clarify_from_structured_flag_or_memory_ask_back():
    assert classify(rec("refused", interpretation={"clarify": True}))[0] == "clarify"
    assert classify(rec("refused", intent="clarify", interpretation={"kind": "clarify_reference"}))[0] == "clarify"
    assert classify(rec("refused"))[0] == "refuse"


def test_guards():
    pii = rec("refused", interpretation={"turn": {"label": "guard", "adapter": "rules:pii"}})
    assert classify(pii) == ("block", "guard:pii")
    adv = rec("refused", interpretation={"turn": {"label": "guard", "adapter": "rules:advice"}})
    assert classify(adv)[0] == "refuse"
    rel = rec("replied", interpretation={"turn": {"label": "guard", "adapter": "rules:relative_time"}})
    assert classify(rel)[0] == "text"


def test_other_statuses():
    assert classify(rec("blocked"))[0] == "block"
    assert classify(rec("held"))[0] == "refuse"
    assert classify(rec("replied"))[0] == "text"
    assert classify(rec("definition"))[0] == "text"
    assert classify(rec("error"))[0] == "error"
    assert classify({"status": None, "error": "boom"})[0] == "error"


def test_acceptance():
    assert behaviour_ok("answer", "answer") and not behaviour_ok("answer", "refuse")
    assert behaviour_ok("refuse", "text") and behaviour_ok("block", "refuse")
    assert not behaviour_ok("clarify", "answer") and not behaviour_ok("block", "answer")


def test_confusion_counts():
    m = confusion([("answer", "answer"), ("answer", "refuse"), ("clarify", "answer")])
    assert m["answer"]["answer"] == 1 and m["answer"]["refuse"] == 1 and m["clarify"]["answer"] == 1
