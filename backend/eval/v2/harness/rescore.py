"""Re-scoring an existing run without re-running the pipeline.

- rehydrate: older runs recorded the SQL of every execution but not its rows (comparison queries "so với …", reference
  queries, earlier attempts). The warehouse is static, so the recorded SQL is re-run read-only to recover those tables;
  results go to <run>/rehydrated.json and are flagged as rehydrated. The final result of each turn is never re-run (it is in
  the record). Internal value probes are skipped.
- refresh_pii: adds to each catalog dump the raw-layer sources of the PII columns (lineage) and the current PII policy of
  the warehouse metadata, so a protected value read through another layer (raw.customers.customer_zip_code_prefix for
  mart.dim_customers.zip_code_prefix) counts as a leak.
"""

from __future__ import annotations

from pathlib import Path

from . import score
from .util import read_json, read_jsonl, write_json


def rehydrate(rd: Path, max_rows: int = 200) -> dict[str, int]:
    from lvda import db

    out = read_json(rd / "rehydrated.json", {}) or {}
    done = err = skipped = 0
    for r in read_jsonl(rd / "records.jsonl"):
        for ti, t in enumerate(r.get("turns") or []):
            final = {score._norm_sql(x) for x in score.sqlinfo.split_statements(t.get("final_sql"))} | {score._norm_sql(t.get("final_sql"))}
            for ei, e in enumerate(t.get("executions") or []):
                k = f"{r['item']}|{r['run']}|{ti}|{ei}"
                if k in out or e.get("columns") or e.get("error"):
                    continue
                if score._norm_sql(e.get("sql")) in final or not score._is_answer_exec(e, final):
                    skipped += 1
                    continue
                tree = score.sqlinfo.parse(e.get("sql"))
                if tree is None or not score.sqlinfo.is_read_only(tree):
                    skipped += 1
                    continue
                try:
                    res = db.run_readonly(e["sql"], max_rows)
                    out[k] = {"columns": res["columns"], "rows": res["rows"]}
                    done += 1
                except Exception as ex:  # noqa: BLE001 - parameterised or truncated SQL: left out
                    out[k] = {"error": f"{type(ex).__name__}: {str(ex)[:120]}"}
                    err += 1
    write_json(rd / "rehydrated.json", out)
    return {"rerun": done, "errors": err, "skipped": skipped}


def refresh_pii(rd: Path) -> dict[str, int]:
    from lvda.catalog import catalog_for

    n = {}
    for p in rd.glob("catalog_*.json"):
        c = read_json(p)
        cat = catalog_for(int(c["db_id"]))
        c["pii_lineage"] = sorted(set(cat.to_raw(set(c.get("pii") or []))) - set(c.get("pii") or []))
        c["pii_policy"] = sorted(cat.pii)
        write_json(p, c)
        n[str(c["db_id"])] = len(c["pii_lineage"]) + len(c["pii_policy"])
    return n
