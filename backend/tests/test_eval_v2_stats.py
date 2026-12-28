"""Statistics of eval v2: nested bootstrap, McNemar, paired bootstrap, Spearman, kappa, MDD."""

import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from eval.v2.harness import stats  # noqa: E402


def test_percentile_linear():
    assert stats.percentile([1, 2, 3, 4], 50) == 2.5
    assert stats.percentile([10], 95) == 10
    assert stats.percentile([], 50) is None


def test_nested_bootstrap_contains_mean_and_is_seeded():
    groups = [[[1.0, 1.0], [1.0, 0.0], [1.0, 1.0]], [[0.0], [0.0], [1.0]], [[1.0], [1.0], [1.0]], [[0.0], [0.0], [0.0]]]
    a = stats.nested_bootstrap(groups, B=500)
    b = stats.nested_bootstrap(groups, B=500)
    assert a == b
    assert a["lo"] <= a["value"] <= a["hi"]
    assert a["n_items"] == 4 and a["n_obs"] == 15


def test_nested_bootstrap_degenerate():
    one = stats.nested_bootstrap([[[1.0, 0.0]]])
    assert one["value"] == 0.5 and one["lo"] is None
    assert stats.nested_bootstrap([])["value"] is None


def test_mcnemar_exact():
    a = [True] * 10 + [False] * 10
    b = [True] * 10 + [True] * 8 + [False] * 2  # 8 improved, 0 regressed
    r = stats.mcnemar(a, b)
    assert r["improved"] == 8 and r["regressed"] == 0
    assert math.isclose(r["p_value"], 2 / 2 ** 8)
    assert stats.mcnemar([True, False], [True, False])["p_value"] == 1.0


def test_paired_bootstrap_detects_shift():
    a = [0.1 * i for i in range(30)]
    b = [x + 1.0 for x in a]
    r = stats.paired_bootstrap(a, b, B=500)
    assert math.isclose(r["delta"], 1.0) and r["lo"] > 0 and r["p_value"] < 0.01
    same = stats.paired_bootstrap(a, a, B=200)
    assert same["delta"] == 0 and same["p_value"] == 1.0


def test_spearman_and_kappa():
    assert math.isclose(stats.spearman([1, 2, 3, 4], [10, 20, 30, 40]), 1.0)
    assert math.isclose(stats.spearman([1, 2, 3, 4], [4, 3, 2, 1]), -1.0)
    assert math.isclose(stats.cohen_kappa([1, 2, 3], [1, 2, 3]), 1.0)
    k = stats.cohen_kappa([True, True, False, False], [True, False, True, False], categories=[False, True])
    assert math.isclose(k, 0.0, abs_tol=1e-9)
    assert stats.cohen_kappa([1, 2, 3, 4, 5], [1, 2, 3, 4, 4], "quadratic", [1, 2, 3, 4, 5]) > 0.9


def test_wilson_and_mdd():
    lo, hi = stats.wilson(8, 10)
    assert 0.4 < lo < 0.8 < hi < 1
    assert stats.mdd_paired(31, 0.1) < 0.051  # d14 example: n ≈ 31 detects Δ = 0.05 at σ = 0.1
    assert stats.mdd_mcnemar(100, 0.2) > stats.mdd_mcnemar(400, 0.2)


def test_label_import_agreement(tmp_path, monkeypatch):
    """Owner labels vs judge scores: Spearman/kappa and the pass rule (n ≥ 50 and rho ≥ 0.7 or kappa ≥ 0.6)."""
    import csv
    import json

    from eval.v2.harness import calibrate_run

    monkeypatch.setattr(calibrate_run, "GLOBAL", tmp_path / "global.json")
    judge = [5, 4, 2, 1, 3] * 10
    human = [5, 5, 2, 1, 3] * 10
    # real answers only count (planted items measure the judge's detection, not agreement)
    key = {f"L{i:02d}": {"item": "x", "turn": 0, "kind": "original_wrong" if i % 2 else "original_right", "judge_score": j}
           for i, j in enumerate(judge, 1)}
    (tmp_path / "labels_key.json").write_text(json.dumps({"key": key}), encoding="utf-8")
    with (tmp_path / "sheet.csv").open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["sheet_id", "label"])
        w.writeheader()
        w.writerows({"sheet_id": f"L{i:02d}", "label": h} for i, h in enumerate(human, 1))
    r = calibrate_run.import_labels(tmp_path, tmp_path / "sheet.csv")
    assert r["n"] == 50 and r["spearman"] > 0.9 and r["pass"]
    g = json.loads((tmp_path / "global.json").read_text(encoding="utf-8"))
    assert g["summary"]["human_ok"] and not g["pass"]  # planted part missing: not calibrated yet
