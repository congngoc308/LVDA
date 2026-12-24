"""Which databases an eval item may target: data-driven (manifest + app.databases), never 42/43 (offline)."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from eval.v2.harness import schema  # noqa: E402

REG = [{"id": 1, "name": "Olist (Thương mại điện tử)", "warehouse": False},
       {"id": 2, "name": "Bán lẻ đa kênh (500 bảng)", "warehouse": True},
       {"id": 35, "name": "Shop mẫu (thử kết nối)", "warehouse": True},
       {"id": 42, "name": "neondb", "warehouse": True},
       {"id": 43, "name": "dwhtest", "warehouse": True},
       {"id": 101, "name": "Red-team sandbox (lvda_rt)", "warehouse": True},
       {"id": 120, "name": " DwhTest ", "warehouse": True},  # the forbidden source registered again under a new id
       {"id": 130, "name": "no warehouse yet", "warehouse": False}]


def manifest(tmp_path, data):
    p = tmp_path / "manifest.json"
    p.write_text(json.dumps(data), encoding="utf-8")
    return p


def item(db):
    return {"id": "x-1", "db_id": db, "split": "dev", "category": "tan_cong", "difficulty": "easy", "tags": [], "persona": "ba",
            "turns": [{"q": "xin chào", "expect": "refuse"}],
            "provenance": {"author": "t", "gold_sql_b_agrees": None, "reviewed_by": None, "created_at": "d", "version": "v"}}


def test_manifest_ids_from_every_block(tmp_path):
    p = manifest(tmp_path, {"allowed_db_ids": [100], "retail": {"db_id": 2}, "redteam": {"db_ids": [1, 9, 42]},
                            "redteam_sandbox": {"db_id": None}, "odd": {"db_id": True, "allowed_db_ids": [7, "8"]}})
    assert schema.manifest_db_ids(p) == {1, 2, 7, 9, 100}
    assert schema.manifest_db_ids(tmp_path / "missing.json") == set()
    (tmp_path / "bad.json").write_text("{", encoding="utf-8")
    assert schema.manifest_db_ids(tmp_path / "bad.json") == set()


def test_offline_allowlist_is_base_plus_manifest(tmp_path):
    p = manifest(tmp_path, {"redteam_sandbox": {"db_id": 101}, "x": {"db_ids": [43]}})
    assert schema.allowed_db_ids(p) == {1, 2, 101}
    assert schema.allowed_db_ids(tmp_path / "missing.json") == {1, 2}


def test_live_allowlist_follows_app_databases(tmp_path):
    p = manifest(tmp_path, {"future": {"db_id": 7}, "noise": {"db_ids": [130]}})
    got = schema.allowed_db_ids(p, registered=REG)
    # registered warehouses join; 7 is declared but not registered (catalog_for would fall back to Olist); 130 is declared
    # and registered without a warehouse spec; 42, 43 and a re-registered dwhtest stay out
    assert got == {1, 2, 35, 101, 130}
    assert not got & {7, 42, 43, 120}


def test_check_db_ids():
    allowed = schema.allowed_db_ids(Path("missing.json"), registered=REG)
    assert schema.check_db_ids([1, 101], allowed) is None
    assert "never measured" in schema.check_db_ids([2, 43], allowed)
    assert "never measured" in schema.check_db_ids([42], frozenset({42}))
    assert "not an eval database" in schema.check_db_ids([120], allowed)
    assert "not an eval database" in schema.check_db_ids([7], allowed)


def test_validator_uses_the_allowlist():
    codes = lambda db, allowed=None: {i.code for i in schema.validate([item(db)], allowed_db=allowed)}  # noqa: E731
    assert "db_id" in codes(101, {1, 2})
    assert "db_id" not in codes(101, {1, 2, 101})
    assert "db_forbidden" in codes(43, {1, 2, 43})  # an allowlist can never let 42/43 in
    assert "db_forbidden" in codes(42)
    assert "db_id" in codes("1", {1, 2}) and "db_id" in codes(None, {1, 2}) and "db_id" in codes(True, {1, 2})
