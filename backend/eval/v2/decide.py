"""Pre-registered decision rule of the sealed test run (docs/refactor/test-protocol.md §3–§5). See harness/decide.py.

    python -m eval.v2.decide --base base-x --base base-retail-x --cand v1-x --cand v1-retail-x \
        [--base-redteam rt-base --cand-redteam rt-v1] [--base-noise nz-base --cand-noise nz-v1] --out decision.md
"""

from eval.v2.harness.decide import main

if __name__ == "__main__":
    main()
