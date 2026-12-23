"""Run LVDA on eval v2 items. See README.md.

    python -m eval.v2.run --data eval/v2/data/olist_dev.jsonl --run-id baseline-olist --runs 3 --parallel 3
    python -m eval.v2.run --validate --data eval/v2/data/olist_dev.jsonl --catalog-db 1
"""

from eval.v2.harness.runner import main

if __name__ == "__main__":
    main()
