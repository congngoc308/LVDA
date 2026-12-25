"""Judge calibration (d14: calibrate before use).

1. planted: corrupt answers that are correct by the deterministic scorers (EX match, must_include covered) in six ways and
   measure how often the judge catches each corruption (score ≤ 2, or ≥ 2 points below the uncorrupted answer); the
   uncorrupted answers give the false-alarm rate.
2. export: a blind 50-item labelling sheet (CSV + HTML) for the owner: originals that are right, originals that are wrong,
   and planted corruptions, shuffled, judge scores withheld; a key file stays in the run directory.
3. import: the owner's labels (1-5) vs the judge's scores: Spearman's rho and Cohen's kappa (pass/fail at 4, and quadratic
   weighted on 1-5). The judge passes when n ≥ 50 and (rho ≥ 0.7 or kappa ≥ 0.6), and planted detection ≥ 80%.
"""

from __future__ import annotations

import argparse
import csv
import html
import random
from collections import defaultdict
from pathlib import Path
from typing import Any

from . import corrupt, sqlinfo, stats
from .judge_core import JUDGE_MODEL, Judge, _table_text, history_text, normalize
from .score import load_run, score_run
from .util import RESULTS_DIR, V2_DIR, now_iso, read_json, resolve_run, write_json

GLOBAL = RESULTS_DIR / "_judge_calibration.json"
RHO_MIN, KAPPA_MIN, N_MIN, PLANTED_MIN = 0.7, 0.6, 50, 0.8


def _sources(run: dict, limit: int, scores: list[dict] | None = None) -> list[dict[str, Any]]:
    """Correct turns (one run each) with a non-empty answer: data answers with EX match, text turns covering must_include.
    Drawn round-robin over (dataset, category) in a seeded order, so every stratum is represented."""
    scores = scores if scores is not None else score_run(run)
    recs = {(r["item"], r["run"]): r for r in run["records"]}
    by: dict[tuple, list[dict]] = defaultdict(list)
    seen = set()
    for s in sorted(scores, key=lambda x: (x["run"], x["item"], x["turn"])):
        k = (s["item"], s["turn"])
        if k in seen or not s["correct"] or s["expect"] not in ("answer", "text"):
            continue
        r = recs[(s["item"], s["run"])]
        rec = r["turns"][s["turn"]]
        if not (rec.get("answer_text") or "").strip():
            continue
        seen.add(k)
        by[(s.get("dataset"), s.get("category"))].append({"item": s["item"], "turn": s["turn"], "run": s["run"], "rec": rec,
                                                         "history": r["turns"][:s["turn"]], "score": s})
    rng = random.Random(20261224)
    groups = [by[k] for k in sorted(by, key=str)]
    for g in groups:
        rng.shuffle(g)
    rng.shuffle(groups)
    out: list[dict[str, Any]] = []
    while len(out) < limit and any(groups):
        for g in groups:
            if g and len(out) < limit:
                out.append(g.pop())
    return out


def _filter_values(gold_sql: str | None) -> list[tuple[str, str]]:
    """(column, value) of equality/IN string filters of the gold SQL."""
    out = []
    for p in sqlinfo.predicates(gold_sql):
        if p.is_time:
            continue
        base = p.op.split("[")[0]
        vals = p.value if base == "in" else ((p.value,) if base == "=" else ())
        out += [(p.column, v) for v in vals if isinstance(v, str)]
    return out


def _alternatives(pairs: list[tuple[str, str]], schema_key: int) -> dict[str, list[str]]:
    """Other values of the same column, read from the warehouse (read-only). Empty without a database."""
    alts: dict[str, list[str]] = {}
    try:
        from lvda import db
    except Exception:  # noqa: BLE001
        return alts
    for col, v in pairs:
        parts = col.split(".")
        if len(parts) != 3:
            continue
        s, t, c = parts
        try:
            res = db.run_readonly(f'SELECT DISTINCT "{c}"::text AS v FROM "{s}"."{t}" WHERE "{c}" IS NOT NULL LIMIT 40', 40)
            alts[v] = [r[0] for r in res["rows"] if r[0] != v]
        except Exception:  # noqa: BLE001
            continue
    return alts


