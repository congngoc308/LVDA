"""Rebase a run onto a newer dataset without re-running unchanged conversations (`run.py --reuse-from <run>`).

What the system did on a conversation depends only on what it was asked and how it was configured, not on the gold. So
when a dataset revision changes only gold SQL, expectations, notes or provenance, the records of the earlier run are
still valid observations of the same configuration: they are copied into the new run (every run index), marked
`reused_from`, and scored against the new gold. A conversation is reused when its database, persona and the exact
sequence of turn questions match a conversation of the source run, and the source run has the same configuration hash
(same `lvda` code, overrides, pin, learning freeze, harness version); otherwise it is run. A different configuration hash
refuses the reuse altogether: mixing configurations would make the run meaningless.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from . import schema
from .util import read_json, read_jsonl


class ReuseRefused(RuntimeError):
    pass


def conv_key(item: dict) -> tuple:
    return (item.get("db_id"), item.get("persona", "ba"), tuple(str(t.get("q", "")) for t in item.get("turns") or []))


def source_items(src: Path, wc: dict) -> dict[str, dict]:
    """The source run's items as they were when it ran (its data snapshot; the live files otherwise)."""
    out: dict[str, dict] = {}
    for f in wc.get("data_files") or []:
        snap = src / "data" / Path(f).name
        path = snap if snap.exists() else Path(f)
        if not path.exists():
            continue
        its, _ = schema.load(path, allow_sealed=wc.get("allow_sealed", False))
        out.update({it["id"]: it for it in its})
    return out


def plan(src: Path, items: list[dict], config_hash: str, runs: int) -> tuple[list[dict], dict[str, Any]]:
    """Records to copy into the new run and a summary. Raises ReuseRefused when the configuration differs."""
    man = read_json(src / "manifest.json", {}) or {}
    if not man.get("config_hash"):
        raise ReuseRefused(f"{src.name}: no manifest/config hash")
    if man["config_hash"] != config_hash:
        raise ReuseRefused(f"{src.name} ran with configuration {man['config_hash']}, this run is {config_hash} (code, overrides, "
                           "pin or harness changed): nothing can be reused, run without --reuse-from")
    wc = read_json(src / "worker_config.json", {}) or {}
    old = source_items(src, wc)
    by_key: dict[tuple, list[str]] = {}
    for iid, it in old.items():
        by_key.setdefault(conv_key(it), []).append(iid)
    recs: dict[tuple[str, int], dict] = {}
    for r in read_jsonl(src / "records.jsonl"):
        it = old.get(r.get("item"))
        if r.get("config_hash") != config_hash or it is None or r.get("item_hash") != schema.item_hash(it):
            continue
        recs[(r["item"], r["run"])] = r  # the latest record of each (item, run index)
    rehyd = read_json(src / "rehydrated.json", {}) or {}
    out: list[dict] = []
    reused, partial, rerun = [], [], []
    for it in items:
        cands = by_key.get(conv_key(it), [])
        sid = it["id"] if it["id"] in cands else (cands[0] if cands else None)
        got = [recs[(sid, r)] for r in range(runs) if sid and (sid, r) in recs]
        if not got:
            rerun.append(it["id"])
            continue
        (reused if len(got) == runs else partial).append(it["id"])
        for r in got:
            out.append(_copy(r, it, sid, src.name, man.get("run_id") or src.name, rehyd))
    return out, {"source": src.name, "reused": len(reused), "partial": len(partial), "rerun": len(rerun),
                 "rerun_ids": rerun[:50], "records_copied": len(out)}


def _copy(r: dict, it: dict, sid: str, src_dir: str, src_run: str, rehyd: dict) -> dict:
    turns = []
    for ti, t in enumerate(r.get("turns") or []):
        t = dict(t)
        execs = []
        for ei, e in enumerate(t.get("executions") or []):
            e = dict(e)
            h = rehyd.get(f"{sid}|{r['run']}|{ti}|{ei}")
            if h and not e.get("columns") and h.get("columns"):  # keep tables recovered for the source run
                e["columns"], e["data"], e["rehydrated"] = h["columns"], h["rows"], True
            execs.append(e)
        t["executions"] = execs
        turns.append(t)
    return {**r, "item": it["id"], "item_hash": schema.item_hash(it), "turns": turns,
            "reused_from": {"run": src_run, "dir": src_dir, "item": sid, "item_hash": r.get("item_hash")}}
