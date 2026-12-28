"""Paired robustness report of the noise set (noisy variant vs its clean parent). See README.md.

    python -m eval.v2.robustness --noise <run-with-noise_dev> [--parents <run-with-the-parents>] --out robust.md
"""

from eval.v2.harness.robustness import main

if __name__ == "__main__":
    main()
