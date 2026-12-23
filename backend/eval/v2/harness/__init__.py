"""Eval v2 harness: loader/validator, runner, scorers, LLM judge, calibration, statistics and reports.

Imported two ways: as `eval.v2.harness` by the thin CLIs (run.py, report.py, judge.py, calibrate.py, run from `backend/`),
and as the top-level package `harness` by the worker subprocess, which may import `lvda` from another worktree. Modules
therefore only use relative imports between themselves.
"""

HARNESS_VERSION = "2.0.0"
