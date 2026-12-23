"""LLM judge over eval v2 runs. See README.md.

    python -m eval.v2.judge pointwise <run>                 # text/refuse turns vs reference (cached)
    python -m eval.v2.judge pairwise <baseline-run> <run>   # blind A/B, both orders, disagreement = tie
"""

from eval.v2.harness.judge_run import main

if __name__ == "__main__":
    main()
