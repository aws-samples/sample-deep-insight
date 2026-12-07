"""Markdown summary of one CI run folder, for $GITHUB_STEP_SUMMARY.

    python ci_summary.py eval_results/ci/<run>

Reads run.json and config.json (run_eval.py) and scores.json (grade.py) if
present. Never fails: a missing file is reported in the table instead.
"""
import json
import sys
from pathlib import Path


def load(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def main(run_dir):
    run_dir = Path(run_dir)
    run, cfg = load(run_dir / "run.json"), load(run_dir / "config.json")
    scores = load(run_dir / "scores.json").get("scores", {})
    image = cfg.get("runtime_image") or ""
    rows = [
        ("Scenario", run.get("scenario")),
        ("Run status", run.get("status")),
        ("job_status.json", run.get("job_status")),
        ("Session", run.get("session_id")),
        ("Duration", f"{run['duration_s'] / 60:.1f} min" if run.get("duration_s") is not None else "re-download"),
        ("Artifact files", run.get("artifact_files")),
        ("Runtime", f"v{cfg.get('runtime_version')}" if cfg.get("runtime_version") else None),
        ("Runtime image", f"`...{image[-24:]}`" if image else None),
        ("Checkout", f"`{cfg.get('git_sha', '')[:7]}`" if cfg.get("git_sha") else None),
        ("Rules: core_pass", scores.get("core_pass", "not graded")),
        ("Rules: fail reasons", ", ".join(scores.get("core_fail_reasons") or []) or None),
        ("Cost (USD)", f"{scores['cost_usd']:.2f}" if "cost_usd" in scores else None),
    ]
    print("### Eval harness run\n")
    print("| | |\n|---|---|")
    for k, v in rows:
        print(f"| {k} | {'-' if v in (None, '') else v} |")
    if run.get("error"):
        print(f"\nError: `{run['error']}`")


if __name__ == "__main__":
    main(sys.argv[1])