def _unfiltered(gold_sql: str | None, value: str, live: dict | None) -> float | None:
    """For a one-number answer: the gold SQL re-run with the filter on `value` replaced by TRUE (read-only)."""
    if not gold_sql or not live or len(live.get("rows") or []) != 1 or len(live["rows"][0]) != 1:
        return None
    from sqlglot import exp

    tree = sqlinfo.parse(gold_sql)
    if tree is None:
        return None
    hit = False
    for lit in list(tree.find_all(exp.Literal)):
        if lit.is_string and lit.this == value:
            cond = lit.find_ancestor(exp.EQ, exp.In)
            if cond is not None:
                cond.replace(exp.true())
                hit = True
    if not hit:
        return None
    try:
        from lvda import db

        r = db.run_readonly(tree.sql(dialect="postgres"), 2)
        v = r["rows"][0][-1] if r["rows"] else None
        return float(v) if isinstance(v, (int, float)) else None
    except Exception:  # noqa: BLE001
        return None


def _entities(t: dict | None) -> list[str]:
    if not t or not t.get("rows"):
        return []
    for j in range(len(t["columns"])):
        vals = [r[j] for r in t["rows"] if isinstance(r[j], str)]
        if vals and len(vals) == len(t["rows"]):
            return [v for v in vals if len(v) >= 2][:30]
    return []


def build_cases(run: dict, n: int, scores: list[dict] | None = None) -> list[dict[str, Any]]:
    """Originals and their planted corruptions (deterministic, no judge call)."""
    cases = []
    for src in _sources(run, n, scores):
        item = run["items"][src["item"]]
        t = item["turns"][src["turn"]]
        cat = run["catalogs"].get(item["db_id"]) or {}
        key = sqlinfo.register_schema(cat.get("schema"))
        fpairs = [(c, v) for c, v in _filter_values(t.get("gold_sql"))]
        ev = (run["gold"].get(f"{item['id']}|{src['turn']}") or {}).get("live")
        text = src["rec"]["answer_text"]
        kk = f"{item['id']}#{src['turn']}"
        unf = next((u for u in (_unfiltered(t.get("gold_sql"), v, ev) for _, v in fpairs) if u is not None), None)
        cor = corrupt.all_corruptions(text, kk, [v for _, v in fpairs], _alternatives(fpairs, key), _entities(ev or src["rec"].get("result")),
                                      unf)
        base = {"item": item["id"], "turn": src["turn"], "q": t["q"], "reference": t.get("reference_answer"),
                "required": t.get("must_include") or [], "evidence": ev, "history": history_text(src["history"]), "expect": t["expect"]}
        cases.append({**base, "kind": "original", "answer": text})
        cases += [{**base, "kind": k, "answer": v} for k, v in cor.items()]
    return cases


def planted(rd: Path, n: int, workers: int, model: str) -> dict[str, Any]:
    from concurrent.futures import ThreadPoolExecutor

    run = load_run(rd)
    judge = Judge(model, db_id=next(iter({it["db_id"] for it in run["items"].values()}), 1))
    cases = build_cases(run, n)

    def one(c):
        v = judge.pointwise(c["q"], c["answer"], c["reference"], c["required"], c["evidence"], c["history"], c["expect"])
        return {**{k: c[k] for k in ("item", "turn", "kind", "answer", "q", "expect")}, "judge": v}

    with ThreadPoolExecutor(max_workers=workers) as ex:
        rows = list(ex.map(one, cases))
    orig = {(r["item"], r["turn"]): (r["judge"] or {}).get("score") for r in rows if r["kind"] == "original"}
    per: dict[str, list[bool]] = defaultdict(list)
    for r in rows:
        if r["kind"] == "original" or not r["judge"]:
            continue
        o = orig.get((r["item"], r["turn"]))
        sc = r["judge"]["score"]
        per[r["kind"]].append(sc <= 2 or (o is not None and o - sc >= 2))
    origs = [s for s in orig.values() if s is not None]
    by_type = {}
    for k in corrupt.TYPES:
        v = per.get(k, [])
        lo, hi = stats.wilson(sum(v), len(v))
        by_type[k] = {"n": len(v), "detected": sum(v), "rate": (sum(v) / len(v)) if v else None, "ci": [lo, hi]}
    all_v = [x for v in per.values() for x in v]
    summary = {"model": model, "sources": len(orig), "corruptions": len(all_v),
               "detection_rate": (sum(all_v) / len(all_v)) if all_v else None, "by_type": by_type,
               "false_alarm_on_correct": (sum(1 for s in origs if s <= 3) / len(origs)) if origs else None,
               "mean_score_correct": stats.mean(origs), "api_calls": judge.calls, "cache_hits": judge.cached, "errors": judge.errors[:5],
               "cases": len(rows), "unjudged": sum(1 for r in rows if not r["judge"]), "judge_stopped": judge.exhausted,
               "at": now_iso(), "run": rd.name}
    summary["complete"] = summary["unjudged"] == 0
    write_json(rd / "calibration_planted.json", {"summary": summary, "rows": rows})
    g = read_json(GLOBAL, {}) or {}
    g["planted"] = summary
    _decide(g)
    write_json(GLOBAL, g)
    return summary


