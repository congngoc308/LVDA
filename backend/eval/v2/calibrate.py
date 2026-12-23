"""Calibrate the LLM judge before use. See README.md.

    python -m eval.v2.calibrate planted <run>          # planted-error detection rate per corruption type
    python -m eval.v2.calibrate export <run> --n 50    # blind labelling sheet for the owner (CSV + HTML)
    python -m eval.v2.calibrate import <run> sheet.csv # Spearman / Cohen's kappa vs the owner's labels
    python -m eval.v2.calibrate report
"""

from eval.v2.harness.calibrate_run import main

if __name__ == "__main__":
    main()
