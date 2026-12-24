"""Paired comparison of runs against a baseline (pooled over several baseline runs if needed). See README.md.

    python -m eval.v2.compare --baseline base-1224 --baseline base-retail-1224r --run abl-pre_graph-r --out cmp.md
"""

from eval.v2.harness.compare_runs import main

if __name__ == "__main__":
    main()
