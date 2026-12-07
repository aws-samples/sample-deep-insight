"""build_image.py against fake ECR, S3, CodeBuild and AgentCore control clients."""
import types
import zipfile

import pytest

import build_image
import eval_runtime

EVAL_REPO = "111122223333.dkr.ecr.us-west-2.amazonaws.com/deep-insight-eval-runtime"
USERS_REPO = "111122223333.dkr.ecr.us-west-2.amazonaws.com/bedrock-agentcore-deep_insight_runtime_vpc"
COMMIT = "0123456789abcdef0123"
TAG = "eval-0123456789ab"


class NotFound(Exception):
    pass


class FakeEcr:
    exceptions = types.SimpleNamespace(ImageNotFoundException=NotFound, RepositoryNotFoundException=NotFound)

    def __init__(self, tags, repos=("deep-insight-eval-runtime",)):
        self.tags, self.repos = set(tags), set(repos)

    def describe_repositories(self, repositoryNames):
        if repositoryNames[0] not in self.repos:
            raise NotFound()
        return {"repositories": [{"repositoryUri": f"111122223333.dkr.ecr.us-west-2.amazonaws.com/{repositoryNames[0]}"}]}

    def describe_images(self, repositoryName, imageIds):
        if imageIds[0]["imageTag"] not in self.tags:
            raise NotFound()
        return {"imageDetails": [{"imageDigest": "sha256:new"}]}


class FakeS3:
    def __init__(self):
        self.uploads = []

    def upload_file(self, path, bucket, key):
        self.uploads.append((bucket, key))


class FakeCodeBuild:
    def __init__(self, statuses=("SUCCEEDED",)):
        self.statuses, self.started, self.stopped, self.polls = list(statuses), [], [], 0

    def start_build(self, **kw):
        self.started.append(kw)
        return {"build": {"id": "b-1"}}

    def batch_get_builds(self, ids):
        self.polls += 1
        status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        if status is None:
            return {"builds": []}  # empty answer: poll again
        return {"builds": [{"id": ids[0], "buildComplete": status != "IN_PROGRESS", "buildStatus": status, "logs": {}}]}

    def stop_build(self, id):
        self.stopped.append(id)


class FakeCtl:
    def __init__(self, name="deep_insight_eval_runtime", image=f"{USERS_REPO}@sha256:old", statuses=("READY",)):
        self.statuses = list(statuses)
        self.runtime = {"agentRuntimeName": name, "agentRuntimeVersion": "17", "agentRuntimeId": "rt-1",
                        "agentRuntimeArtifact": {"containerConfiguration": {"containerUri": image}},
                        "environmentVariables": {"S3_BUCKET_NAME": "bucket-x"}}

    def get_agent_runtime(self, agentRuntimeId):
        status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        return {**self.runtime, "status": status}


@pytest.fixture
def updates(monkeypatch):
    calls = []
    monkeypatch.setattr(eval_runtime, "pinned", lambda uri, region: uri.rsplit(":", 1)[0] + "@sha256:new")
    monkeypatch.setattr(eval_runtime.time, "sleep", lambda s: None)
    monkeypatch.setattr(build_image.time, "sleep", lambda s: None)

    def update(ctl, current, **changes):
        calls.append(changes)
        return {**current, "agentRuntimeVersion": "18"}

    monkeypatch.setattr(eval_runtime, "_update", update)
    monkeypatch.setattr(build_image, "source_zip", lambda dest, commit: dest.write_bytes(b"zip") and dest)
    return calls


def clients(ctl=None, tags=(), codebuild=None, repos=("deep-insight-eval-runtime",)):
    return (ctl or FakeCtl(), FakeEcr(tags, repos), FakeS3(), codebuild or FakeCodeBuild(), None)


def run(c):
    return build_image.build_and_set(COMMIT, "arn:x/rt-1", "us-west-2", "proj", "deep-insight-eval-runtime", c)


def test_builds_into_the_eval_repository_and_sets_the_pinned_image(updates):
    c = clients()
    uri = run(c)
    _, _, s3, cb, _ = c
    assert s3.uploads == [("bucket-x", f"eval-harness/image-sources/{TAG}.zip")]
    assert cb.started[0]["environmentVariablesOverride"] == [{"name": "IMAGE_TAG", "value": TAG, "type": "PLAINTEXT"}]
    assert uri == f"{EVAL_REPO}@sha256:new"  # the eval-only repository, not the users' one
    assert updates == [{"agentRuntimeArtifact": {"containerConfiguration": {"containerUri": uri}}}]


def test_missing_eval_repository_is_refused(updates):
    with pytest.raises(SystemExit, match="eval-image-builder.yaml"):
        run(clients(repos=()))
    assert updates == []


def test_existing_tag_skips_the_build(updates):
    c = clients(tags={TAG})
    run(c)
    _, _, s3, cb, _ = c
    assert s3.uploads == [] and cb.started == []
    assert len(updates) == 1


def test_same_digest_is_not_updated_again(updates):
    c = clients(ctl=FakeCtl(image=f"{EVAL_REPO}@sha256:new"), tags={TAG})
    assert run(c) == f"{EVAL_REPO}@sha256:new"
    assert updates == []


def test_waits_for_a_runtime_left_updating(updates):
    ctl = FakeCtl(statuses=["READY", "UPDATING", "UPDATING", "READY"])
    run(clients(ctl=ctl, tags={TAG}))
    assert ctl.statuses == ["READY"] and len(updates) == 1


def test_empty_poll_answers_are_retried(updates):
    cb = FakeCodeBuild(statuses=[None, "IN_PROGRESS", None, "SUCCEEDED"])
    run(clients(codebuild=cb))
    assert cb.polls == 4 and len(updates) == 1


def test_build_past_the_deadline_is_stopped(updates, monkeypatch):
    clock = iter(range(0, 10**6, 600))  # ten minutes per poll
    monkeypatch.setattr(build_image.time, "monotonic", lambda: next(clock))
    cb = FakeCodeBuild(statuses=["IN_PROGRESS"])
    with pytest.raises(SystemExit, match="stopped it"):
        run(clients(codebuild=cb))
    assert cb.stopped == ["b-1"] and updates == []


def test_failed_build_stops_before_the_runtime_changes(updates):
    with pytest.raises(SystemExit, match="FAILED"):
        run(clients(codebuild=FakeCodeBuild(statuses=["FAILED"])))
    assert updates == []


def test_refuses_the_users_runtime(updates):
    with pytest.raises(SystemExit, match="users' Runtime"):
        run(clients(ctl=FakeCtl(name=eval_runtime.USERS_NAME)))
    assert updates == []


def test_region_comes_from_the_runtime_arn():
    assert build_image.region_of("arn:aws:bedrock-agentcore:us-west-2:111122223333:runtime/rt-1") == "us-west-2"
    with pytest.raises(SystemExit):
        build_image.region_of("rt-1")


def test_tag_and_source_come_from_one_commit(tmp_path):
    head = build_image.resolve("HEAD")
    assert len(head) == 40 and build_image.image_tag(head) == f"eval-{head[:12]}"
    names = zipfile.ZipFile(build_image.source_zip(tmp_path / "s.zip", head)).namelist()
    assert "Dockerfile" in names and "agentcore_runtime.py" in names


def test_unknown_revision_is_refused():
    with pytest.raises(SystemExit, match="cannot resolve"):
        build_image.resolve("no-such-revision-xyz")
