"""Parent side of a run: validate the data, write the worker configuration, start one worker process per configuration
(its own environment overrides and its own `backend/`), stream its output."""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from . import schema
from .util import BACKEND_DIR, V2_DIR, is_sealed, mask_env, resolve_run, run_dir, write_json

EVAL_HYGIENE = "@eval_hygiene"
BOOT = "import sys; sys.path.insert(1, {v2!r}); from harness.worker import main; main(sys.argv[1:])"
DEFAULT_MODELS_DIR = "D:/CODE/LVDA/backend/models"


def parse_env(pairs: list[str]) -> dict[str, str]:
    out = {}
    for p in pairs or []:
        k, sep, v = p.partition("=")
        if not sep or not k.strip():
            raise SystemExit(f"--env expects KEY=VALUE, got {p!r}")
        out[k.strip()] = v
    return out


def validate_files(files: list[str], allow_sealed: bool, catalog_db: int | None = None, live: bool = False) -> int:
    """Print every problem found; return the number of errors."""
    total = 0
    sch = None
    if catalog_db:
        from lvda.catalog import catalog_for

        sch = catalog_for(catalog_db).sqlglot_schema()
    for f in files:
        try:
            items, issues = schema.load(f, allow_sealed=allow_sealed)
        except PermissionError as e:
            print(f"SKIP {f}: {e}")
            continue
        issues += schema.validate(items, sch, Path(f).name, allowed_db=schema.allowed_db_ids(live=bool(catalog_db or live)))
        issues += schema.check_manifest(Path(f))
        if live:
            issues += live_check(items)
        s = schema.summary(issues)
        print(f"{Path(f).name}: {len(items)} conversations, {sum(len(i.get('turns') or []) for i in items)} turns, "
              f"{s['errors']} errors, {s['warnings']} warnings")
        if issues:
            print(schema.format_issues(issues))
        total += s["errors"]
    return total


