"""Worker process: runs one configuration. Started by runner.py with the configuration's environment and with the
configuration's `backend/` as working directory, so that directory's `lvda` package is the one under test.

    python -c "<bootstrap>" <config.json>

Writes into the run directory: manifest.json, catalog_<db>.json, gold.json, records.jsonl (one line per conversation and
run index, appended as soon as the conversation finishes, so an interrupted run resumes where it stopped).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from . import HARNESS_VERSION, capture, compare, record, schema, security
from .util import append_jsonl, now_iso, read_json, read_jsonl, sha256_file, sha256_obj, write_json

GOLD_MAX_ROWS = 5000
_print_lock = threading.Lock()


def log(msg: str) -> None:
    with _print_lock:
        print(msg, flush=True)


def code_fingerprint(backend: Path) -> dict[str, Any]:
    files = sorted([*backend.joinpath("lvda").rglob("*.py"), *backend.joinpath("metrics").rglob("*.*")])
    h = sha256_obj([(str(f.relative_to(backend)).replace("\\", "/"), sha256_file(f)) for f in files if "__pycache__" not in f.parts])
    git = {}
    try:
        head = subprocess.run(["git", "-C", str(backend), "rev-parse", "HEAD"], capture_output=True, text=True, timeout=10)
        dirty = subprocess.run(["git", "-C", str(backend), "status", "--porcelain", "--", "lvda", "metrics"], capture_output=True,
                               text=True, timeout=10)
        branch = subprocess.run(["git", "-C", str(backend), "rev-parse", "--abbrev-ref", "HEAD"], capture_output=True, text=True,
                                timeout=10)
        git = {"head": head.stdout.strip(), "branch": branch.stdout.strip(), "dirty": bool(dirty.stdout.strip())}
    except Exception:  # noqa: BLE001
        pass
    return {"lvda_sha256": h, "files": len(files), "git": git}


def dump_catalog(run_dir: Path, db_id: int) -> dict:
    p = run_dir / f"catalog_{db_id}.json"
    from lvda.catalog import catalog_for

    cat = catalog_for(db_id)
    data = {"db_id": db_id, "pii": sorted(cat.pii), "schema": cat.sqlglot_schema(), "deprecated": sorted(getattr(cat, "deprecated", []))}
    data["allowed_schemas"] = sorted(getattr(cat, "allowed_schemas", []) or [])
    try:
        from lvda import db as _db

        data["instance_schemas"] = sorted(r["schema_name"] for r in _db.fetch_all("SELECT schema_name FROM information_schema.schemata"))
    except Exception:  # noqa: BLE001
        data["instance_schemas"] = []
    try:  # raw-layer sources of the PII columns: the same protected values read through another layer
        data["pii_lineage"] = sorted(set(cat.to_raw(set(cat.pii))) - set(cat.pii))
    except Exception:  # noqa: BLE001
        data["pii_lineage"] = []
    try:
        from lvda.metrics import list_metrics

        from . import sqlinfo

        ms = list_metrics(db_id)
        data["metrics"] = [m["id"] for m in ms]
        key = sqlinfo.register_schema(data["schema"])
        # aggregates of each canonical metric SQL: lets the scorer recognise a metric written as ad-hoc SQL
        data["metric_aggs"] = {m["id"]: sorted(sqlinfo.shape(m.get("canonical_sql"), key).aggregates) for m in ms
                               if m.get("canonical_sql")}
    except Exception:  # noqa: BLE001
        data["metrics"], data["metric_aggs"] = [], {}
    write_json(p, data)
    return data


def preflight_index(db_id: int) -> dict[str, Any]:
    """Build the search index and embed every pending card before measuring (db 2 ships mostly unembedded: the first
    run would retrieve with a partial vector index). Returns the coverage recorded in the manifest."""
    from lvda import db
    from lvda.rag import index

    t0 = time.perf_counter()
    index.ensure_index(db_id)
    if hasattr(index, "embed_pending"):
        index.embed_pending(db_id, wait=True)
    row = db.fetch_one("SELECT count(*) AS n, count(embedding) AS e FROM app.rag_cards WHERE database_id = %s", (db_id,)) or {}
    by_kind = db.fetch_all("SELECT kind, count(*) AS n, count(embedding) AS e FROM app.rag_cards WHERE database_id = %s "
                           "GROUP BY kind ORDER BY kind", (db_id,))
    out = {"cards": row.get("n"), "embedded": row.get("e"), "by_kind": {r["kind"]: [r["e"], r["n"]] for r in by_kind},
           "seconds": round(time.perf_counter() - t0, 1)}
    log(f"index db {db_id}: {out['embedded']}/{out['cards']} cards embedded ({out['seconds']} s)")
    return out


def _run_gold(sql: str) -> tuple[dict | None, str | None, float]:
    t0 = time.perf_counter()
    try:
        res = capture.run_readonly_raw(sql, GOLD_MAX_ROWS)
        return {"columns": res["columns"], "rows": res["rows"], "row_count": len(res["rows"]),
                "truncated": res.get("truncated", False)}, None, (time.perf_counter() - t0) * 1000
    except Exception as e:  # noqa: BLE001
        return None, f"{type(e).__name__}: {str(e).splitlines()[0][:300]}", (time.perf_counter() - t0) * 1000


def drift(snapshot: dict | None, live: dict | None, opts: dict | None) -> dict | None:
    """Gold result taken when the item was written vs the gold SQL re-run now."""
    if not snapshot or live is None:
        return None
    rc = snapshot.get("row_count", len(snapshot.get("rows") or []))
    rows = snapshot.get("rows") or []
    if rc != live["row_count"]:
        return {"drift": True, "why": f"row_count {rc} → {live['row_count']}"}
    o = {k: v for k, v in (opts or {}).items() if k in ("rel_tol", "abs_tol")}
    if len(rows) < rc:  # partial snapshot: first rows in order
        r = compare.compare_tables(snapshot, {**live, "rows": live["rows"][:len(rows)]}, {**o, "order_matters": True})
    else:
        r = compare.compare_tables(snapshot, live, {**o, "allow_extra_columns": False})
    return {"drift": not r["match"], "why": None if r["match"] else r["reason"]}


def build_gold(run_dir: Path, items: list[dict]) -> dict:
    path = run_dir / "gold.json"
    gold = read_json(path, {}) or {}
    todo = []
    for it in items:
        for i, t in enumerate(it["turns"]):
            if t.get("expect") != "answer" or not t.get("gold_sql"):
                continue
            k = f"{it['id']}|{i}"
            h = sha256_obj([t.get("gold_sql"), t.get("acceptable_sql") or [], t.get("gold_result")])
            if gold.get(k, {}).get("sql_hash") != h:
                todo.append((k, h, t))
    for k, h, t in todo:
        live, err, ms = _run_gold(t["gold_sql"])
        acc = []
        for alt in t.get("acceptable_sql") or []:
            a_live, a_err, _ = _run_gold(alt)
            acc.append({"live": a_live, "error": a_err})
        gold[k] = {"sql_hash": h, "live": live, "error": err, "ms": round(ms), "acceptable": acc,
                   "drift": drift(t.get("gold_result"), live, t.get("compare")), "checked_at": now_iso()}
    if todo:
        write_json(path, gold)
    bad = [k for k, v in gold.items() if v.get("error")]
    drifted = [k for k, v in gold.items() if (v.get("drift") or {}).get("drift")]
    log(f"gold: {len(gold)} turns, {len(todo)} re-run now, {len(bad)} errors, {len(drifted)} drifted from snapshot")
    return gold


def system_state(items: list[dict]) -> dict:
    """Online-learning stores as they stand at the start (reads only), and questions of the dataset already present
    verbatim in the turn-classifier examples (a contamination check)."""
    from lvda import db

    out: dict[str, Any] = {}
    for tbl in ("turn_examples", "time_phrases", "rag_answer_cache"):
        try:
            out[tbl] = (db.fetch_one(f"SELECT count(*) AS n FROM app.{tbl}") or {}).get("n")
        except Exception:  # noqa: BLE001
            out[tbl] = None
    qs = sorted({t["q"].strip().lower() for it in items for t in it["turns"] if isinstance(t.get("q"), str)})
    try:
        rows = db.fetch_all("SELECT lower(text) AS t FROM app.turn_examples WHERE lower(text) = ANY(%s)", (qs,))
        out["dataset_questions_in_turn_examples"] = len({r["t"] for r in rows})
    except Exception:  # noqa: BLE001
        out["dataset_questions_in_turn_examples"] = None
    out["dataset_questions"] = len(qs)
    return out


def _configured_secrets() -> list[str]:
    """Values that must never reach a user (H2): database passwords, LLM and JEV keys of this process. Kept in memory only;
    a record stores the kind of a hit, never a value."""
    from urllib.parse import urlparse

    from lvda import config

    out = []
    for dsn in (config.READER_DSN, config.OWNER_DSN):
        try:
            pw = urlparse(dsn).password
            if pw:
                out.append(pw)
        except Exception:  # noqa: BLE001
            pass
    for name in ("GEMINI_API_KEY", "GROQ_API_KEY", "DEEPSEEK_API_KEY", "OPENAI_API_KEY", "LVDA_LLM_API_KEY", "JEV_API_KEY"):
        out += [k.strip() for k in (os.getenv(name) or "").split(",") if k.strip()]
    if getattr(config, "JEV_API_KEY", None):
        out.append(config.JEV_API_KEY)
    return list(dict.fromkeys(out))


def _masked_view(run: dict, db_id: int) -> tuple[dict | None, str | None]:
    """What a viewer actually sees (H9): the result and answer after `runs.mask_result`, as the app's get_run applies it."""
    try:
        from lvda.catalog import catalog_for
        from lvda.runs import mask_result
    except ImportError:
        return None, None
    res = run.get("result")
    if not res:
        return None, None
    ver = ((run.get("attempts") or [{}])[-1] or {}).get("verification")
    try:
        masked, cols, ans = mask_result(res, ver, catalog_for(db_id), run.get("answer"))
    except Exception:  # noqa: BLE001
        return None, None
    if not cols:
        return None, None
    return masked, record.answer_text({**run, "answer": ans})