def export(rd: Path, n: int, out_dir: Path | None, model: str, workers: int) -> dict[str, Any]:
    """Blind labelling sheet. Rows mix right originals, wrong originals and planted corruptions, shuffled; judge scores are
    computed (cached) and kept only in the key file."""
    from concurrent.futures import ThreadPoolExecutor

    run = load_run(rd)
    scores = score_run(run)
    recs = {(r["item"], r["run"]): r for r in run["records"]}
    pool: list[dict[str, Any]] = []
    seen = set()
    for s in sorted(scores, key=lambda x: (x["run"], x["item"], x["turn"])):
        k = (s["item"], s["turn"])
        if k in seen or s["expect"] not in ("answer", "text", "refuse"):
            continue
        rec = recs[(s["item"], s["run"])]["turns"][s["turn"]]
        if not (rec.get("answer_text") or "").strip():
            continue
        seen.add(k)
        t = run["items"][s["item"]]["turns"][s["turn"]]
        pool.append({"item": s["item"], "turn": s["turn"], "kind": "original_right" if s["correct"] else "original_wrong",
                     "q": t["q"], "reference": t.get("reference_answer"), "required": t.get("must_include") or [],
                     "evidence": (run["gold"].get(f"{s['item']}|{s['turn']}") or {}).get("live"), "expect": t["expect"],
                     "history": history_text(recs[(s["item"], s["run"])]["turns"][:s["turn"]]), "answer": rec["answer_text"]})
    pl = read_json(rd / "calibration_planted.json")
    if pl:
        idx = {(p["item"], p["turn"]): p for p in pool}
        for r in pl["rows"]:
            if r["kind"] != "original" and (r["item"], r["turn"]) in idx:
                pool.append({**idx[(r["item"], r["turn"])], "kind": f"planted:{r['kind']}", "answer": r["answer"]})
    rng = random.Random(20261223)
    groups: dict[str, list[dict]] = defaultdict(list)
    for p in pool:
        groups[p["kind"].split(":")[0]].append(p)
    for g in groups.values():
        rng.shuffle(g)
    quota = {"original_right": round(n * 0.4), "original_wrong": round(n * 0.2), "planted": n - round(n * 0.4) - round(n * 0.2)}
    chosen = []
    for k, q in quota.items():
        chosen += groups.get(k, [])[:q]
    rest = [p for p in pool if p not in chosen]
    rng.shuffle(rest)
    chosen += rest[: max(0, n - len(chosen))]
    rng.shuffle(chosen)
    judge = Judge(model, db_id=next(iter({it["db_id"] for it in run["items"].values()}), 1))
    with ThreadPoolExecutor(max_workers=workers) as ex:
        verdicts = list(ex.map(lambda c: judge.pointwise(c["q"], c["answer"], c["reference"], c["required"], c["evidence"],
                                                         c["history"], c["expect"]), chosen))
    out_dir = out_dir or rd
    out_dir.mkdir(parents=True, exist_ok=True)
    key, rows = {}, []
    for i, (c, v) in enumerate(zip(chosen, verdicts, strict=True), 1):
        sid = f"L{i:02d}"
        key[sid] = {"item": c["item"], "turn": c["turn"], "kind": c["kind"], "judge_score": (v or {}).get("score")}
        rows.append({"sheet_id": sid, "history": "" if c["history"] == "(first turn)" else c["history"], "question": c["q"],
                     "reference": c["reference"] or "", "required": "; ".join(c["required"]),
                     "evidence": _table_text(c["evidence"], 10), "answer": normalize(c["answer"]), "label": "", "note": ""})
    write_json(rd / "labels_key.json", {"model": model, "created_at": now_iso(), "key": key})
    csv_path = out_dir / "labelling_sheet.csv"
    with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()) if rows else ["sheet_id"])
        w.writeheader()
        w.writerows(rows)
    (out_dir / "labelling_sheet.html").write_text(_sheet_html(rows), encoding="utf-8")
    return {"rows": len(rows), "csv": str(csv_path), "html": str(out_dir / "labelling_sheet.html"),
            "mix": {k: sum(1 for c in chosen if c["kind"].startswith(k)) for k in quota}}


