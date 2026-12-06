"""Pairwise evaluation entry point; evaluation logic will be added later.

    python graders/pairwise.py --candidate <run_dir> --baseline <run_dir>

Both runs come from the same scenario and input: the candidate on the pull
request's image, the baseline on its base. BASELINE_S3_KEY / CANDIDATE_S3_KEY hold
the S3 session keys in the evaluation Runtime's bucket in eval-harness CI.
"""
import argparse
import os


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--candidate", required=True)
    ap.add_argument("--baseline", required=True)
    args = ap.parse_args()
    print(f"Hello World - Pairwise (graders/pairwise.py)")
    print(f"  candidate {args.candidate} ({os.environ.get('CANDIDATE_S3_KEY') or 'no S3 key'})")
    print(f"  baseline  {args.baseline} ({os.environ.get('BASELINE_S3_KEY') or 'no S3 key'})")


if __name__ == "__main__":
    main()
