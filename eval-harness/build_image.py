"""Build managed-agentcore/ at a git revision and point the evaluation Runtime at it.

    python build_image.py [--rev HEAD] [--runtime-arn ARN] [--region R] [--repository NAME]

Used by the `analysis` job (eval-harness/CI.md) before run_eval.py, so the
evaluation measures the pull request's code instead of whatever image the
evaluation Runtime had:

1. The revision is resolved to one commit, which gives both the tag
   (`eval-<first 12 characters>`) and the source, so they cannot disagree.
2. Images go to the eval-only ECR repository (infra/eval-image-builder.yaml,
   default `deep-insight-eval-runtime`), never to the repository the users'
   Runtime pulls from. The build role can only push there, so not even an
   overridden buildspec can write the users' `latest`.
3. If that repository already has the tag (the label was re-added on the same
   commit), the build is skipped.
4. Otherwise `git archive` zips managed-agentcore/ at that commit, the zip goes
   to s3://<Runtime bucket>/eval-harness/image-sources/<tag>.zip, and the
   CodeBuild project builds and pushes it. A build that runs past the deadline
   is stopped, not left running.
5. Once the Runtime is READY (a cancelled earlier run may have left it
   UPDATING), it is updated to the image pinned by digest (eval_runtime.py's
   update), unless it already runs that digest.

Prints the pinned image URI and writes `image=<uri>` and `commit=<sha>` to
$GITHUB_OUTPUT. Refuses to touch the Runtime that serves users.

Only the AgentCore Runtime image is built: the Fargate code executor
(managed-agentcore/fargate-runtime/) stays as deployed for both Runtimes.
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
DEFAULT_REPOSITORY = "deep-insight-eval-runtime"
# Below the workflow step's 30-minute timeout, so the build is stopped here
# (and the message is printed) instead of the step being killed mid-build.
BUILD_DEADLINE_S = 25 * 60


def log(msg):
    print(msg, flush=True)


def region_of(arn):
    """arn:aws:bedrock-agentcore:<region>:<account>:runtime/<id>"""
    parts = arn.split(":")
    if len(parts) < 6 or not parts[3]:
        raise SystemExit(f"not a Runtime ARN: {arn!r}")
    return parts[3]


def resolve(rev):
    """Full commit SHA of a git revision (HEAD, HEAD^1, origin/main, ...)."""
    out = subprocess.run(["git", "rev-parse", "--verify", f"{rev}^{{commit}}"], cwd=REPO,
                         capture_output=True, text=True)
    if out.returncode != 0:
        raise SystemExit(f"cannot resolve git revision {rev!r}: {out.stderr.strip()}")
    return out.stdout.strip()


def image_tag(commit):
    if len(commit) < 12:
        raise SystemExit(f"commit {commit!r} is too short for an image tag")
    return f"eval-{commit[:12]}"


def repository_uri(ecr, name):
    try:
        return ecr.describe_repositories(repositoryNames=[name])["repositories"][0]["repositoryUri"]
    except ecr.exceptions.RepositoryNotFoundException:
        raise SystemExit(f"ECR repository {name!r} not found: deploy infra/eval-image-builder.yaml first")


def tag_exists(ecr, repo_name, tag):
    try:
        ecr.describe_images(repositoryName=repo_name, imageIds=[{"imageTag": tag}])
        return True
    except ecr.exceptions.ImageNotFoundException:
        return False


def source_zip(dest, commit):
    """managed-agentcore/ at the commit, the Docker build context (its .dockerignore still applies)."""
    subprocess.run(["git", "archive", "--format=zip", "-o", str(dest), f"{commit}:managed-agentcore"],
                   cwd=REPO, check=True)
    return dest


def run_build(codebuild, logs, project, bucket, key, tag, timeout_s=BUILD_DEADLINE_S, poll_s=15):
    build = codebuild.start_build(
        projectName=project,
        sourceTypeOverride="S3",
        sourceLocationOverride=f"{bucket}/{key}",
        environmentVariablesOverride=[{"name": "IMAGE_TAG", "value": tag, "type": "PLAINTEXT"}],
    )["build"]
    build_id = build["id"]
    log(f"CodeBuild {build_id} started")
    deadline = time.monotonic() + timeout_s
    while True:
        # The client retries throttling (adaptive mode); an empty answer just means "ask again".
        builds = codebuild.batch_get_builds(ids=[build_id]).get("builds") or []
        if builds and builds[0].get("buildComplete"):
            build = builds[0]
            break
        if time.monotonic() > deadline:
            codebuild.stop_build(id=build_id)
            raise SystemExit(f"CodeBuild {build_id} did not finish in {timeout_s // 60} minutes; stopped it")
        time.sleep(poll_s)
    if build["buildStatus"] != "SUCCEEDED":
        show_log_tail(logs, build)
        raise SystemExit(f"CodeBuild {build_id} {build['buildStatus']}")
    log(f"CodeBuild {build_id} SUCCEEDED")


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
    # An update that a cancelled run left in progress would make this one fail with ConflictException.
    current = eval_runtime.wait_ready(ctl, runtime_id)
    pinned = eval_runtime.pinned(image_uri, region)
    if eval_runtime.image(current) == pinned:
        log(f"{current['agentRuntimeName']} v{current['agentRuntimeVersion']} already runs {pinned}")
        return pinned
    updated = eval_runtime._update(ctl, current, agentRuntimeArtifact={"containerConfiguration": {"containerUri": pinned}})
    log(f"{updated['agentRuntimeName']} v{updated['agentRuntimeVersion']} image → {pinned}")
    return pinned


def build_and_set(commit, runtime_arn, region, project, repository, clients):
    ctl, ecr, s3, codebuild, logs = clients
    runtime_id = runtime_arn.rsplit("/", 1)[-1]
    runtime = ctl.get_agent_runtime(agentRuntimeId=runtime_id)
    if runtime["agentRuntimeName"] == eval_runtime.USERS_NAME:
        raise SystemExit(f"{runtime_arn} is the users' Runtime; build_image.py only updates the evaluation Runtime")
    repo = repository_uri(ecr, repository)
    tag = image_tag(commit)

    if tag_exists(ecr, repository, tag):
        log(f"{repo}:{tag} already exists; skipping the build")
    else:
        bucket = (runtime.get("environmentVariables") or {}).get("S3_BUCKET_NAME")
        if not bucket:
            raise SystemExit("the evaluation Runtime has no S3_BUCKET_NAME for the source zip")
        key = f"{SOURCE_PREFIX}{tag}.zip"
        with tempfile.TemporaryDirectory() as tmp:
            s3.upload_file(str(source_zip(Path(tmp) / "source.zip", commit)), bucket, key)
        log(f"source uploaded to s3://{bucket}/{key}")
        run_build(codebuild, logs, project, bucket, key, tag)
    return set_image(ctl, runtime_id, f"{repo}:{tag}", region)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--rev", default="HEAD", help="git revision whose managed-agentcore/ is built (default HEAD)")
    ap.add_argument("--runtime-arn", default=os.environ.get("EVAL_RUNTIME_ARN"))
    ap.add_argument("--region", help="defaults to the region in the Runtime ARN")
    ap.add_argument("--project", default=os.environ.get("EVAL_IMAGE_BUILDER") or DEFAULT_PROJECT)
    ap.add_argument("--repository", default=os.environ.get("EVAL_ECR_REPOSITORY") or DEFAULT_REPOSITORY,
                    help=f"eval-only ECR repository (default {DEFAULT_REPOSITORY})")
    args = ap.parse_args()
    if not args.runtime_arn:
        ap.error("--runtime-arn or EVAL_RUNTIME_ARN is required")
    args.region = args.region or region_of(args.runtime_arn)
    commit = resolve(args.rev)
    log(f"building {args.rev} = {commit[:12]}")

    import boto3
    from botocore.config import Config
    retry = Config(retries={"mode": "adaptive", "max_attempts": 10})
    clients = (eval_runtime.client(args.region), boto3.client("ecr", region_name=args.region),
               boto3.client("s3", region_name=args.region),
               boto3.client("codebuild", region_name=args.region, config=retry),
               boto3.client("logs", region_name=args.region))
    uri = build_and_set(commit, args.runtime_arn, args.region, args.project, args.repository, clients)
    print(uri)
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
            f.write(f"image={uri}\ncommit={commit}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
