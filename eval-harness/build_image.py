"""Build managed-agentcore/ at a git revision and serve it from an endpoint of the evaluation Runtime.

    python build_image.py [--rev HEAD] [--endpoint candidate] [--runtime-arn ARN] [--region R]

Used by the `analysis` job (eval-harness/CI.md) before run_eval.py. CI calls it
twice on the one evaluation Runtime: `--rev HEAD^1 --endpoint baseline` (the
base side of the pull request's merge commit) and `--rev HEAD --endpoint
candidate` (the merge commit itself), then runs the same scenario on both
endpoints.

1. The tag is `eval-<first 12 characters of the commit>`, in the repository
   the evaluation Runtime already pulls from.
2. If ECR already has that tag, the build is skipped (same commit, e.g. an
   unchanged base branch, or the label re-added).
3. Otherwise `git archive` zips managed-agentcore/ at that revision, the zip
   goes to s3://<Runtime bucket>/eval-harness/image-sources/<tag>.zip, and the
   CodeBuild project from infra/eval-image-builder.yaml builds and pushes it.
   That project only pushes `eval-*` tags, never `latest`.
4. The endpoint is pointed at a Runtime version running that image, pinned by
   digest:
   - if the endpoint already serves that digest with the Runtime's current
     settings (environment variables), nothing changes;
   - otherwise the latest version is used if it runs that digest, else a new
     version is created (eval_runtime.py's update), and the endpoint is
     created or updated to it.
   With `--endpoint DEFAULT` only step 4's runtime update applies, since
   DEFAULT always follows the latest version.

Prints the pinned image URI and writes `image=<uri>` and `version=<n>` to
$GITHUB_OUTPUT. Refuses to touch the Runtime that serves users.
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


def source_zip(dest, commit):
    """managed-agentcore/ at the commit, the Docker build context (its .dockerignore still applies)."""
    subprocess.run(["git", "archive", "--format=zip", "-o", str(dest), f"{commit}:managed-agentcore"],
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


def get_endpoint(ctl, runtime_id, endpoint):
    try:
        return ctl.get_agent_runtime_endpoint(agentRuntimeId=runtime_id, endpointName=endpoint)
    except ctl.exceptions.ResourceNotFoundException:
        return None


def endpoint_serves(ctl, runtime_id, endpoint, pinned, env):
    """The endpoint's version if it already runs `pinned` with these environment variables, else None."""
    ep = get_endpoint(ctl, runtime_id, endpoint)
    version = (ep or {}).get("liveVersion")
    if not version:
        return None
    r = ctl.get_agent_runtime(agentRuntimeId=runtime_id, agentRuntimeVersion=version)
    if eval_runtime.image(r) == pinned and (r.get("environmentVariables") or {}) == env:
        return version
    return None


def version_running(ctl, latest, pinned):
    """A version running `pinned` with the latest settings: the latest itself, or a new one."""
    if eval_runtime.image(latest) == pinned:
        return latest["agentRuntimeVersion"]
    updated = eval_runtime._update(ctl, latest, agentRuntimeArtifact={"containerConfiguration": {"containerUri": pinned}})
    log(f"{updated['agentRuntimeName']} v{updated['agentRuntimeVersion']} created with {pinned}")
    return updated["agentRuntimeVersion"]


def point_endpoint(ctl, runtime_id, endpoint, version, timeout_s=600, poll_s=5):
    if get_endpoint(ctl, runtime_id, endpoint) is None:
        ctl.create_agent_runtime_endpoint(agentRuntimeId=runtime_id, name=endpoint, agentRuntimeVersion=version,
                                          description="eval-harness (build_image.py)")
    else:
        ctl.update_agent_runtime_endpoint(agentRuntimeId=runtime_id, endpointName=endpoint, agentRuntimeVersion=version)
    deadline = time.monotonic() + timeout_s
    while True:
        ep = get_endpoint(ctl, runtime_id, endpoint) or {}
        if ep.get("status") == "READY" and ep.get("liveVersion") == version:
            return
        if str(ep.get("status", "")).endswith("FAILED") or time.monotonic() > deadline:
            raise SystemExit(f"endpoint {endpoint} is {ep.get('status')} (live v{ep.get('liveVersion')}, wanted v{version})")
        time.sleep(poll_s)


def serve(ctl, runtime_id, image_uri, region, endpoint):
    """Make `endpoint` serve the image; returns (pinned image, version)."""
    pinned = eval_runtime.pinned(image_uri, region)
    latest = ctl.get_agent_runtime(agentRuntimeId=runtime_id)
    name = latest["agentRuntimeName"]
    if endpoint == "DEFAULT":
        version = version_running(ctl, latest, pinned)
    else:
        version = endpoint_serves(ctl, runtime_id, endpoint, pinned, latest.get("environmentVariables") or {})
        if version:
            log(f"{name} endpoint {endpoint} already serves v{version} with {pinned}")
            return pinned, version
        version = version_running(ctl, latest, pinned)
        point_endpoint(ctl, runtime_id, endpoint, version)
    log(f"{name} endpoint {endpoint} → v{version} ({pinned})")
    return pinned, version


def build_and_serve(commit, runtime_arn, region, project, endpoint, clients):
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
            s3.upload_file(str(source_zip(Path(tmp) / "source.zip", commit)), bucket, key)
        log(f"source uploaded to s3://{bucket}/{key}")
        run_build(codebuild, logs, project, bucket, key, tag)
    return serve(ctl, runtime_id, f"{repo}:{tag}", region, endpoint)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--rev", default="HEAD", help="git revision whose managed-agentcore/ is built (default HEAD)")
    ap.add_argument("--endpoint", default="DEFAULT", help="runtime endpoint that serves the image (default DEFAULT)")
    ap.add_argument("--runtime-arn", default=os.environ.get("EVAL_RUNTIME_ARN"))
    ap.add_argument("--region", help="defaults to the region in the Runtime ARN")
    ap.add_argument("--project", default=os.environ.get("EVAL_IMAGE_BUILDER") or DEFAULT_PROJECT)
    args = ap.parse_args()
    if not args.runtime_arn:
        ap.error("--runtime-arn or EVAL_RUNTIME_ARN is required")
    args.region = args.region or region_of(args.runtime_arn)
    commit = resolve(args.rev)
    log(f"building {args.rev} = {commit[:12]} for endpoint {args.endpoint}")

    import boto3
    clients = (eval_runtime.client(args.region), boto3.client("ecr", region_name=args.region),
               boto3.client("s3", region_name=args.region), boto3.client("codebuild", region_name=args.region),
               boto3.client("logs", region_name=args.region))
    uri, version = build_and_serve(commit, args.runtime_arn, args.region, args.project, args.endpoint, clients)
    print(uri)
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
            f.write(f"image={uri}\nversion={version}\ncommit={commit}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
