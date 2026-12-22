"""Pairwise evaluation entry point; evaluation logic will be added later.

    python graders/pairwise.py --candidate eval_results/ci/candidate --baseline eval_results/ci/baseline

Each side folder holds one run folder per session (one, or n in compare
mode), all from the same scenario and input: the candidate on the pull
request's image, the baseline on its base. In eval-harness CI, EVAL_ARCHIVE_PREFIX
is where the sessions were copied in the evaluation Runtime's bucket:
<prefix><side>/<i>/session/.
"""
import argparse
import os


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--candidate", required=True)
    ap.add_argument("--baseline", required=True)
    args = ap.parse_args()
    print(f"Hello World - Pairwise (graders/pairwise.py)")
    print(f"  candidate {args.candidate}, baseline {args.baseline}")
    print(f"  S3 copies under {os.environ.get('EVAL_ARCHIVE_PREFIX') or '(none)'}")


if __name__ == "__main__":
    main()
