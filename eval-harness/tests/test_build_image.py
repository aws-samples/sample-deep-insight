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
NEW = f"{EVAL_REPO}@sha256:new"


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
    """One runtime with numbered versions and named endpoints; DEFAULT follows the latest version."""
    exceptions = types.SimpleNamespace(ResourceNotFoundException=NotFound)

    def __init__(self, name="deep_insight_eval_runtime", image=f"{USERS_REPO}@sha256:old", env=None, statuses=("READY",)):
        self.name = name
        self.env = env or {"S3_BUCKET_NAME": "bucket-x", "PLANNER_MODEL_ID": "m1"}
        self.versions = {"17": self._version("17", image, self.env)}
        self.endpoints = {}
        self.endpoint_updates = {}
        self.endpoint_calls = []
        self.statuses = list(statuses)

    def _version(self, v, image, env):
        return {"agentRuntimeName": self.name, "agentRuntimeVersion": v, "agentRuntimeId": "rt-1",
                "agentRuntimeArtifact": {"containerConfiguration": {"containerUri": image}},
                "environmentVariables": dict(env)}

    def latest(self):
        return self.versions[max(self.versions, key=int)]

    def add_version(self, image, env=None):
        v = str(int(self.latest()["agentRuntimeVersion"]) + 1)
        self.versions[v] = self._version(v, image, env or self.env)
        return self.versions[v]

    def get_agent_runtime(self, agentRuntimeId, agentRuntimeVersion=None):
        if agentRuntimeVersion:
            return {**self.versions[agentRuntimeVersion], "status": "READY"}
        status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        return {**self.latest(), "status": status}

    def get_agent_runtime_endpoint(self, agentRuntimeId, endpointName):
        if endpointName == "DEFAULT":
            return {"liveVersion": self.latest()["agentRuntimeVersion"], "status": "READY"}
        if endpointName not in self.endpoints:
            raise NotFound()
        pending = self.endpoint_updates.get(endpointName)
        if pending:  # an update in flight: UPDATING with the old liveVersion, then READY with the new one
            pending["polls"] -= 1
            if pending["polls"] >= 0:
                return {"liveVersion": self.endpoints[endpointName], "status": "UPDATING"}
            self.endpoints[endpointName] = pending["to"]
            del self.endpoint_updates[endpointName]
        return {"liveVersion": self.endpoints[endpointName], "status": "READY"}

    def create_agent_runtime_endpoint(self, agentRuntimeId, name, agentRuntimeVersion, **_):
        self.endpoint_calls.append(("create", name, agentRuntimeVersion))
        self.endpoints[name] = agentRuntimeVersion

    def update_agent_runtime_endpoint(self, agentRuntimeId, endpointName, agentRuntimeVersion, **_):
        self.endpoint_calls.append(("update", endpointName, agentRuntimeVersion))
        self.endpoints[endpointName] = agentRuntimeVersion


@pytest.fixture
def fakes(monkeypatch):
    """Patch pinning, runtime updates, sleeps and the source zip; returns the list of runtime updates."""
    updates = []
    monkeypatch.setattr(eval_runtime, "pinned", lambda uri, region: uri.rsplit(":", 1)[0] + "@sha256:new")
    monkeypatch.setattr(eval_runtime.time, "sleep", lambda s: None)
    monkeypatch.setattr(build_image.time, "sleep", lambda s: None)

    def update(ctl, current, **changes):
        updates.append(changes)
        # like eval_runtime._update: everything else is copied from the current version
        return ctl.add_version(changes["agentRuntimeArtifact"]["containerConfiguration"]["containerUri"],
                               env=current["environmentVariables"])

    monkeypatch.setattr(eval_runtime, "_update", update)
    monkeypatch.setattr(build_image, "source_zip", lambda dest, commit: dest.write_bytes(b"zip") and dest)
    return updates


def clients(ctl=None, tags=(), codebuild=None, repos=("deep-insight-eval-runtime",)):
    return (ctl or FakeCtl(), FakeEcr(tags, repos), FakeS3(), codebuild or FakeCodeBuild(), None)


def run(c, endpoint="candidate", commit=COMMIT):
    return build_image.build_and_serve(commit, "arn:x/rt-1", "us-west-2", "proj", "deep-insight-eval-runtime", endpoint, c)


def test_builds_into_the_eval_repository_and_creates_the_endpoint(fakes):
    c = clients()
    assert run(c) == (NEW, "18")  # the eval-only repository, not the users' one
    ctl, _, s3, cb, _ = c
    assert s3.uploads == [("bucket-x", f"eval-harness/image-sources/{TAG}.zip")]
    assert cb.started[0]["environmentVariablesOverride"] == [{"name": "IMAGE_TAG", "value": TAG, "type": "PLAINTEXT"}]
    assert len(fakes) == 1 and ctl.endpoint_calls == [("create", "candidate", "18")]


def test_missing_eval_repository_is_refused(fakes):
    with pytest.raises(SystemExit, match="eval-image-builder.yaml"):
        run(clients(repos=()))
    assert fakes == []


def test_existing_tag_skips_the_build(fakes):
    c = clients(tags={TAG})
    run(c)
    _, _, s3, cb, _ = c
    assert s3.uploads == [] and cb.started == []


