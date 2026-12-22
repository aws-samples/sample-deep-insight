"""Hard-failure check on the candidate's run folders (eval-harness/CI.md).

    python ci_gate.py eval_results/ci/candidate [--mode smoke|compare]

A single session varies from run to run (#179): the same code can cost $2 or
$7 and pass or miss a ratio threshold. So one run per side only decides
whether something is plainly broken. A candidate run is broken when

  - the run did not complete (run.json status), or job_status.json is not Success
  - required artifacts are missing (all_required_ok)
  - the report has [n] references with no citation (broken_citation_refs > 0)

The core_pass thresholds (match rates, recompute counts) are shown in the
summary but do not fail here; comparing them needs several runs (compare.py).

smoke: every candidate run must pass. compare: report only, never fails
(a failed session is a failed sample in the comparison table).
Needs scores.json from grade.py next to run.json.
"""
import argparse
import json
import sys
from pathlib import Path


def load(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def problems(run_dir):
    run = load(Path(run_dir) / "run.json")
    scores = load(Path(run_dir) / "scores.json").get("scores", {})
    out = []
    if run.get("status") != "completed":
        out.append(f"run status {run.get('status') or 'missing'}")
    if run.get("job_status") != "Success":
        out.append(f"job_status {run.get('job_status') or 'missing'}")
    if not scores:
        out.append("not graded")
        return out
    if not scores.get("all_required_ok"):
        out.append("required artifacts missing")
    if (scores.get("broken_citation_refs") or 0) > 0:
        out.append(f"{scores['broken_citation_refs']} broken [n] references")
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("side_dir", help="eval_results/ci/candidate")
    ap.add_argument("--mode", choices=["smoke", "compare"], default="smoke")
    args = ap.parse_args()
    runs = sorted(p.parent for p in Path(args.side_dir).glob("*/run.json"))
    if not runs:
        print(f"no run folders under {args.side_dir}")
        return 1
    broken = 0
    for run_dir in runs:
        found = problems(run_dir)
        broken += bool(found)
        print(f"{run_dir.name}: {'; '.join(found) if found else 'ok'}")
    print(f"{len(runs) - broken}/{len(runs)} candidate runs without hard failures ({args.mode})")
    return 1 if args.mode == "smoke" and broken else 0


if __name__ == "__main__":
    sys.exit(main())
