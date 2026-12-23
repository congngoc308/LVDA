"""Score an eval v2 run and write report.md / report.json. See README.md.

    python -m eval.v2.report <run>                       # one run
    python -m eval.v2.report <run> --baseline <run0>     # plus paired comparison (McNemar, paired bootstrap)
"""

from eval.v2.harness.report_run import main

if __name__ == "__main__":
    main()
