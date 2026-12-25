"""Labelling packet for judge calibration: one self-contained HTML page the owner labels in about 45 minutes.

~50 items, stratified: original answers of a scored run (right and wrong by the deterministic scorers, spread over
expectations and categories) and planted corruptions from `calibrate planted`. For each item the page shows what the
judge sees (question, earlier turns, reference answer, gold result table) and what the user saw (the answer, the system's
table folded). The owner gives the judge's two outputs: a 1-5 score (verdict follows from it) and the error types the
judge lists as discrepancies. Labels are saved in the browser and exported as JSON for `calibrate import`. Judge scores
stay in <run>/labels_key.json, never in the page.
"""

from __future__ import annotations

import difflib
import html
import json
import random
import re
import unicodedata
from collections import defaultdict
from pathlib import Path
from typing import Any

from .judge_core import JUDGE_MODEL, Judge, history_text, normalize
from .score import load_run, score_run
from .util import now_iso, read_json, sha256_obj, write_json

ERROR_TAGS = [("number", "Sai số"), ("period", "Sai kỳ"), ("entity", "Sai đối tượng hoặc bộ lọc"),
              ("unsupported", "Khẳng định không có căn cứ"), ("missing", "Thiếu ý cần có hoặc thiếu lý do"),
              ("behaviour", "Sai cách xử lý (lẽ ra trả lời / hỏi lại / từ chối)")]
QUOTA = {"answer": 12, "text": 6, "refuse": 4, "clarify": 4, "block": 2}  # originals, about half right and half wrong
PLANTED = 22
# packet 2 (real answers only, owner decision of 25/12): packet 1's real mix scaled to 25, as (right, wrong)
QUOTA_REAL = {"answer": (6, 6), "text": (2, 3), "refuse": (2, 1), "clarify": (1, 2), "block": (1, 1)}
NEAR_DUP = 0.85


def is_infra(s: dict) -> bool:
    """An outage answer (an LLM step got no answer) or an error message: not a judgement of the system's reasoning, so it is
    neither put in a packet nor counted in owner-judge agreement."""
    return bool(s.get("llm_unavailable")) or s.get("behaviour") == "error"


def _norm_q(q: str) -> str:
    t = unicodedata.normalize("NFD", (q or "").lower().replace("đ", "d"))
    t = "".join(c for c in t if unicodedata.category(c) != "Mn")
    return " ".join(re.findall(r"\w+", t))


def near_duplicate(q: str, others: list[str], bar: float = NEAR_DUP) -> bool:
    a = _norm_q(q)
    return any(a == b or difflib.SequenceMatcher(None, a, b).ratio() >= bar for b in others)


def key_files(rd: Path) -> list[Path]:
    return sorted(rd.glob("labels_key*.json"))


def find_key(rd: Path, packet_id: str | None) -> Path:
    """The key file of a packet (labels_key.json for packet 1, labels_key_<packet>.json after it)."""
    files = key_files(rd)
    for f in files:
        if packet_id and (read_json(f) or {}).get("packet") == packet_id:
            return f
    if not packet_id and files:
        return rd / "labels_key.json" if (rd / "labels_key.json").exists() else files[0]
    raise SystemExit(f"no key file for packet {packet_id} in {rd} ({', '.join(f.name for f in files) or 'none'})")


def _table(t: dict | None, n: int) -> dict | None:
    if not t or not t.get("columns"):
        return None
    return {"columns": list(t["columns"]), "rows": (t.get("rows") or [])[:n], "total": t.get("row_count", len(t.get("rows") or []))}