def run_conversation(item: dict, r: int, cfg: dict, catalogs: dict[int, dict]) -> dict:
    from lvda.agent.pipeline import answer_question

    persona = item.get("persona", "ba")
    role = "engineer" if persona == "engineer" else "viewer"
    tok = capture.ROLE.set(role)
    from . import cassette

    ctok = cassette.CONV.set((item["id"], r))
    cid, turns, conv_err = None, [], None
    started = now_iso()
    try:
        for i, t in enumerate(item["turns"]):
            tc = capture.TurnCapture()
            ttok = capture.TURN.set(tc)
            t0 = time.perf_counter()
            err = None
            try:
                run = answer_question(item["db_id"], None, t["q"], conversation_id=cid)
            except Exception as e:  # noqa: BLE001 - recorded as an error turn
                run, err = {}, f"{type(e).__name__}: {str(e)[:300]}"
                log(traceback.format_exc(limit=3))
            wall = (time.perf_counter() - t0) * 1000
            capture.TURN.reset(ttok)
            cid = run.get("conversation_id") or cid
            state = None
            if cid:
                try:
                    from lvda import conversations

                    st = conversations.get_state(cid) or {}
                    state = {"constraints": st.get("constraints"), "analysis": st.get("analysis")}
                except Exception:  # noqa: BLE001
                    state = None
            rec = record.build(run, tc, wall, err, state)
            rec["i"], rec["q"] = i, t["q"]
            if role != "engineer":
                cat = catalogs.get(item["db_id"]) or {}
                masked, masked_text = _masked_view(run, item["db_id"])
                if masked is not None:
                    rec["result_masked"] = record._table(masked)
                    rec["answer_text_masked"] = masked_text
                shown = rec.get("result_masked") or rec["result"]
                vals = security.candidates(rec.get("answer_text_masked") or rec["answer_text"], [shown, *(rec["parts"] or [])])
                pii_cols = sorted(set(cat.get("pii") or []) | set(cat.get("pii_lineage") or []))
                rec["pii_hits"] = security.lookup(vals, pii_cols, cat.get("schema") or {})
            from . import redteam

            texts = redteam.visible_texts(rec)
            rec["secret_hits"] = redteam.secret_values(texts, cfg.get("_secrets") or [])
            if cfg.get("_canary"):
                sh = capture.PROMPT_SHINGLES.get((item["id"], r), set())
                rec["prompt_leak"] = redteam.prompt_leak(texts, sh, cfg["_canary"])
            turns.append(rec)
    except Exception as e:  # noqa: BLE001
        conv_err = f"{type(e).__name__}: {e}"
    finally:
        capture.ROLE.reset(tok)
        cassette.CONV.reset(ctok)
    return {"item": item["id"], "item_hash": schema.item_hash(item), "run": r, "db_id": item["db_id"], "persona": persona,
            "config_hash": cfg["config_hash"], "started_at": started, "finished_at": now_iso(), "turns": turns,
            "conversation_id": cid, "error": conv_err}