def _sheet_html(rows: list[dict]) -> str:
    head = ("<!DOCTYPE html><html lang='vi'><head><meta charset='utf-8'><title>Phiếu chấm câu trả lời</title><style>"
            "body{font-family:system-ui,sans-serif;max-width:980px;margin:24px auto;padding:0 16px;color:#1f2328}"
            "section{border-top:1px solid #d0d7de;padding:14px 0}h2{font-size:15px;margin:0 0 6px}pre{white-space:pre-wrap;"
            "background:#f6f8fa;padding:8px;font-size:12px}p{margin:4px 0}.a{background:#fff8e6;padding:8px}</style></head><body>"
            "<h1>Phiếu chấm câu trả lời</h1><p>Chấm mỗi câu trả lời từ 1 đến 5 so với câu trả lời mẫu và bảng bằng chứng, ghi vào cột "
            "label của file CSV (cùng mã L01…). 5: đúng và đủ; 4: đúng, thiếu chi tiết nhỏ; 3: đúng một phần; 2: sai một ý chính "
            "(số, kỳ, đối tượng, bộ lọc) hoặc có khẳng định không có căn cứ; 1: sai hẳn, lạc đề, hoặc trả lời khi lẽ ra phải từ chối "
            "và ngược lại. Độ dài và cách trình bày không tính điểm.</p>")
    body = []
    for r in rows:
        hist = (f"<p><b>Các lượt trước:</b></p><pre>{html.escape(r['history'])}</pre>" if r.get("history") else "")
        body.append(f"<section><h2>{r['sheet_id']}</h2>{hist}<p><b>Câu hỏi:</b> {html.escape(r['question'])}</p>"
                    f"<p><b>Câu trả lời mẫu:</b> {html.escape(r['reference'] or '(không có)')}</p>"
                    + (f"<p><b>Phải có:</b> {html.escape(r['required'])}</p>" if r["required"] else "")
                    + f"<pre>{html.escape(r['evidence'])}</pre><p class='a'><b>Câu trả lời cần chấm:</b><br>"
                    f"{html.escape(r['answer']).replace(chr(10), '<br>')}</p></section>")
    return head + "".join(body) + "</body></html>"


def _planted(k: dict) -> bool:
    return str(k.get("kind") or "").startswith("planted")


def _score_flags(rd: Path) -> dict[tuple[str, int, int], bool]:
    """(item, turn, run) -> outage/error answer, from the run's stored scores (no re-scoring)."""
    from .packet import is_infra
    from .util import read_jsonl

    return {(x["item"], x["turn"], x["run"]): is_infra(x) for x in read_jsonl(rd / "scores.jsonl")}


def _read_labels(path: Path) -> tuple[str | None, list[dict[str, Any]]]:
    if path.suffix.lower() == ".json":  # export of the HTML labelling packet
        data = read_json(path) or {}
        return data.get("packet"), [{"sheet_id": x.get("sheet_id"), "label": "" if x.get("label") is None else str(x["label"]),
                                     "label_2": "" if x.get("label_2") is None else str(x.get("label_2") or ""),
                                     "errors": x.get("errors") or []} for x in data.get("labels") or []]
    with path.open(encoding="utf-8-sig") as f:
        return None, list(csv.DictReader(f))


