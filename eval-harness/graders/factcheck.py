"""Factcheck evaluation entry point; evaluation logic will be added later.

    python graders/factcheck.py eval_results/ci/candidate
"""
import sys


def main(argv):
    run_dir = argv[1] if len(argv) > 1 else "(no folder)"
    print(f"Hello World - Factcheck (graders/factcheck.py) for {run_dir}")


if __name__ == "__main__":
    main(sys.argv)
