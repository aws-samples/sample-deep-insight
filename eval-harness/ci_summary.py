"""Markdown summary of the CI run folders, for $GITHUB_STEP_SUMMARY.

    python ci_summary.py eval_results/ci/baseline/<run> eval_results/ci/candidate/<run>

One column per run folder, named after its parent folder (baseline,
candidate). Reads run.json and config.json (run_eval.py) and scores.json
(grade.py) if present. Never fails: a missing file shows as "-".
"""
import json
import sys
from pathlib import Path


def load(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def column(run_dir):
    run_dir = Path(run_dir)
    run, cfg = load(run_dir / "run.json"), load(run_dir / "config.json")
    scores = load(run_dir / "scores.json").get("scores", {})
    image = cfg.get("runtime_image") or ""
    return {
        "Endpoint": cfg.get("qualifier"),
        "Run status": run.get("status"),
        "job_status.json": run.get("job_status"),
        "Session": run.get("session_id"),
        "S3 key": f"`{run['session_s3_key']}`" if run.get("session_s3_key") else None,
        "Duration": f"{run['duration_s'] / 60:.1f} min" if run.get("duration_s") is not None else "re-download",
        "Artifact files": run.get("artifact_files"),
        "Code commit": f"`{cfg['evaluated_commit'][:7]}`" if cfg.get("evaluated_commit") else None,
        "Runtime version": f"v{cfg['runtime_version']}" if cfg.get("runtime_version")
                           else ("unknown (re-grade)" if cfg.get("runtime_note") else None),
        "Runtime image": f"`...{image[-16:]}`" if image else None,
        "Rules: core_pass": scores.get("core_pass", "not graded"),
        "Rules: fail reasons": ", ".join(scores.get("core_fail_reasons") or []) or None,
        "Cost (USD)": f"{scores['cost_usd']:.2f}" if "cost_usd" in scores else None,
    }


def main(run_dirs):
    names = [Path(d).parent.name for d in run_dirs]
    cols = [column(d) for d in run_dirs]
    scenario = load(Path(run_dirs[0]) / "run.json").get("scenario")
    print(f"### Eval harness run: {scenario or '-'}\n")
    print("| | " + " | ".join(names) + " |")
    print("|---|" + "---|" * len(names))
    for key in cols[0]:
        print(f"| {key} | " + " | ".join("-" if c[key] in (None, "") else str(c[key]) for c in cols) + " |")
    for name, d in zip(names, run_dirs):
        err = load(Path(d) / "run.json").get("error")
        if err:
            print(f"\n{name} error: `{err}`")


if __name__ == "__main__":
    main(sys.argv[1:])
