"""Markdown summary of the CI run folders, for $GITHUB_STEP_SUMMARY.

    python ci_summary.py eval_results/ci/baseline eval_results/ci/candidate [--compare results/compare.md]

One column per side folder (baseline, candidate), each holding one run folder
per session (run_eval.py). With one session per side the rows are that
session's; with several they are counts and means over the sessions, and the
compare.py table (--compare) follows. Reads run.json and config.json
(run_eval.py) and scores.json (grade.py) if present. Never fails: a missing
file shows as "-".
"""
import argparse
import json
import statistics
from pathlib import Path


def load(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def runs_of(side_dir):
    out = []
    for run_json in sorted(Path(side_dir).glob("*/run.json")):
        d = run_json.parent
        out.append((load(d / "run.json"), load(d / "config.json"), load(d / "scores.json").get("scores", {})))
    return out


def one(cell):
    """The value if all sessions agree, else the distinct values joined."""
    vals = sorted({str(v) for v in cell if v not in (None, "")})
    return ", ".join(vals) if vals else None


def count(runs, pred):
    return f"{sum(1 for r in runs if pred(r))}/{len(runs)}"


def mean(vals, fmt):
    vals = [v for v in vals if isinstance(v, (int, float))]
    if not vals:
        return None
    m = statistics.fmean(vals)
    return fmt(m) + (f" (n={len(vals)})" if len(vals) > 1 else "")


def factcheck_state(runs):
    if any(s.get("factcheck_error") for _, _, s in runs):
        return "error"
    if any(s.get("factcheck_skipped") for _, _, s in runs):
        return "not run"
    return None


def column(side_dir):
    runs = runs_of(side_dir)
    if not runs:
        return {"Sessions": "0"}
    archive = [r.get("archive_s3_key") for r, _, _ in runs]
    prefixes = {k.rstrip("/").rsplit("/", 1)[0] + "/" for k in archive if k}
    col = {
        "Endpoint": one(c.get("qualifier") for _, c, _ in runs),
        "Sessions": str(len(runs)),
        "Completed": count(runs, lambda r: r[0].get("status") == "completed"),
        "job_status.json Success": count(runs, lambda r: r[0].get("job_status") == "Success"),
        "Rules: core_pass": count(runs, lambda r: r[2].get("core_pass") is True) if any(s for _, _, s in runs) else "not graded",
        "Duration": mean([r.get("duration_s") / 60 for r, _, _ in runs if r.get("duration_s") is not None],
                         lambda m: f"{m:.1f} min") or "re-download",
        "Cost (USD)": mean([s.get("cost_usd") for _, _, s in runs], lambda m: f"{m:.2f}"),
        "Factcheck: facts correct": mean([s["facts_found"] for _, _, s in runs if "facts_found" in s],
                                         lambda m: f"{m:.1f} of {next(s['facts_total'] for _, _, s in runs if 'facts_total' in s)}")
                                    or factcheck_state(runs),
        "Factcheck: wrong (confirmed)": count(runs, lambda r: (r[2].get("factcheck_wrong_confirmed") or 0) > 0)
                                        + " sessions" if any("facts_found" in s for _, _, s in runs) else None,
        "Factcheck: to review": mean([s["factcheck_needs_review"] for _, _, s in runs if "factcheck_needs_review" in s],
                                     lambda m: f"{m:.1f}"),
        "Code commit": one(f"`{c['evaluated_commit'][:7]}`" for _, c, _ in runs if c.get("evaluated_commit")),
        "Runtime version": one(f"v{c['runtime_version']}" for _, c, _ in runs if c.get("runtime_version"))
                           or ("unknown (re-grade)" if any(c.get("runtime_note") for _, c, _ in runs) else None),
        "Runtime image": one(f"`...{c['runtime_image'][-16:]}`" for _, c, _ in runs if c.get("runtime_image")),
        "S3 copy": one(f"`{p}`" for p in prefixes) if prefixes else None,
    }
    if len(runs) == 1:
        run, _, scores = runs[0]
        col.update({
            "Session": run.get("session_id"),
            "Artifact files": run.get("artifact_files"),
            "Rules: fail reasons": ", ".join(scores.get("core_fail_reasons") or []) or None,
        })
    else:
        reasons = sorted({x for _, _, s in runs for x in (s.get("core_fail_reasons") or [])})
        col["Rules: fail reasons (any session)"] = ", ".join(reasons) or None
    wrong = sorted({x for _, _, s in runs for x in (s.get("factcheck_wrong_ids") or [])})
    if wrong:
        col["Factcheck: wrong facts"] = ", ".join(f"`{x}`" for x in wrong)
    return col


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("side_dirs", nargs="+")
    ap.add_argument("--compare", help="compare.py --out file to append")
    args = ap.parse_args()
    names = [Path(d).name for d in args.side_dirs]
    cols = [column(d) for d in args.side_dirs]
    first = next((r for r, _, _ in runs_of(args.side_dirs[0])), {})
    print(f"### Eval harness run: {first.get('scenario') or '-'}\n")
    keys = list(dict.fromkeys(k for c in cols for k in c))
    print("| | " + " | ".join(names) + " |")
    print("|---|" + "---|" * len(names))
    for key in keys:
        print(f"| {key} | " + " | ".join("-" if c.get(key) in (None, "") else str(c[key]) for c in cols) + " |")
    for name, d in zip(names, args.side_dirs):
        for run, _, _ in runs_of(d):
            for field in ("error", "archive_error"):
                if run.get(field):
                    print(f"\n{name} {field}: `{run[field]}`")
        for _, _, scores in runs_of(d):
            if scores.get("factcheck_error"):
                print(f"\n{name} factcheck_error: `{scores['factcheck_error']}`")
    if args.compare and Path(args.compare).is_file():
        print("\n" + Path(args.compare).read_text(encoding="utf-8"))


if __name__ == "__main__":
    main()
