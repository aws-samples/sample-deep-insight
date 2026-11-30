"""Build the checked-out managed-agentcore/ and point the evaluation Runtime at it.

    python build_image.py --commit <sha> [--runtime-arn ARN] [--region us-west-2]

Used by the `analysis` job (eval-harness/CI.md) before run_eval.py, so the
evaluation measures the pull request's code instead of whatever image the
evaluation Runtime had:

1. The tag is `eval-<first 12 characters of the commit>`, in the repository
   the evaluation Runtime already pulls from.
2. If ECR already has that tag (the label was re-added on the same commit),
   the build is skipped.
3. Otherwise `git archive` zips managed-agentcore/ at HEAD, the zip goes to
   s3://<Runtime bucket>/eval-harness/image-sources/<tag>.zip, and the
   CodeBuild project from infra/eval-image-builder.yaml builds and pushes it.
   That project only pushes `eval-*` tags, never `latest`.
4. The evaluation Runtime is updated to the image, pinned by digest
   (eval_runtime.py's update), unless it already runs that digest.

Prints the pinned image URI and writes `image=<uri>` to $GITHUB_OUTPUT.
Refuses to touch the Runtime that serves users.
"""
import argparse
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(HERE))

import eval_runtime  # noqa: E402

SOURCE_PREFIX = "eval-harness/image-sources/"
DEFAULT_PROJECT = "deep-insight-eval-image-builder"


def log(msg):
    print(msg, flush=True)


def region_of(arn):
    """arn:aws:bedrock-agentcore:<region>:<account>:runtime/<id>"""
    parts = arn.split(":")
    if len(parts) < 6 or not parts[3]:
        raise SystemExit(f"not a Runtime ARN: {arn!r}")
    return parts[3]


def image_tag(commit):
    if len(commit) < 12:
        raise SystemExit(f"commit {commit!r} is too short for an image tag")
    return f"eval-{commit[:12]}"


def repository_of(image_uri):
    """registry/repo from registry/repo:tag or registry/repo@sha256:..."""
    if "@" in image_uri:
        return image_uri.split("@", 1)[0]
    last = image_uri.rsplit("/", 1)[-1]
    return image_uri.rsplit(":", 1)[0] if ":" in last else image_uri


def tag_exists(ecr, repo_name, tag):
    try:
        ecr.describe_images(repositoryName=repo_name, imageIds=[{"imageTag": tag}])
        return True
    except ecr.exceptions.ImageNotFoundException:
        return False


def source_zip(dest):
    """managed-agentcore/ at HEAD, the Docker build context (its .dockerignore still applies)."""
    subprocess.run(["git", "archive", "--format=zip", "-o", str(dest), "HEAD:managed-agentcore"],
                   cwd=REPO, check=True)
    return dest


def run_build(codebuild, logs, project, bucket, key, tag, timeout_s=1800, poll_s=15):
    build = codebuild.start_build(
        projectName=project,
        sourceTypeOverride="S3",
        sourceLocationOverride=f"{bucket}/{key}",
        environmentVariablesOverride=[{"name": "IMAGE_TAG", "value": tag, "type": "PLAINTEXT"}],
    )["build"]
    log(f"CodeBuild {build['id']} started")
    deadline = time.monotonic() + timeout_s
    while True:
        build = codebuild.batch_get_builds(ids=[build["id"]])["builds"][0]
        if build.get("buildComplete"):
            break
        if time.monotonic() > deadline:
            raise SystemExit(f"CodeBuild {build['id']} did not finish in {timeout_s // 60} minutes")
        time.sleep(poll_s)
    if build["buildStatus"] != "SUCCEEDED":
        show_log_tail(logs, build)
        raise SystemExit(f"CodeBuild {build['id']} {build['buildStatus']}")
    log(f"CodeBuild {build['id']} SUCCEEDED")


def show_log_tail(logs, build, lines=40):
    where = build.get("logs") or {}
    if not where.get("groupName") or not where.get("streamName"):
        return
    try:
        events = logs.get_log_events(logGroupName=where["groupName"], logStreamName=where["streamName"],
                                     limit=lines, startFromHead=False)["events"]
    except Exception as e:  # logs are a convenience; the build status decides
        log(f"(could not read build logs: {e})")
        return
    for ev in events:
        log("  | " + ev["message"].rstrip())


def set_image(ctl, runtime_id, image_uri, region):
    current = ctl.get_agent_runtime(agentRuntimeId=runtime_id)
    pinned = eval_runtime.pinned(image_uri, region)
    if eval_runtime.image(current) == pinned:
        log(f"{current['agentRuntimeName']} v{current['agentRuntimeVersion']} already runs {pinned}")
        return pinned
    updated = eval_runtime._update(ctl, current, agentRuntimeArtifact={"containerConfiguration": {"containerUri": pinned}})
    log(f"{updated['agentRuntimeName']} v{updated['agentRuntimeVersion']} image → {pinned}")
    return pinned


def build_and_set(commit, runtime_arn, region, project, clients):
    ctl, ecr, s3, codebuild, logs = clients
    runtime_id = runtime_arn.rsplit("/", 1)[-1]
    runtime = ctl.get_agent_runtime(agentRuntimeId=runtime_id)
    if runtime["agentRuntimeName"] == eval_runtime.USERS_NAME:
        raise SystemExit(f"{runtime_arn} is the users' Runtime; build_image.py only updates the evaluation Runtime")
    repo = repository_of(eval_runtime.image(runtime))
    repo_name = repo.split("/", 1)[1]
    tag = image_tag(commit)

    if tag_exists(ecr, repo_name, tag):
        log(f"{repo}:{tag} already exists; skipping the build")
    else:
        bucket = (runtime.get("environmentVariables") or {}).get("S3_BUCKET_NAME")
        if not bucket:
            raise SystemExit("the evaluation Runtime has no S3_BUCKET_NAME for the source zip")
        key = f"{SOURCE_PREFIX}{tag}.zip"
        with tempfile.TemporaryDirectory() as tmp:
            s3.upload_file(str(source_zip(Path(tmp) / "source.zip")), bucket, key)
        log(f"source uploaded to s3://{bucket}/{key}")
        run_build(codebuild, logs, project, bucket, key, tag)
    return set_image(ctl, runtime_id, f"{repo}:{tag}", region)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--commit", required=True, help="commit whose managed-agentcore/ is checked out (HEAD)")
    ap.add_argument("--runtime-arn", default=os.environ.get("EVAL_RUNTIME_ARN"))
    ap.add_argument("--region", help="defaults to the region in the Runtime ARN")
    ap.add_argument("--project", default=os.environ.get("EVAL_IMAGE_BUILDER") or DEFAULT_PROJECT)
    args = ap.parse_args()
    if not args.runtime_arn:
        ap.error("--runtime-arn or EVAL_RUNTIME_ARN is required")
    args.region = args.region or region_of(args.runtime_arn)

    import boto3
    clients = (eval_runtime.client(args.region), boto3.client("ecr", region_name=args.region),
               boto3.client("s3", region_name=args.region), boto3.client("codebuild", region_name=args.region),
               boto3.client("logs", region_name=args.region))
    uri = build_and_set(args.commit, args.runtime_arn, args.region, args.project, clients)
    print(uri)
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
            f.write(f"image={uri}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