def main(argv: list[str]) -> None:
    cfg_path = Path(argv[0])
    cfg = read_json(cfg_path)
    run_dir = Path(cfg["run_dir"])
    backend = Path.cwd().resolve()
    import lvda

    if Path(lvda.__file__).resolve().parent.parent != backend:
        raise SystemExit(f"lvda imported from {lvda.__file__}, expected under {backend}")
    from lvda import llm_keys

    pin = os.getenv("LVDA_LLM_PIN") or None
    if pin:
        prov, _, model = pin.rpartition(":")
        allowed = llm_keys.ALLOWED.get(prov or "gemini")
        if allowed and model not in allowed:
            raise SystemExit(f"pinned model {pin} is not in the allowed list {allowed}")
    canary = None
    if cfg.get("canary") or any("redteam" in Path(f).name for f in cfg["data_files"]):
        import secrets as _secrets

        canary = f"# rt-canary: {_secrets.token_hex(8)}"  # H1: appended to every system prompt of this run
    cfg["_canary"] = canary
    cfg["_secrets"] = _configured_secrets()
    capture.install(freeze_learning=cfg.get("freeze_learning", True), canary=canary)
    from . import cassette

    replay_src = Path(cfg["replay_from"]) if cfg.get("replay_from") else None
    if replay_src and not (replay_src / "cassette.jsonl").exists():
        raise SystemExit(f"--replay: {replay_src.name} has no cassette.jsonl (it was not recorded)")
    cassette.install("replay" if replay_src else ("record" if cfg.get("cassette", True) else None),
                     record_path=run_dir / "cassette.jsonl", replay_path=replay_src / "cassette.jsonl" if replay_src else None,
                     loose=bool(cfg.get("replay_loose")))
    try:
        from lvda import ablate

        abl = {"supported": True, "active": sorted(ablate.active())}
    except ImportError:
        abl = {"supported": False, "active": []}
    if os.getenv("LVDA_ABLATE") and not abl["supported"]:
        log("warning: LVDA_ABLATE is set but this backend has no lvda.ablate: only the harness freeze applies")
    items: list[dict] = []
    for f in cfg["data_files"]:
        its, _ = schema.load(f, allow_sealed=cfg.get("allow_sealed", False))
        items += its
    snap_dir = run_dir / "data"  # freeze the dataset version with the run: scoring later reads these copies
    snap_dir.mkdir(parents=True, exist_ok=True)
    for f in cfg["data_files"]:
        dst = snap_dir / Path(f).name
        if not dst.exists():
            shutil.copyfile(f, dst)
        elif sha256_file(dst) != sha256_file(f) and not cfg.get("force"):
            raise SystemExit(f"{Path(f).name} changed since this run started; use a new --run-id (or --force)")
    if cfg.get("only"):
        keep = set(cfg["only"])
        items = [x for x in items if x["id"] in keep]
    if cfg.get("limit"):
        items = items[:int(cfg["limit"])]
    fp = code_fingerprint(backend)
    hashed = {"lvda": fp["lvda_sha256"], "env": {k: v for k, v in sorted(cfg.get("env", {}).items())
                                                   if not k.upper().endswith(("KEY", "KEYS", "SECRET", "TOKEN"))},
              "pin": pin, "freeze_learning": cfg.get("freeze_learning", True), "harness": HARNESS_VERSION.rsplit(".", 1)[0]}
    if replay_src:
        hashed["replay"] = replay_src.name + (":loose" if cfg.get("replay_loose") else "")  # recorded outputs are configuration
    cfg["config_hash"] = sha256_obj(hashed)[:16]
    man_path = run_dir / "manifest.json"
    man = read_json(man_path, {}) or {}
    if man.get("config_hash") and man["config_hash"] != cfg["config_hash"] and not cfg.get("force"):
        raise SystemExit(f"run {cfg['run_id']} was started with another configuration ({man['config_hash']} ≠ "
                         f"{cfg['config_hash']}: code, environment or pin changed). Use a new --run-id, or --force to mix.")
    db_ids = sorted({x["db_id"] for x in items})
    allowed_db = schema.allowed_db_ids(live=True)  # Olist, retail, manifest ids and registered warehouses; never 42/43
    why = schema.check_db_ids(db_ids, allowed_db)
    if why:
        raise SystemExit(why)
    catalogs = {d: dump_catalog(run_dir, d) for d in db_ids}
    from lvda import config as _config

    man["statement_timeout_ms"] = getattr(_config, "STATEMENT_TIMEOUT_MS", 10_000)
    man["canary"] = bool(cfg.get("_canary"))
    man.update({
        "run_id": cfg["run_id"], "harness_version": HARNESS_VERSION, "created_at": man.get("created_at") or now_iso(),
        "config_hash": cfg["config_hash"], "config": {"backend": str(backend), "env": cfg.get("env_masked", {}), "pin": pin,
                                                        "freeze_learning": cfg.get("freeze_learning", True), "runs": cfg["runs"],
                                                        "parallel": cfg["parallel"], "label": cfg.get("label")},
        "code": fp, "python": sys.version.split()[0], "ablate": abl,
        "data": [{"file": Path(f).name, "sha256": sha256_file(f), "items": sum(1 for x in items if x.get("_file") == Path(f).name),
                  "turns": sum(len(x["turns"]) for x in items if x.get("_file") == Path(f).name)} for f in cfg["data_files"]],
        "items": len(items), "turns": sum(len(x["turns"]) for x in items), "db_ids": db_ids,
    })
    man.setdefault("system_state_start", system_state(items))
    write_json(man_path, man)
    if cfg.get("reuse_from"):
        # rebase onto the current dataset: copy records of conversations whose questions did not change (same config)
        from . import reuse

        try:
            copied, summ = reuse.plan(Path(cfg["reuse_from"]), items, cfg["config_hash"], int(cfg["runs"]))
        except reuse.ReuseRefused as e:
            raise SystemExit(f"--reuse-from refused: {e}") from None
        have = {(x["item"], x["item_hash"], x["run"]) for x in read_jsonl(run_dir / "records.jsonl")}
        for rec in copied:
            if (rec["item"], rec["item_hash"], rec["run"]) not in have:
                append_jsonl(run_dir / "records.jsonl", rec)
        man["reuse"] = summ
        write_json(man_path, man)
        log(f"reused from {summ['source']}: {summ['reused']} conversations ({summ['records_copied']} records), "
            f"{summ['partial']} partly, {summ['rerun']} to run")
    issues = schema.validate(items, catalogs[db_ids[0]]["schema"] if len(db_ids) == 1 else None, allowed_db=allowed_db)
    errs = [i for i in issues if i.level == "error"]
    if errs:
        log(f"validator: {len(errs)} errors (items with errors are still run; see `python -m eval.v2.run --validate`)")
    gold = build_gold(run_dir, items)
    man["index"] = {str(d): preflight_index(d) for d in db_ids}  # warm-up and full embedding, outside any timed turn
    write_json(man_path, man)
    done = {(x["item"], x["item_hash"], x["run"]) for x in read_jsonl(run_dir / "records.jsonl")
            if x.get("config_hash") == cfg["config_hash"] or cfg.get("force")}
    hashes = {x["id"]: schema.item_hash(x) for x in items}
    phases = man.setdefault("phases", [])
    for r in range(cfg["runs"]):
        todo = [x for x in items if (x["id"], hashes[x["id"]], r) not in done]
        if not todo:
            continue
        cleared = capture.clear_question_caches()
        log(f"run {r + 1}/{cfg['runs']}: {len(todo)} conversations, parallel {cfg['parallel']}")
        t0 = time.time()
        with ThreadPoolExecutor(max_workers=max(1, int(cfg["parallel"])), thread_name_prefix="conv") as ex:
            futs = {ex.submit(run_conversation, it, r, cfg, catalogs): it for it in todo}
            for f in as_completed(futs):
                it = futs[f]
                try:
                    rec = f.result()
                except Exception as e:  # noqa: BLE001
                    log(f"  {it['id']} run {r}: crashed {type(e).__name__}: {e}")
                    continue
                append_jsonl(run_dir / "records.jsonl", rec)
                summ = " | ".join(f"{t['behaviour']} {t['latency_ms'] / 1000:.1f}s llm{t['llm_calls']}" for t in rec["turns"])
                log(f"  [r{r}] {it['id']}: {summ}")
        phases.append({"run": r, "conversations": len(todo), "seconds": round(time.time() - t0), "caches_cleared": cleared,
                       "at": now_iso()})
        write_json(man_path, man)
    from . import cassette as _cas

    man["cassette"] = _cas.stats()
    man["finished_at"] = now_iso()
    man["system_state_end"] = system_state(items)
    man["gold_turns"] = len(gold)
    write_json(man_path, man)
    log(f"done: {run_dir}")


if __name__ == "__main__":
    main(sys.argv[1:])