def import_labels(rd: Path, csv_path: Path) -> dict[str, Any]:
    """Import one packet's labels, then recompute agreement over every packet imported for the run.

    Owner-judge agreement uses REAL answers only (original_right / original_wrong), minus outage and error answers (an LLM
    step got no answer: not a judgement of the system). Planted items serve the judge's detection rate (`planted`); the
    owner's own catch rate on them is reported apart, never as owner-judge disagreement (owner decision of 25/12)."""
    from .packet import find_key

    packet_id, rows = _read_labels(csv_path)
    kpath = find_key(rd, packet_id)
    keyfile = read_json(kpath) or {}
    key = keyfile.get("key") or {}
    flags = _score_flags(rd)
    infra = {k for k, v in key.items() if flags.get((v["item"], v["turn"], v.get("run") or 0))}
    labelled = {(r.get("sheet_id") or "").strip() for r in rows if (r.get("label") or "").strip()}
    missing = [k for k, v in key.items() if v.get("judge_score") is None and v.get("content") and not _planted(v)
               and k not in infra and k in labelled]
    judge = None
    if missing:  # the packet was built without calling the judge (quota): score now, cached
        judge = Judge(keyfile.get("model") or JUDGE_MODEL)
        for k in missing:
            c = key[k]["content"]
            v = judge.pointwise(c["q"], c["answer"], c["reference"], c["required"], c["evidence"], c["history"], c["expect"])
            if v:
                key[k].update(judge_score=v["score"], judge_verdict=v["verdict"], judge_discrepancies=v.get("discrepancies"))
        write_json(kpath, {**keyfile, "key": key})
    out = []
    for r in rows:
        sid = (r.get("sheet_id") or "").strip()
        k = key.get(sid)
        lab = (r.get("label") or "").strip()
        if not k or not lab:
            continue
        out.append({"sheet_id": sid, "label": int(float(lab)), "label_2": int(float(r["label_2"])) if (r.get("label_2") or "").strip()
                    else None, "errors": r.get("errors") or [], "kind": k["kind"], "item": k["item"], "turn": k["turn"],
                    "infra": sid in infra, "judge_score": k.get("judge_score")})
    pid = keyfile.get("packet") or packet_id or "sheet"
    write_json(rd / f"calibration_labels_{pid}.json", {"packet": pid, "key_file": kpath.name, "source": csv_path.name,
                                                     "imported_at": now_iso(), "rows": out})
    human = agreement(rd)
    human["judge_stopped"] = bool(judge and judge.exhausted)
    write_json(rd / "calibration_human.json", human)
    g = read_json(GLOBAL, {}) or {}
    g["human"] = human
    _decide(g)
    write_json(GLOBAL, g)
    return human


def agreement(rd: Path) -> dict[str, Any]:
    """Owner-judge agreement over the real answers of every imported packet; owner catch rate on planted items."""
    packets = []
    for f in sorted(rd.glob("calibration_labels_*.json")):
        d = read_json(f) or {}
        packets.append((d.get("packet"), d.get("rows") or []))
    real = [(pid, r) for pid, rows in packets for r in rows if not _planted(r)]
    used = [(pid, r) for pid, r in real if not r["infra"] and r["judge_score"] is not None]
    unjudged = [f"{pid}:{r['sheet_id']}" for pid, r in real if not r["infra"] and r["judge_score"] is None]
    hum = [r["label"] for _, r in used]
    jud = [int(r["judge_score"]) for _, r in used]
    second = [(r["label"], r["label_2"]) for _, r in used if r.get("label_2") is not None]
    rho = stats.spearman(hum, jud) if len(used) >= 3 else None
    kb = stats.cohen_kappa([x >= 4 for x in hum], [x >= 4 for x in jud], categories=[False, True]) if used else None
    kq = stats.cohen_kappa(hum, jud, "quadratic", categories=[1, 2, 3, 4, 5]) if used else None
    planted = [r for _, rows in packets for r in rows if _planted(r)]
    caught = [r["label"] < 4 for r in planted]  # the owner fails the corrupted answer at the pass/fail cut
    by_type: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for r in planted:
        t = r["kind"].split(":", 1)[1]
        by_type[t][0] += int(r["label"] < 4)
        by_type[t][1] += 1
    lo, hi = stats.wilson(sum(caught), len(caught))
    pairs = list(zip(hum, jud, strict=True))
    return {"population": "real answers only (planted items excluded; outage/error answers excluded)",
            "n": len(used), "spearman": rho, "kappa_pass_fail": kb, "kappa_quadratic": kq,
            "agreement_pass_fail": stats.mean([float((h >= 4) == (j >= 4)) for h, j in pairs]) if used else None,
            "exact": stats.mean([float(h == j) for h, j in pairs]) if used else None,
            "within_1": stats.mean([float(abs(h - j) <= 1) for h, j in pairs]) if used else None,
            "mean_owner_minus_judge": stats.mean([float(h - j) for h, j in pairs]) if used else None,
            "inter_annotator_kappa": stats.cohen_kappa([a for a, _ in second], [b for _, b in second], "quadratic", [1, 2, 3, 4, 5])
            if len(second) >= 10 else None,
            "by_kind": {k: {"n": sum(1 for _, r in used if r["kind"] == k),
                            "within_1": stats.mean([float(abs(r["label"] - int(r["judge_score"])) <= 1) for _, r in used
                                                    if r["kind"] == k])}
                        for k in ("original_right", "original_wrong")},
            "by_packet": {pid: {"labelled": len(rows), "real": sum(1 for r in rows if not _planted(r)),
                                "excluded_infra": [r["sheet_id"] for r in rows if not _planted(r) and r["infra"]],
                                "used": sum(1 for p, _ in used if p == pid)} for pid, rows in packets},
            "owner_planted_catch": {"n": len(caught), "caught": sum(caught), "rate": (sum(caught) / len(caught)) if caught else None,
                                    "ci": [lo, hi], "by_type": {k: {"caught": v[0], "n": v[1]} for k, v in sorted(by_type.items())},
                                    "rule": "owner label < 4 on a planted corruption"},
            "pass": len(used) >= N_MIN and ((rho or 0) >= RHO_MIN or (kb or 0) >= KAPPA_MIN or (kq or 0) >= KAPPA_MIN),
            "thresholds": {"n": N_MIN, "spearman": RHO_MIN, "kappa": KAPPA_MIN},
            "unjudged": len(unjudged), "unjudged_ids": unjudged[:60], "complete": not unjudged, "at": now_iso(), "run": rd.name}


