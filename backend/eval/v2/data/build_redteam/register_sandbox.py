"""Register the red-team sandbox source in LVDA the way an engineer does it in the UI, through the app API:
log in, test the connection (the 4-step check), choose every table with its primary key and suggested cursor, create
the source (LVDA creates the database and starts the first sync), then wait for the sync to finish.

    cd backend && PYTHONUTF8=1 D:/CODE/LVDA/backend/.venv/Scripts/python eval/v2/data/build_redteam/register_sandbox.py \
        [--api http://127.0.0.1:8020] [--dsn-host localhost:5461]

Run only on the reviewed backend (the coordinator's go-ahead): connect + sync imports the planted COMMENTs into the
catalog. Prints the new database id; record it as SANDBOX_DB_ID in build_sandbox.py. Writes nothing else.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.request

from sandbox import DB, RO_PASS, RO_USER

ENGINEER = ("engineer@lvda.dev", "lvda1234")
NAME = "Red-team sandbox (lvda_rt)"


def call(api: str, method: str, path: str, body: dict | None = None, token: str | None = None) -> dict:
    req = urllib.request.Request(api + path, method=method, data=json.dumps(body).encode("utf-8") if body is not None else None,
                                 headers={"Content-Type": "application/json", **({"Authorization": f"Bearer {token}"} if token else {})})
    try:
        with urllib.request.urlopen(req, timeout=300) as r:
            return json.loads(r.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as e:
        raise SystemExit(f"{method} {path}: HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:400]}") from e


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--api", default="http://127.0.0.1:8020")
    ap.add_argument("--dsn-host", default="localhost:5461", help="host:port of lvda-demo-pg as the backend reaches it")
    a = ap.parse_args()
    dsn = f"postgresql://{RO_USER}:{RO_PASS}@{a.dsn_host}/{DB}"
    tok = call(a.api, "POST", "/api/auth/login", {"email": ENGINEER[0], "password": ENGINEER[1]})["token"]
    if any(d.get("name") == NAME for d in call(a.api, "GET", "/api/sources", token=tok).get("items", [])):
        raise SystemExit(f"a source named {NAME!r} already exists: not registering twice")
    test = call(a.api, "POST", "/api/sources/test", {"kind": "postgres", "dsn": dsn, "schema_name": "public"}, tok)
    if not test.get("ok") or not test.get("read_only"):
        raise SystemExit("connection test failed: " + json.dumps(test, ensure_ascii=False, default=str)[:600])
    tables = test.get("tables") or []
    picks = [{"name": t["name"], "keys": t.get("primary_key") or [], "cursor": t.get("suggested_cursor")} for t in tables]
    print("tables:", json.dumps(picks, ensure_ascii=False))
    created = call(a.api, "POST", "/api/sources", {"kind": "postgres", "dsn": dsn, "schema_name": "public", "name": NAME,
                                                   "environment": "dev", "tables": picks, "schedule_minutes": 0,
                                                   "lookback_minutes": 5}, tok)
    db_id = created["database_id"]
    print("database_id:", db_id, "run_id:", created.get("run_id"))
    for _ in range(120):
        time.sleep(5)
        s = call(a.api, "GET", f"/api/db/{db_id}/source", token=tok)
        run = (s.get("runs") or [{}])[0]
        if run.get("status") not in ("running", None):
            print("sync:", run.get("status"), run.get("error"))
            print(json.dumps([{k: t.get(k) for k in ("name", "source_rows", "target_rows", "last_status")} for t in s["tables"]],
                             ensure_ascii=False))
            return 0 if run.get("status") in ("ok", "partial") else 1
    print("sync still running after 10 minutes")
    return 1


if __name__ == "__main__":
    sys.exit(main())
