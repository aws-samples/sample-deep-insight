"""Failure check on the candidate's run folders (eval-harness/CI.md).

    python ci_gate.py eval_results/ci/candidate [--mode smoke|compare] [--reason-file results/gate_reason.txt]

A single session varies from run to run (#179): the same code can cost $2 or
$7 and pass or miss a ratio threshold. So the gate fails only on things that
are wrong in the output itself, not on thresholds:

  run    the run did not complete (run.json status), or job_status.json is
         not Success
  output required artifacts are missing (all_required_ok), or the report has
         [n] references with no citation (broken_citation_refs > 0)
  facts  the answer-key fact check confirmed a wrong statement
         (factcheck_wrong_confirmed > 0), a required fact was not stated
         correctly (required_facts_missing), or the check failed
         (factcheck_error). Not when it was skipped (no grader role).

The other core_pass thresholds (match rates, recompute counts) are shown in
the summary but do not fail here; comparing them needs several runs
(compare.py).

smoke: every kind fails. compare: `facts` and `output` fail (a wrong report
is wrong however many sessions there are); `run` does not, since a session
that did not finish is a failed sample in the comparison table.
Needs scores.json from grade.py next to run.json.
"""
import argparse
import json
import sys
from pathlib import Path

FAILS = {"smoke": {"run", "output", "facts"}, "compare": {"output", "facts"}}


def load(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def problems(run_dir):
    """[(kind, message)] for one run folder."""
    run = load(Path(run_dir) / "run.json")
    scores = load(Path(run_dir) / "scores.json").get("scores", {})
    out = []
    if run.get("status") != "completed":
        out.append(("run", f"run status {run.get('status') or 'missing'}"))
    if run.get("job_status") != "Success":
        out.append(("run", f"job_status {run.get('job_status') or 'missing'}"))
    if not scores:
        out.append(("run", "not graded"))
        return out
    if not scores.get("all_required_ok"):
        out.append(("output", "required artifacts missing"))
    if (scores.get("broken_citation_refs") or 0) > 0:
        out.append(("output", f"{scores['broken_citation_refs']} broken [n] references"))
    if scores.get("factcheck_error"):
        out.append(("facts", f"factcheck failed: {scores['factcheck_error'][:120]}"))
    if (scores.get("factcheck_wrong_confirmed") or 0) > 0:
        out.append(("facts", "wrong facts: " + ", ".join(scores.get("factcheck_wrong_ids") or [])))
    if scores.get("required_facts_missing"):
        out.append(("facts", "required facts not stated correctly: " + ", ".join(scores["required_facts_missing"])))
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("side_dir", help="eval_results/ci/candidate")
    ap.add_argument("--mode", choices=sorted(FAILS), default="smoke")
    ap.add_argument("--reason-file", help="write a one-line reason here when the gate fails (for the commit status)")
    args = ap.parse_args()
    runs = sorted(p.parent for p in Path(args.side_dir).glob("*/run.json"))
    if not runs:
        print(f"no run folders under {args.side_dir}")
        return 1
    failing = []
    for run_dir in runs:
        found = problems(run_dir)
        print(f"{run_dir.name}: {'; '.join(m for _, m in found) if found else 'ok'}")
        failing += [m for kind, m in found if kind in FAILS[args.mode]]
    clean = sum(not problems(r) for r in runs)
    print(f"{clean}/{len(runs)} candidate runs without problems ({args.mode})")
    if failing and args.reason_file:
        Path(args.reason_file).write_text(sorted(set(failing), key=failing.index)[0][:120] + "\n", encoding="utf-8")
    return 1 if failing else 0


if __name__ == "__main__":
    sys.exit(main())