def test_endpoint_already_serving_the_image_changes_nothing(fakes):
    ctl = FakeCtl()
    ctl.add_version(NEW)
    ctl.endpoints["baseline"] = "18"
    ctl.add_version(f"{EVAL_REPO}@sha256:other")  # a later candidate is the latest version
    assert run(clients(ctl=ctl, tags={TAG}), endpoint="baseline") == (NEW, "18")
    assert fakes == [] and ctl.endpoint_calls == []


def test_latest_version_is_reused_when_it_runs_the_image(fakes):
    ctl = FakeCtl(image=NEW)
    ctl.endpoints["candidate"] = "17"
    ctl.add_version(NEW, env={**ctl.env, "PLANNER_MODEL_ID": "m2"})  # v18: same image, new models
    ctl.env = ctl.latest()["environmentVariables"]
    assert run(clients(ctl=ctl, tags={TAG})) == (NEW, "18")
    assert fakes == [] and ctl.endpoint_calls == [("update", "candidate", "18")]


def test_changed_settings_make_a_new_version(fakes):
    ctl = FakeCtl()
    ctl.add_version(NEW)                                              # v18 has the image
    ctl.endpoints["candidate"] = "18"
    ctl.add_version(f"{EVAL_REPO}@sha256:old", env={**ctl.env, "PLANNER_MODEL_ID": "m2"})  # v19: new models
    assert run(clients(ctl=ctl, tags={TAG})) == (NEW, "20")
    assert ctl.versions["20"]["environmentVariables"]["PLANNER_MODEL_ID"] == "m2"
    assert ctl.endpoint_calls == [("update", "candidate", "20")]


def test_baseline_then_candidate_keep_their_own_versions(fakes, monkeypatch):
    monkeypatch.setattr(eval_runtime, "pinned", lambda uri, region: f"{EVAL_REPO}@sha256:{uri.rsplit(':', 1)[1]}")
    ctl = FakeCtl()
    c = clients(ctl=ctl, tags={"eval-aaaaaaaaaaaa", "eval-bbbbbbbbbbbb"})
    base = run(c, endpoint="baseline", commit="a" * 40)
    cand = run(c, endpoint="candidate", commit="b" * 40)
    assert base == (f"{EVAL_REPO}@sha256:eval-aaaaaaaaaaaa", "18") and cand == (f"{EVAL_REPO}@sha256:eval-bbbbbbbbbbbb", "19")
    assert ctl.endpoints == {"baseline": "18", "candidate": "19"}


def test_endpoint_mid_update_is_waited_for_before_deciding(fakes):
    """A cancelled run left `baseline` UPDATING from v18 (this image) to v19 (another one):
    reading liveVersion=18 then would skip, and the baseline would later run v19."""
    ctl = FakeCtl()
    ctl.add_version(NEW)                                   # v18: this image
    ctl.add_version(f"{EVAL_REPO}@sha256:other")           # v19: some other image
    ctl.endpoints["baseline"] = "18"
    ctl.endpoint_updates["baseline"] = {"to": "19", "polls": 2}
    # after the update lands the endpoint serves v19, so it is moved to a version with this image
    assert run(clients(ctl=ctl, tags={TAG}), endpoint="baseline") == (NEW, "20")
    assert eval_runtime.image(ctl.versions["20"]) == NEW
    assert ctl.endpoint_calls == [("update", "baseline", "20")]  # not skipped on the stale liveVersion


def test_default_endpoint_only_updates_the_runtime(fakes):
    ctl = FakeCtl()
    assert run(clients(ctl=ctl, tags={TAG}), endpoint="DEFAULT") == (NEW, "18")
    assert ctl.endpoint_calls == []


def test_waits_for_a_runtime_left_updating(fakes):
    # the first read is the users'-Runtime check; then UPDATING twice before READY
    ctl = FakeCtl(statuses=["READY", "UPDATING", "UPDATING", "READY"])
    run(clients(ctl=ctl, tags={TAG}))
    assert ctl.statuses == ["READY"] and len(fakes) == 1


def test_empty_poll_answers_are_retried(fakes):
    cb = FakeCodeBuild(statuses=[None, "IN_PROGRESS", None, "SUCCEEDED"])
    run(clients(codebuild=cb))
    assert cb.polls == 4 and len(fakes) == 1


def test_build_past_the_deadline_is_stopped(fakes, monkeypatch):
    clock = iter(range(0, 10**6, 600))  # ten minutes per poll
    monkeypatch.setattr(build_image.time, "monotonic", lambda: next(clock))
    cb = FakeCodeBuild(statuses=["IN_PROGRESS"])
    with pytest.raises(SystemExit, match="stopped it"):
        run(clients(codebuild=cb))
    assert cb.stopped == ["b-1"] and fakes == []


def test_failed_build_stops_before_the_runtime_changes(fakes):
    with pytest.raises(SystemExit, match="FAILED"):
        run(clients(codebuild=FakeCodeBuild(statuses=["FAILED"])))
    assert fakes == []


def test_refuses_the_users_runtime(fakes):
    with pytest.raises(SystemExit, match="users' Runtime"):
        run(clients(ctl=FakeCtl(name=eval_runtime.USERS_NAME)))
    assert fakes == []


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
