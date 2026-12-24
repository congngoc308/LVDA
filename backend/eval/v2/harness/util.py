"""Small helpers: hashing, JSON/JSONL IO, paths, masking of secrets."""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

V2_DIR = Path(__file__).resolve().parent.parent  # backend/eval/v2
BACKEND_DIR = V2_DIR.parent.parent  # backend
RESULTS_DIR = V2_DIR / "results"
DATA_DIR = V2_DIR / "data"

_write_lock = threading.Lock()
SECRET_NAME = re.compile(r"KEY|SECRET|TOKEN|PASSWORD|DSN", re.I)


def now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def canonical(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_obj(obj: Any) -> str:
    return sha256_text(canonical(obj))


def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def read_json(path: str | Path, default: Any = None) -> Any:
    p = Path(path)
    if not p.exists():
        return default
    return json.loads(p.read_text(encoding="utf-8"))


def write_json(path: str | Path, obj: Any) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    os.replace(tmp, p)


def read_jsonl(path: str | Path) -> list[dict]:
    p = Path(path)
    if not p.exists():
        return []
    out = []
    for line in p.read_text(encoding="utf-8").replace("\r\n", "\n").split("\n"):  # not splitlines: U+2028 inside JSON strings
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue  # a line cut by an interrupted run: ignored, the conversation is run again on resume
    return out


def append_jsonl(path: str | Path, obj: Any) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(obj, ensure_ascii=False, default=str) + "\n"
    with _write_lock, p.open("a", encoding="utf-8") as f:
        f.write(line)
        f.flush()


def mask_env(env: dict[str, str]) -> dict[str, str]:
    """Environment overrides as written into manifests: values of secret-looking names are never stored."""
    return {k: ("***" if SECRET_NAME.search(k) else v) for k, v in sorted(env.items())}


def is_sealed(path: str | Path) -> bool:
    """Sealed test files (`*_test*`, the old golden test files) are never opened without explicit owner approval."""
    name = Path(path).name.lower()
    return "_test" in name or name in {"golden_v0.jsonl", "golden_v0_tong_quan.html", "golden_v0_50_mau.html"}


def run_dir(run_id: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,80}", run_id):
        raise SystemExit(f"run id {run_id!r}: use letters, digits, '-', '_' or '.'")
    return RESULTS_DIR / run_id


def resolve_run(arg: str) -> Path:
    """A run given as a directory path or as a run id under results/."""
    p = Path(arg)
    if p.is_dir():
        return p
    q = RESULTS_DIR / arg
    if q.is_dir():
        return q
    raise SystemExit(f"run not found: {arg}")
