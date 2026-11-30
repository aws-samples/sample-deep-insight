"""build_image.py against fake ECR, S3, CodeBuild and AgentCore control clients."""
import types

import pytest

import build_image
import eval_runtime

REPO = "111122223333.dkr.ecr.us-west-2.amazonaws.com/bedrock-agentcore-deep_insight_runtime_vpc"
COMMIT = "0123456789abcdef0123"
TAG = "eval-0123456789ab"


class NotFound(Exception):
    pass


class FakeEcr:
    exceptions = types.SimpleNamespace(ImageNotFoundException=NotFound)

    def __init__(self, tags):
        self.tags = set(tags)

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
    def __init__(self, status="SUCCEEDED"):
        self.status, self.started = status, []

    def start_build(self, **kw):
        self.started.append(kw)
        return {"build": {"id": "b-1"}}

    def batch_get_builds(self, ids):
        return {"builds": [{"id": ids[0], "buildComplete": True, "buildStatus": self.status, "logs": {}}]}


class FakeCtl:
    def __init__(self, name="deep_insight_eval_runtime", image=f"{REPO}@sha256:old"):
        self.runtime = {"agentRuntimeName": name, "agentRuntimeVersion": "17", "agentRuntimeId": "rt-1",
                        "agentRuntimeArtifact": {"containerConfiguration": {"containerUri": image}},
                        "environmentVariables": {"S3_BUCKET_NAME": "bucket-x"}}

    def get_agent_runtime(self, agentRuntimeId):
        return self.runtime


@pytest.fixture
def updates(monkeypatch):
    calls = []
    monkeypatch.setattr(eval_runtime, "pinned", lambda uri, region: uri.rsplit(":", 1)[0] + "@sha256:new")

    def update(ctl, current, **changes):
        calls.append(changes)
        return {**current, "agentRuntimeVersion": "18"}

    monkeypatch.setattr(eval_runtime, "_update", update)
    monkeypatch.setattr(build_image, "source_zip", lambda dest: dest.write_bytes(b"zip") and dest)
    return calls


def clients(ctl=None, tags=(), status="SUCCEEDED"):
    return (ctl or FakeCtl(), FakeEcr(tags), FakeS3(), FakeCodeBuild(status), None)


def test_builds_uploads_and_sets_pinned_image(updates):
    c = clients()
    uri = build_image.build_and_set(COMMIT, "arn:x/rt-1", "us-west-2", "proj", c)
    _, _, s3, cb, _ = c
    assert s3.uploads == [("bucket-x", f"eval-harness/image-sources/{TAG}.zip")]
    assert cb.started[0]["environmentVariablesOverride"] == [{"name": "IMAGE_TAG", "value": TAG, "type": "PLAINTEXT"}]
    assert cb.started[0]["sourceLocationOverride"] == f"bucket-x/eval-harness/image-sources/{TAG}.zip"
    assert uri == f"{REPO}@sha256:new"
    assert updates == [{"agentRuntimeArtifact": {"containerConfiguration": {"containerUri": uri}}}]


def test_existing_tag_skips_the_build(updates):
    c = clients(tags={TAG})
    build_image.build_and_set(COMMIT, "arn:x/rt-1", "us-west-2", "proj", c)
    _, _, s3, cb, _ = c
    assert s3.uploads == [] and cb.started == []
    assert len(updates) == 1


def test_same_digest_is_not_updated_again(updates):
    c = clients(ctl=FakeCtl(image=f"{REPO}@sha256:new"), tags={TAG})
    assert build_image.build_and_set(COMMIT, "arn:x/rt-1", "us-west-2", "proj", c) == f"{REPO}@sha256:new"
    assert updates == []


def test_failed_build_stops_before_the_runtime_changes(updates):
    with pytest.raises(SystemExit, match="FAILED"):
        build_image.build_and_set(COMMIT, "arn:x/rt-1", "us-west-2", "proj", clients(status="FAILED"))
    assert updates == []


def test_refuses_the_users_runtime(updates):
    with pytest.raises(SystemExit, match="users' Runtime"):
        build_image.build_and_set(COMMIT, "arn:x/rt-1", "us-west-2", "proj", clients(ctl=FakeCtl(name=eval_runtime.USERS_NAME)))
    assert updates == []


@pytest.mark.parametrize(("uri", "repo"), [
    (f"{REPO}:latest", REPO), (f"{REPO}@sha256:abc", REPO), (REPO, REPO),
    ("localhost:5000/repo:tag", "localhost:5000/repo"),
])
def test_repository_of(uri, repo):
    assert build_image.repository_of(uri) == repo


def test_source_zip_is_the_docker_context(tmp_path):
    import zipfile
    zip_path = build_image.source_zip(tmp_path / "s.zip")
    names = zipfile.ZipFile(zip_path).namelist()
    assert "Dockerfile" in names and "agentcore_runtime.py" in names


def test_region_comes_from_the_runtime_arn():
    assert build_image.region_of("arn:aws:bedrock-agentcore:us-west-2:111122223333:runtime/rt-1") == "us-west-2"
    with pytest.raises(SystemExit):
        build_image.region_of("rt-1")