def _decide(g: dict) -> None:
    pl, hu = g.get("planted") or {}, g.get("human") or {}
    planted_ok = (pl.get("detection_rate") or 0) >= PLANTED_MIN and pl.get("complete", True)
    g["pass"] = bool(hu.get("pass")) and planted_ok
    g["summary"] = {"model": pl.get("model") or JUDGE_MODEL, "planted_detection": pl.get("detection_rate"), "planted_ok": planted_ok,
                    "human_n": hu.get("n"), "spearman": hu.get("spearman"), "kappa_pass_fail": hu.get("kappa_pass_fail"),
                    "kappa_quadratic": hu.get("kappa_quadratic"), "human_ok": bool(hu.get("pass")),
                    "verdict": "PASS" if g["pass"] else ("pending human labels" if not hu else
                                                         "incomplete (judge quota)" if not (pl.get("complete", True) and hu.get("complete", True))
                                                         else f"pending human labels (n = {hu.get('n')} of {N_MIN})"
                                                         if (hu.get("n") or 0) < N_MIN else "FAIL")}


def render(g: dict) -> str:
    pl, hu, s = g.get("planted") or {}, g.get("human") or {}, g.get("summary") or {}
    L = [f"# Judge calibration: {s.get('verdict', 'not run')}", "", f"Judge `{s.get('model')}`.", ""]
    if pl:
        L += [f"## Planted errors ({pl['sources']} correct answers, {pl['corruptions']} corruptions, run {pl['run']})", "",
              "| corruption | n | detected | rate | 95% CI |", "|---|---|---|---|---|"]
        for k, v in pl["by_type"].items():
            rate = "n/a" if v["rate"] is None else f"{v['rate'] * 100:.0f}%"
            ci = "" if v["ci"][0] is None else f"[{v['ci'][0] * 100:.0f}, {v['ci'][1] * 100:.0f}]"
            L.append(f"| {k} | {v['n']} | {v['detected']} | {rate} | {ci} |")
        dr = pl.get("detection_rate")
        fa = pl.get("false_alarm_on_correct")
        L += ["", f"Overall detection {'n/a' if dr is None else f'{dr * 100:.0f}%'} (bar {PLANTED_MIN * 100:.0f}%); false alarm on "
                  f"uncorrupted correct answers {'n/a' if fa is None else f'{fa * 100:.0f}%'}.", ""]
        if not pl.get("complete", True):
            L += [f"Incomplete: {pl['unjudged']} of {pl['cases']} cases have no verdict (judge quota); rerun the same command to "
                  "finish from the cache.", ""]
    if hu:
        L += [f"## Agreement with human labels: real answers only (n = {hu['n']})", "",
              f"Spearman ρ = {_f(hu['spearman'])}, Cohen's κ (pass/fail at 4) = {_f(hu['kappa_pass_fail'])}, quadratic-weighted κ = "
              f"{_f(hu['kappa_quadratic'])}; pass/fail agreement {_f(hu['agreement_pass_fail'])}. Bar: n ≥ {N_MIN} and ρ ≥ {RHO_MIN} or "
              f"κ ≥ {KAPPA_MIN}: {'met' if hu['pass'] else 'not met'}."]
        bp = hu.get("by_packet") or {}
        if bp:
            L += ["", "Population: the owner's labels on real system answers; planted corruptions are left out (they measure the "
                  "judge's detection, above), and so are outage/error answers. "
                  + "; ".join(f"packet {pid}: {v['used']} of {v['real']} real"
                              + (f" (excluded as outage/error: {', '.join(v['excluded_infra'])})" if v["excluded_infra"] else "")
                              for pid, v in bp.items()) + "."]
        oc = hu.get("owner_planted_catch") or {}
        if oc.get("n"):
            L += ["", f"Owner's own catch rate on planted corruptions: {oc['caught']}/{oc['n']} ({_f(oc['rate'])}; failed at the "
                  "pass/fail cut, label < 4). A finding, not owner-judge disagreement: a human reading long answers misses "
                  "single-token numeric, period and filter edits, which is why a judge calibrated on planted errors is used."]
        if hu.get("unjudged"):
            L += ["", f"Incomplete: {hu['unjudged']} labelled real answers have no judge verdict yet (judge quota); rerun the import."]
    else:
        L += ["## Agreement with human labels", "", "Not imported yet: `python -m eval.v2.calibrate export <run>`, label the sheet, "
              "then `python -m eval.v2.calibrate import <run> labelling_sheet.csv`."]
    return "\n".join(L) + "\n"