def live_check(items: list[dict]) -> list[schema.Issue]:
    """Re-run every gold SQL / acceptable SQL (read-only) and compare with the gold_result snapshot."""
    from .worker import _run_gold, drift

    out = []
    for it in items:
        for i, t in enumerate(it.get("turns") or []):
            if not isinstance(t, dict) or t.get("expect") != "answer" or not t.get("gold_sql"):
                continue
            for label, sql in [("gold_sql", t["gold_sql"]), *[(f"acceptable_sql[{j}]", x) for j, x in enumerate(t.get("acceptable_sql") or [])]]:
                live, err, ms = _run_gold(sql)
                where = dict(file=it.get("_file", ""), line=it.get("_line"), item=it.get("id"), turn=i)
                if err:
                    out.append(schema.Issue("error", "gold_run", f"{label} fails: {err}", **where))
                    continue
                if ms > 5000:
                    out.append(schema.Issue("warning", "gold_slow", f"{label} takes {ms / 1000:.1f} s", **where))
                if label == "gold_sql":
                    d = drift(t.get("gold_result"), live, t.get("compare"))
                    if d and d["drift"]:
                        out.append(schema.Issue("error", "gold_drift", f"live result differs from gold_result ({d['why']})", **where))
                    if not live["rows"]:
                        out.append(schema.Issue("warning", "gold_empty", "gold SQL returns no rows", **where))
    return out


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="python -m eval.v2.run", description="Run LVDA on eval v2 items (one configuration).")
    ap.add_argument("--data", action="append", required=True, help="dataset JSONL (repeatable)")
    ap.add_argument("--run-id", default=None, help="results/<run-id>/ (default: timestamp); reuse it to resume")
    ap.add_argument("--runs", type=int, default=3, help="runs per conversation (default 3)")
    ap.add_argument("--parallel", type=int, default=2, help="conversations in flight (default 2; memory is tight)")
    ap.add_argument("--env", action="append", default=[], help="KEY=VALUE override for this configuration (repeatable)")
    ap.add_argument("--pin", default=None, help="pin the generator model, e.g. gemini:gemini-3.1-flash-lite (no fallback)")
    ap.add_argument("--backend", default=str(BACKEND_DIR), help="backend/ whose lvda is evaluated (another worktree for variants)")
    ap.add_argument("--only", default="", help="comma-separated conversation ids")
    ap.add_argument("--limit", type=int, default=None, help="first N conversations only")
    ap.add_argument("--label", default=None, help="free-text label stored in the manifest")
    ap.add_argument("--allow-learning", action="store_true",
                    help="let the system learn from the eval traffic (default off: LVDA_ABLATE=@eval_hygiene and frozen stores)")
    ap.add_argument("--allow-sealed", action="store_true", help="open *_test* files (final owner-approved run only)")
    ap.add_argument("--force", action="store_true", help="resume a run id whose configuration hash differs")
    ap.add_argument("--replay", default=None, help="serve every LLM/JEV call from that run's cassette (offline, strict misses)")
    ap.add_argument("--replay-loose", action="store_true",
                    help="with --replay: on a prompt change, serve the n-th recorded call of the same task in the conversation run")
    ap.add_argument("--no-cassette", action="store_true", help="do not record LLM/JEV calls (recording is on by default)")
    ap.add_argument("--reuse-from", default=None,
                    help="copy records of an earlier run (same configuration) for conversations whose questions are unchanged")
    ap.add_argument("--validate", action="store_true", help="only validate the data files and exit")
    ap.add_argument("--catalog-db", type=int, default=None, help="with --validate: check expected_columns against this db's catalog")
    ap.add_argument("--live", action="store_true", help="with --validate: re-run gold SQL and compare with the snapshot")
    a = ap.parse_args(argv)
    files = [str(Path(f).resolve()) for f in a.data]
    for f in files:
        if is_sealed(f) and not a.allow_sealed:
            raise SystemExit(f"{Path(f).name} is sealed; only the final owner-approved run opens it (--allow-sealed)")
    if a.validate:
        sys.exit(1 if validate_files(files, a.allow_sealed, a.catalog_db, a.live) else 0)
    errors = validate_files(files, a.allow_sealed)
    if errors:
        print(f"{errors} validation errors: the affected items are still run, but check them")
    env = parse_env(a.env)
    if not a.allow_learning:
        # owner decision (BRIEF): learning from traffic is off in every evaluation run. LVDA_ABLATE=@eval_hygiene
        # (learning,memo) is the pipeline's own switch; the worker also freezes the learning stores itself
        env.setdefault("LVDA_ABLATE", EVAL_HYGIENE)
        if not re.search(r"eval_hygiene|\blearning\b", env["LVDA_ABLATE"]):
            print(f"warning: LVDA_ABLATE={env['LVDA_ABLATE']!r} does not switch learning off; adding {EVAL_HYGIENE}")
            env["LVDA_ABLATE"] = f"{env['LVDA_ABLATE']},{EVAL_HYGIENE}" if env["LVDA_ABLATE"] else EVAL_HYGIENE
    if a.pin:
        env["LVDA_LLM_PIN"] = a.pin
    rid = a.run_id or datetime.now().strftime("%Y%m%d-%H%M%S")
    rd = run_dir(rid)
    rd.mkdir(parents=True, exist_ok=True)
    backend = Path(a.backend).resolve()
    if not (backend / "lvda" / "__init__.py").exists():
        raise SystemExit(f"{backend} has no lvda package")
    cfg = {"run_id": rid, "run_dir": str(rd), "data_files": files, "runs": a.runs, "parallel": a.parallel, "env": env,
           "env_masked": mask_env(env), "only": [x.strip() for x in a.only.split(",") if x.strip()] or None, "limit": a.limit,
           "freeze_learning": not a.allow_learning, "allow_sealed": a.allow_sealed, "force": a.force, "label": a.label,
           "reuse_from": str(resolve_run(a.reuse_from)) if a.reuse_from else None,
           "replay_from": str(resolve_run(a.replay)) if a.replay else None, "cassette": not a.no_cassette,
           "replay_loose": a.replay_loose}
    cfg_path = rd / "worker_config.json"
    write_json(cfg_path, {**cfg, "env": {k: v for k, v in env.items() if k in cfg["env_masked"] and cfg["env_masked"][k] != "***"}})
    child_env = {**os.environ, "PYTHONUTF8": "1", **env}
    child_env.setdefault("LVDA_MODELS_DIR", DEFAULT_MODELS_DIR)
    cmd = [sys.executable, "-c", BOOT.format(v2=str(V2_DIR)), str(cfg_path)]
    print(f"run {rid}: backend {backend}, {a.runs} runs, parallel {a.parallel}, overrides {mask_env(env)}", flush=True)
    proc = subprocess.run(cmd, cwd=str(backend), env=child_env)
    if proc.returncode:
        raise SystemExit(proc.returncode)
    print(f"results: {rd}\nreport:  python -m eval.v2.report {rid}" , flush=True)
