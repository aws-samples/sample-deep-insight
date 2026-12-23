"""Put each session's grading results next to its S3 copy (eval-harness/CI.md).

    python ci_store_scores.py eval_results/ci/baseline eval_results/ci/candidate

run_eval.py --archive-key copied every CI session to
eval-harness/runs/<run>/<side>/<i>/ in the evaluation Runtime's bucket and
recorded that key in run.json. This adds the grade job's files there:
scores.json (all graders, core_pass) and factcheck.json (every statement the
fact check looked at, its verdict and the reason), so the evaluation record
outlives the 14-day GitHub artifact.

The bucket comes from config.json. In CI that file was scrubbed before the
upload (the account ID became <aws-account-id>), so the account is filled in
again from the credentials this job runs with. Never fails the job: a folder
that cannot be stored is reported.
"""
import json
import sys
from pathlib import Path

STORED = ("scores.json", "factcheck.json")
PLACEHOLDER = "<aws-account-id>"


def load(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def targets(side_dirs, account):
    """(run folder, bucket, key prefix) for every run folder that has an S3 copy."""
    out = []
    for d in side_dirs:
        for run_json in sorted(Path(d).glob("*/run.json")):
            run_dir = run_json.parent
            key = load(run_json).get("archive_s3_key")
            bucket = (load(run_dir / "config.json").get("bucket") or "").replace(PLACEHOLDER, account or PLACEHOLDER)
            if key and bucket and PLACEHOLDER not in bucket:
                out.append((run_dir, bucket, key))
            else:
                print(f"{run_dir.parent.name}/{run_dir.name}: no S3 copy or bucket recorded; not stored")
    return out


def store(s3, side_dirs, account):
    n = 0
    for run_dir, bucket, key in targets(side_dirs, account):
        names = [f for f in STORED if (run_dir / f).is_file()]
        try:
            for f in names:
                s3.upload_file(str(run_dir / f), bucket, key + f)
            n += 1
            print(f"{run_dir.parent.name}/{run_dir.name}: {', '.join(names)} → {key}")
        except Exception as e:
            print(f"{run_dir.parent.name}/{run_dir.name}: could not store ({type(e).__name__}: {e})")
    return n


def main(argv):
    import boto3
    account = boto3.client("sts").get_caller_identity()["Account"]
    store(boto3.client("s3"), argv, account)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