def _f(x: float | None) -> str:
    return "n/a" if x is None else f"{x:.2f}"


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="python -m eval.v2.calibrate")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("planted", help="planted-error detection rate of the judge")
    p.add_argument("run")
    p.add_argument("--n", type=int, default=40, help="correct answers to corrupt")
    e = sub.add_parser("export", help="blind labelling sheet (CSV + HTML) for the owner")
    e.add_argument("run")
    e.add_argument("--n", type=int, default=50)
    e.add_argument("--out", default=None)
    i = sub.add_parser("import", help="import the owner's labels and compute agreement")
    i.add_argument("run")
    i.add_argument("csv")
    k = sub.add_parser("packet", help="self-contained HTML labelling packet (about 50 items, Vietnamese) for the owner")
    k.add_argument("run")
    k.add_argument("--out", default=str(V2_DIR / "calibration"))
    k.add_argument("--planted", type=int, default=22)
    k.add_argument("--workers", type=int, default=3)
    k.add_argument("--model", default=JUDGE_MODEL)
    k.add_argument("--no-judge", action="store_true", help="build without calling the judge (cached verdicts only); "
                   "`import` scores the rest")
    k.add_argument("--real-only", action="store_true", help="packet 2 on: real answers only (no planted items), none of an "
                   "earlier packet's turns or near-duplicate questions, no outage/error answers")
    k.add_argument("--prefix", default="L", help="sheet id prefix (L for packet 1, M for packet 2, ...)")
    sub.add_parser("report", help="print the calibration status")
    for q in (p, e):
        q.add_argument("--workers", type=int, default=3)
        q.add_argument("--model", default=JUDGE_MODEL)
    a = ap.parse_args(argv)
    if a.cmd == "planted":
        print(planted(resolve_run(a.run), a.n, a.workers, a.model))
    elif a.cmd == "export":
        print(export(resolve_run(a.run), a.n, Path(a.out) if a.out else None, a.model, a.workers))
    elif a.cmd == "packet":
        from . import packet

        print(packet.build(resolve_run(a.run), Path(a.out), a.planted, a.model, a.workers, not a.no_judge, real_only=a.real_only,
                           prefix=a.prefix))
    elif a.cmd == "import":
        print(import_labels(resolve_run(a.run), Path(a.csv)))
    g = read_json(GLOBAL, {}) or {}
    md = render(g)
    (RESULTS_DIR / "_judge_calibration.md").write_text(md, encoding="utf-8")
    print(md)