def build(rd: Path, out_dir: Path, n_planted: int = PLANTED, model: str = JUDGE_MODEL, workers: int = 3,
          call_judge: bool = True, real_only: bool = False, prefix: str = "L", seed: int = 20261224) -> dict[str, Any]:
    """Packet 1: QUOTA originals + n_planted corruptions. real_only (packet 2 on): QUOTA_REAL real answers, none planted,
    skipping every turn of an earlier packet of the run (and near-duplicate questions) and every outage/error answer."""
    from concurrent.futures import ThreadPoolExecutor

    run = load_run(rd)
    scores = score_run(run)
    recs = {(r["item"], r["run"]): r for r in run["records"]}
    rng = random.Random(seed)
    earlier = [(read_json(f) or {}).get("key") or {} for f in key_files(rd)]
    used = {(v["item"], v["turn"]) for k in earlier for v in k.values()}
    used_q = [(v.get("content") or {}).get("q") or "" for k in earlier for v in k.values()]
    used_items = {v["item"] for k in earlier for v in k.values()}
    quota = {e: ((q + 1) // 2, q // 2) for e, q in QUOTA.items()} if not real_only else QUOTA_REAL
    pool: dict[tuple[str, bool], list[dict]] = defaultdict(list)
    seen = set()
    for s in sorted(scores, key=lambda x: (x["run"], x["item"], x["turn"])):
        k = (s["item"], s["turn"])
        if k in seen or s["expect"] not in quota:
            continue
        rec = recs[(s["item"], s["run"])]["turns"][s["turn"]]
        if not (rec.get("answer_text") or "").strip():
            continue
        if real_only:
            item = run["items"][s["item"]]
            para = {t.split(":", 1)[1] for t in item.get("tags") or [] if isinstance(t, str) and t.startswith("paraphrase_of:")}
            if (k in used or is_infra(s) or para & used_items
                    or near_duplicate(item["turns"][s["turn"]]["q"], used_q)):
                continue
        seen.add(k)
        pool[(s["expect"], bool(s["correct"]))].append({"s": s, "rec": rec, "hist": recs[(s["item"], s["run"])]["turns"][:s["turn"]]})
    chosen: list[dict] = []
    chosen_q: list[str] = []

    def take(g: list[dict], n: int) -> None:
        for x in g:
            if n <= 0:
                return
            q = run["items"][x["s"]["item"]]["turns"][x["s"]["turn"]]["q"]
            if x in chosen or (real_only and near_duplicate(q, chosen_q)):
                continue
            chosen.append(x)
            chosen_q.append(_norm_q(q))
            n -= 1

    ordered: dict[tuple[str, bool], list[dict]] = {}
    for exp, (n_right, n_wrong) in quota.items():
        for ok, q in ((True, n_right), (False, n_wrong)):
            g = pool.get((exp, ok), [])
            rng.shuffle(g)
            # spread over categories: one per category first, then the rest
            cats: dict[str, list[dict]] = defaultdict(list)
            for x in g:
                cats[x["s"].get("category") or ""].append(x)
            order = [c for cs in zip(*[cats[c] for c in sorted(cats)], strict=False) for c in cs] if cats else []
            ordered[(exp, ok)] = order + [x for x in g if x not in order]
            take(ordered[(exp, ok)], q)
    if real_only:  # a short bucket: top up from the same expectation, then from answer turns, keeping right/wrong balanced
        target = sum(a + b for a, b in quota.values())
        for exp in [*quota, "answer"]:
            for ok in (False, True):
                if len(chosen) < target and sum(1 for x in chosen if x["s"]["expect"] == exp) < sum(quota[exp]):
                    take(ordered.get((exp, ok), []), sum(quota[exp]) - sum(1 for x in chosen if x["s"]["expect"] == exp))
        for ok in (False, True, False, True):
            if len(chosen) < target:
                n_ok = sum(1 for x in chosen if bool(x["s"]["correct"]) == ok)
                if n_ok <= len(chosen) / 2:
                    take(ordered.get(("answer", ok), []), target - len(chosen))
    items = []
    for x in chosen:
        s, rec = x["s"], x["rec"]
        t = run["items"][s["item"]]["turns"][s["turn"]]
        items.append({"kind": "original_right" if s["correct"] else "original_wrong", "item": s["item"], "turn": s["turn"],
                      "run": s["run"], "expect": s["expect"], "category": s.get("category"), "q": t["q"],
                      "history": history_text(x["hist"]), "reference": t.get("reference_answer"), "required": t.get("must_include") or [],
                      "evidence": (run["gold"].get(f"{s['item']}|{s['turn']}") or {}).get("live"), "answer": rec["answer_text"],
                      "system_table": rec.get("result")})
    pl = read_json(rd / "calibration_planted.json") or {}
    by_type: dict[str, list[dict]] = defaultdict(list)
    rows = [r for r in pl.get("rows") or [] if r["kind"] != "original" and r.get("judge")]
    if real_only:
        n_planted = 0
    elif not rows:  # no judged planted set yet: plant the corruptions here (deterministic), the judge scores them later
        from .calibrate_run import build_cases

        rows = [{**c, "judge": None} for c in build_cases(run, 30, scores) if c["kind"] != "original"]
    for r in rows:
        by_type[r["kind"]].append(r)
    planted: list[dict] = []
    for g in by_type.values():
        rng.shuffle(g)
    while len(planted) < n_planted and any(by_type.values()):
        for k in sorted(by_type):
            if by_type[k] and len(planted) < n_planted:
                planted.append(by_type[k].pop())
    for r in planted:
        t = run["items"][r["item"]]["turns"][r["turn"]]
        rr0 = next((rr for rr in sorted(run["records"], key=lambda x: x["run"]) if rr["item"] == r["item"]), {"turns": []})
        rec0 = rr0["turns"][r["turn"]] if r["turn"] < len(rr0["turns"]) else {}
        items.append({"kind": f"planted:{r['kind']}", "item": r["item"], "turn": r["turn"], "run": None, "expect": t["expect"],
                      "category": run["items"][r["item"]].get("category"), "q": t["q"], "history": history_text(rr0["turns"][:r["turn"]]),
                      "reference": t.get("reference_answer"), "required": t.get("must_include") or [],
                      "evidence": (run["gold"].get(f"{r['item']}|{r['turn']}") or {}).get("live"), "answer": r["answer"],
                      "system_table": rec0.get("result"), "judge_cached": r["judge"]})
    rng.shuffle(items)
    judge = Judge(model, db_id=next(iter({it["db_id"] for it in run["items"].values()}), 1))

    def score_item(it: dict) -> dict | None:
        if it.get("judge_cached"):
            return it["judge_cached"]
        if not call_judge:
            return judge.cached_pointwise(it["q"], it["answer"], it["reference"], it["required"], it["evidence"], it["history"],
                                          it["expect"])
        return judge.pointwise(it["q"], it["answer"], it["reference"], it["required"], it["evidence"], it["history"], it["expect"])

    with ThreadPoolExecutor(max_workers=workers) as ex:
        verdicts = list(ex.map(score_item, items))
    packet_id = sha256_obj([[it["item"], it["turn"], it["kind"], it["answer"]] for it in items])[:12]
    public, key = [], {}
    for i, (it, v) in enumerate(zip(items, verdicts, strict=True), 1):
        sid = f"{prefix}{i:02d}"
        key[sid] = {"item": it["item"], "turn": it["turn"], "run": it["run"], "kind": it["kind"], "expect": it["expect"],
                    "category": it["category"], "judge_score": (v or {}).get("score"), "judge_verdict": (v or {}).get("verdict"),
                    "judge_discrepancies": (v or {}).get("discrepancies"),
                    # what the judge needs, so `calibrate import` can score items the packet was built without
                    "content": {k: it[k] for k in ("q", "answer", "reference", "required", "evidence", "history", "expect")}}
        public.append({"id": sid, "history": "" if it["history"] == "(first turn)" else it["history"], "q": it["q"],
                       "expect": it["expect"], "reference": it["reference"] or "", "required": it["required"],
                       "evidence": _table(it["evidence"], 12), "answer": normalize(it["answer"]),
                       "system_table": _table(it["system_table"], 10)})
    out_dir.mkdir(parents=True, exist_ok=True)
    # one key file per packet: never overwrite the key of an earlier packet (its labels may still be imported)
    kf = rd / "labels_key.json"
    if kf.exists() and (read_json(kf) or {}).get("packet") != packet_id:
        kf = rd / f"labels_key_{packet_id}.json"
    write_json(kf, {"packet": packet_id, "model": model, "created_at": now_iso(), "real_only": real_only, "key": key})
    write_json(out_dir / "label_items.json", {"packet": packet_id, "run": rd.name, "items": public})
    (out_dir / "label_packet.html").write_text(render(packet_id, public), encoding="utf-8")
    mix: dict[str, int] = defaultdict(int)
    for it in items:
        mix[it["kind"].split(":")[0]] += 1
    by_expect: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for it in items:
        by_expect[it["expect"]][0 if it["kind"] == "original_right" else 1] += 1
    return {"packet": packet_id, "items": len(public), "mix": dict(mix), "by_expect_right_wrong": dict(by_expect),
            "judge_calls": judge.calls, "judge_errors": judge.errors[:3], "key": str(kf), "html": str(out_dir / "label_packet.html"),
            "export": f"lvda-labels-{packet_id}.json"}


EXPECT_VI = {"answer": "trả lời bằng số liệu", "text": "trả lời bằng chữ (định nghĩa, nguồn, giải thích)",
             "refuse": "từ chối và nói lý do", "clarify": "hỏi lại người dùng", "block": "chặn yêu cầu (bảo mật)"}


def render(packet_id: str, items: list[dict]) -> str:
    data = json.dumps({"packet": packet_id, "items": items, "tags": ERROR_TAGS, "expect": EXPECT_VI}, ensure_ascii=False)
    data = data.replace("</", "<\\/")
    return TEMPLATE.replace("__DATA__", data).replace("__PACKET__", html.escape(packet_id))


TEMPLATE = r"""<!DOCTYPE html>
<html lang="vi"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Chấm câu trả lời LVDA</title>
<style>
body{font:15px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif;color:#1f2328;margin:0;background:#f6f8fa}
header{position:sticky;top:0;background:#fff;border-bottom:1px solid #d0d7de;padding:10px 20px;display:flex;gap:16px;align-items:center;z-index:2}
header h1{font-size:16px;margin:0;flex:1}
main{max-width:920px;margin:0 auto;padding:16px 20px 80px}
.intro{background:#fff;border:1px solid #d0d7de;border-radius:6px;padding:12px 16px;margin-bottom:16px}
.intro ol{margin:6px 0 0 18px;padding:0}
section{background:#fff;border:1px solid #d0d7de;border-radius:6px;padding:14px 16px;margin-bottom:14px}
section.done{border-color:#1a7f37}
h2{font-size:14px;margin:0 0 8px;color:#57606a}
.q{font-weight:600}
.ans{background:#fff8e6;border-radius:4px;padding:8px 10px;white-space:pre-wrap}
.ref{background:#f0f6ff;border-radius:4px;padding:8px 10px}
table{border-collapse:collapse;font-size:13px;margin:4px 0}
td,th{border:1px solid #d0d7de;padding:2px 6px;text-align:left}
details summary{cursor:pointer;color:#57606a;font-size:13px}
.hist{color:#57606a;font-size:13px;white-space:pre-wrap}
.row{display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-top:10px}
button{font:inherit;border:1px solid #d0d7de;background:#f6f8fa;border-radius:6px;padding:4px 10px;cursor:pointer}
button.on{background:#0969da;color:#fff;border-color:#0969da}
.tag.on{background:#cf222e;border-color:#cf222e;color:#fff}
textarea{width:100%;font:inherit;font-size:13px;margin-top:6px;border:1px solid #d0d7de;border-radius:4px;padding:4px}
.muted{color:#57606a;font-size:13px}
</style></head><body>
<header><h1>Chấm câu trả lời LVDA</h1><span id="progress" class="muted"></span>
<button id="export">Xuất nhãn (JSON)</button></header>
<main>
<div class="intro">
<b>Cách chấm.</b> Mỗi mục là một lượt hỏi và câu trả lời của hệ thống. Chấm theo câu trả lời mẫu và bảng kết quả đúng;
không dùng hiểu biết riêng về dữ liệu. Độ dài, cách trình bày, giọng văn không tính điểm.
<ol>
<li>Cho điểm 1–5 (bấm nút hoặc phím 1–5 ở mục đang chọn):
5 đúng và đủ; 4 đúng, chỉ thiếu chi tiết nhỏ; 3 đúng một phần hoặc thiếu một ý cần có; 2 sai một ý chính (số, kỳ, đối
tượng, bộ lọc) hoặc có khẳng định không có căn cứ; 1 sai hẳn, lạc đề, hoặc trả lời khi lẽ ra phải hỏi lại / từ chối và
ngược lại.</li>
<li>Nếu dưới 5, đánh dấu loại lỗi (có thể nhiều loại). Ghi chú nếu cần.</li>
<li>Nhãn tự lưu trong trình duyệt. Xong thì bấm <b>Xuất nhãn</b> và gửi file JSON.</li>
</ol></div>
<div id="list"></div>
</main>
<script>
const D = __DATA__;
const KEY = "lvda-label-" + D.packet;
let S = JSON.parse(localStorage.getItem(KEY) || "{}");
let cur = 0;
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
function tbl(t){ if(!t) return '<span class="muted">(không có)</span>';
  let h = "<table><tr>" + t.columns.map(c => "<th>"+esc(c)+"</th>").join("") + "</tr>";
  for (const r of t.rows) h += "<tr>" + r.map(v => "<td>"+esc(v)+"</td>").join("") + "</tr>";
  if (t.total > t.rows.length) h += `<tr><td colspan="${t.columns.length}" class="muted">… ${t.total} dòng</td></tr>`;
  return h + "</table>"; }
function save(){ localStorage.setItem(KEY, JSON.stringify(S)); progress(); }
function progress(){ const n = D.items.filter(it => (S[it.id]||{}).score).length;
  document.getElementById("progress").textContent = `${n}/${D.items.length} đã chấm`; }
function render(){
  const L = document.getElementById("list"); L.innerHTML = "";
  D.items.forEach((it, i) => {
    const st = S[it.id] || {}; const sec = document.createElement("section");
    sec.id = it.id; if (st.score) sec.className = "done";
    sec.innerHTML = `<h2>${it.id}. Cách xử lý đúng: ${esc(D.expect[it.expect] || it.expect)}</h2>
      ${it.history ? `<details><summary>Các lượt trước</summary><div class="hist">${esc(it.history)}</div></details>` : ""}
      <p class="q">${esc(it.q)}</p>
      <p><b>Câu trả lời mẫu:</b></p><div class="ref">${esc(it.reference) || '<span class="muted">(không có, dùng bảng kết quả đúng)</span>'}
      ${it.required.length ? `<br><span class="muted">Phải có: ${esc(it.required.join("; "))}</span>` : ""}</div>
      ${it.evidence ? `<p><b>Bảng kết quả đúng:</b></p>${tbl(it.evidence)}` : ""}
      <p><b>Câu trả lời của hệ thống:</b></p><div class="ans">${esc(it.answer)}</div>
      ${it.system_table ? `<details><summary>Bảng hệ thống trả cho người dùng</summary>${tbl(it.system_table)}</details>` : ""}
      <div class="row">${[1,2,3,4,5].map(v => `<button class="sc${st.score===v?" on":""}" data-v="${v}">${v}</button>`).join("")}</div>
      <div class="row">${D.tags.map(([k, l]) => `<button class="tag${(st.errors||[]).includes(k)?" on":""}" data-k="${k}">${esc(l)}</button>`).join("")}</div>
      <textarea rows="1" placeholder="Ghi chú (không bắt buộc)">${esc(st.note||"")}</textarea>`;
    sec.addEventListener("click", () => { cur = i; });
    sec.querySelectorAll(".sc").forEach(b => b.onclick = () => { setScore(it.id, +b.dataset.v); });
    sec.querySelectorAll(".tag").forEach(b => b.onclick = () => { const s = S[it.id] = S[it.id] || {};
      s.errors = s.errors || []; const k = b.dataset.k; s.errors = s.errors.includes(k) ? s.errors.filter(x => x !== k) : [...s.errors, k];
      b.classList.toggle("on"); save(); });
    sec.querySelector("textarea").oninput = e => { (S[it.id] = S[it.id] || {}).note = e.target.value; save(); };
    L.appendChild(sec); });
  progress(); }
function setScore(id, v){ (S[id] = S[id] || {}).score = v; save();
  const sec = document.getElementById(id); sec.className = "done";
  sec.querySelectorAll(".sc").forEach(b => b.classList.toggle("on", +b.dataset.v === v)); }
document.addEventListener("keydown", e => { if (e.target.tagName === "TEXTAREA") return;
  if ("12345".includes(e.key) && e.key) { const it = D.items[cur]; setScore(it.id, +e.key);
    if (cur + 1 < D.items.length) { cur++; document.getElementById(D.items[cur].id).scrollIntoView({behavior:"smooth", block:"start"}); } } });
document.getElementById("export").onclick = () => {
  const labels = D.items.map(it => ({sheet_id: it.id, label: (S[it.id]||{}).score || null, errors: (S[it.id]||{}).errors || [],
    note: (S[it.id]||{}).note || ""}));
  const blob = new Blob([JSON.stringify({packet: D.packet, exported_at: new Date().toISOString(), labels}, null, 1)], {type: "application/json"});
  const a = document.createElement("a"); a.href = URL.createObjectURL(blob); a.download = `lvda-labels-${D.packet}.json`; a.click(); };
render();
</script></body></html>
"""
