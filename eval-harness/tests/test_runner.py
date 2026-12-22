"""run_eval.py and compare.py against a fake runtime stream and a fake S3."""
import hashlib
import json
import shutil
import types
from datetime import datetime, timezone
from pathlib import Path

import pytest
from botocore.exceptions import ClientError

import compare
import run_eval
from fixtures import make_run
from grade import load_scenario


def sse(ev):
    return f"data: {json.dumps(ev, ensure_ascii=False)}".encode()


class FakeAgentCore:
    def __init__(self, events):
        self.events = events
        self.payload = None

    def invoke_agent_runtime(self, **kw):
        self.kw = kw
        self.payload = json.loads(kw["payload"])
        lines = [sse(e) for e in self.events] + [b""]
        return {"response": types.SimpleNamespace(iter_lines=lambda chunk_size=1: iter(lines))}


class FakeS3:
    """Serves one session folder built by make_run, records feedback uploads."""
    def __init__(self, session_dir, session_id):
        self.session_dir, self.session_id = Path(session_dir), session_id
        self.feedback, self.uploads = [], []
        self.objects = {}  # key -> ETag (MD5 of the bytes, as for a single-part upload)

    def upload_file(self, path, bucket, key):
        self.uploads.append((Path(path).name, bucket, key))
        self.objects[key] = hashlib.md5(Path(path).read_bytes()).hexdigest()

    def head_object(self, Bucket, Key):
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "404"}}, "HeadObject")
        return {"ETag": f'"{self.objects[Key]}"'}

    def put_object(self, Bucket, Key, Body, **_):
        self.feedback.append((Bucket, Key, json.loads(Body)))

    def get_paginator(self, _):
        files = [p for p in self.session_dir.rglob("*") if p.is_file()]
        prefix = f"{run_eval.SESSIONS_PREFIX}{self.session_id}/"
        contents = [{"Key": prefix + str(p.relative_to(self.session_dir)), "LastModified": datetime.now(timezone.utc)} for p in files]
        return types.SimpleNamespace(paginate=lambda **kw: [{"Contents": [c for c in contents if c["Key"].startswith(kw["Prefix"])]}])

    def download_file(self, bucket, key, dest):
        rel = key.split(f"{self.session_id}/", 1)[1]
        shutil.copy(self.session_dir / rel, dest)


def events(n_reviews, session_id="sess-1"):
    out = []
    for i in range(n_reviews):
        out.append({"type": "plan_review_request", "request_id": "req-1", "revision_count": i,
                    "feedback_s3_path": "s3://bucket-x/deep-insight/feedback/req-1.json"})
    out += [
        {"event_type": "usage_metadata", "agent_name": "planner", "model_id": "global.anthropic.claude-opus-5-5",
         "input_tokens": 1000, "output_tokens": 200, "cache_read_input_tokens": 3000, "cache_write_input_tokens": 0},
        {"event_type": "usage_metadata", "agent_name": "planner", "model_id": "global.anthropic.claude-opus-5-5",
         "input_tokens": 500, "output_tokens": 100},
        {"type": "workflow_complete", "session_id": session_id},
        {"type": "should_not_be_read"},
    ]
    return out


def run(tmp_path, scenario_name, n_reviews, reported_session="sess-1", fallback=False,
        job_status="Success", no_grade=False, session_id=None, qualifier="DEFAULT"):
    session = make_run.make_clean_run(tmp_path / "session")
    if job_status is not None:  # the runtime writes it before releasing workflow_complete
        (session / "output").mkdir(exist_ok=True)
        (session / "output" / "job_status.json").write_text(json.dumps({"status": job_status}))
    s3 = FakeS3(session, "sess-1")
    agentcore = FakeAgentCore(events(n_reviews, reported_session))
    args = types.SimpleNamespace(tag="t", runtime_arn="arn:x", bucket="bucket-x", timeout=60, allow_session_fallback=fallback,
                                 no_grade=no_grade, session_id=session_id, qualifier=qualifier)
    run_dir = tmp_path / "eval_results" / "t" / "r1"
    scenario = load_scenario(scenario_name)
    if not session_id:
        scenario["data_directory"] = run_eval.upload_data(s3, args.bucket, scenario_name, scenario["upload"])
    meta, scores = run_eval.run_once(args, scenario_name, scenario, run_dir, (agentcore, s3))
    return meta, scores, s3, agentcore, run_dir


def test_auto_approve_and_scoring(tmp_path):
    meta, scores, s3, agentcore, run_dir = run(tmp_path, "jungle_market_simple", n_reviews=1)
    assert agentcore.payload["data_directory"] == "s3://bucket-x/uploads/eval-jungle-market-simple/"
    # only the listed files go up, nothing else next to the CSV
    assert sorted(name for name, *_ in s3.uploads) == ["column_definitions.json", "jungle-market-sales.csv"]
    assert s3.feedback == [("bucket-x", "deep-insight/feedback/req-1.json", s3.feedback[0][2])]
    assert s3.feedback[0][2]["approved"] is True
    assert meta["status"] == "completed" and meta["session_id"] == "sess-1"
    assert meta["agent_calls"] == {"planner": 2}  # one usage event per invocation
    usage = json.loads((run_dir / "usage.json").read_text())["by_agent"]["planner"]
    assert usage["input"] == 1500 and usage["cache_read"] == 3000
    assert scores["core_pass"], scores["core_fail_reasons"]
    assert scores["cache_hit_rate"] == 3000 / 4500
    assert "should_not_be_read" not in (run_dir / "events.jsonl").read_text()
    # debug/ came down with the session and was graded
    assert scores["code_executions"] == 2 and scores["code_exec_failed"] == 1
    assert scores["code_exec_fail_causes"] == {"missing_file": 1}


def test_scripted_revision_then_approve(tmp_path):
    meta, _, s3, _, _ = run(tmp_path, "jungle_market_revision", n_reviews=2)
    first, second = (f[2] for f in s3.feedback)
    assert first["approved"] is False and "도시별" in first["feedback"]
    assert second["approved"] is True
    assert meta["plan_revisions"] == 1


def test_unreported_session_is_not_guessed(tmp_path):
    """No session_id from the runtime → fail as session_unresolved (used to grade the newest S3 session)."""
    meta, scores, *_ = run(tmp_path, "jungle_market_simple", n_reviews=1, reported_session="")
    assert meta["status"] == "session_unresolved" and meta["artifact_files"] == 0
    assert not scores["core_pass"] and scores["core_fail_reasons"][0] == "status"


def test_session_fallback_is_opt_in_and_flagged(tmp_path):
    meta, scores, *_ = run(tmp_path, "jungle_market_simple", n_reviews=1, reported_session="", fallback=True)
    assert meta["session_id"] == "sess-1" and meta["session_id_source"] == "s3_newest_after_start"
    assert "another run" in scores["warning"]


@pytest.mark.parametrize(("written", "status"), [("Failed", "job_status_failed"), (None, "job_status_missing")])
def test_completed_needs_job_status_success(tmp_path, written, status):
    """workflow_complete alone is not enough: the session's job_status.json must say Success."""
    meta, scores, *_ = run(tmp_path, "jungle_market_simple", n_reviews=1, job_status=written)
    assert meta["status"] == status and meta["job_status"] == written
    assert not scores["core_pass"] and scores["core_fail_reasons"][0] == "status"


def test_no_grade_downloads_but_does_not_grade(tmp_path):
    meta, scores, _, _, run_dir = run(tmp_path, "jungle_market_simple", n_reviews=1, no_grade=True)
    assert scores is None and not (run_dir / "scores.json").exists()
    assert meta["status"] == "completed" and meta["job_status"] == "Success" and meta["artifact_files"] > 0
    assert json.loads((run_dir / "run.json").read_text())["status"] == "completed"
    assert (run_dir / "artifacts" / "citations.json").is_file()


def test_invokes_the_given_endpoint_and_records_the_session_uri(tmp_path):
    meta, _, _, agentcore, _ = run(tmp_path, "jungle_market_simple", n_reviews=1, no_grade=True, qualifier="baseline")
    assert agentcore.kw["qualifier"] == "baseline"
    assert meta["session_s3_uri"] == f"s3://bucket-x/{run_eval.SESSIONS_PREFIX}sess-1/"
    assert meta["session_s3_key"] == f"{run_eval.SESSIONS_PREFIX}sess-1/"


def test_session_id_downloads_without_invoking(tmp_path):
    meta, scores, s3, agentcore, _ = run(tmp_path, "jungle_market_simple", n_reviews=1, session_id="sess-1")
    assert agentcore.payload is None and s3.uploads == [] and s3.feedback == []
    assert meta["status"] == "completed" and meta["session_id_source"] == "given"
    assert scores["core_pass"], scores["core_fail_reasons"]


def test_regrade_records_no_duration_or_usage(tmp_path):
    meta, _, _, _, run_dir = run(tmp_path, "jungle_market_simple", n_reviews=1, session_id="sess-1", no_grade=True)
    assert meta["duration_s"] is None and not (run_dir / "usage.json").exists()


def test_failed_download_is_not_reported_as_missing_job_status(tmp_path, monkeypatch):
    monkeypatch.setattr(run_eval, "download_session", lambda *a: (_ for _ in ()).throw(OSError("AccessDenied")))
    meta, *_ = run(tmp_path, "jungle_market_simple", n_reviews=1, no_grade=True)
    assert meta["status"] == "download_failed" and "AccessDenied" in meta["artifact_error"]


def test_scenario_without_data_fails_before_invoking(tmp_path):
    session = make_run.make_clean_run(tmp_path / "session")
    agentcore = FakeAgentCore(events(1))
    args = types.SimpleNamespace(tag="t", runtime_arn="arn:x", bucket="bucket-x", timeout=60, allow_session_fallback=False,
                                 no_grade=True, session_id=None)
    scenario = load_scenario("jungle_market_simple")  # no data_directory: upload_data was not called
    with pytest.raises(SystemExit, match="no data_directory"):
        run_eval.run_once(args, "jungle_market_simple", scenario, tmp_path / "r", (agentcore, FakeS3(session, "sess-1")))
    assert agentcore.payload is None


def test_unchanged_data_is_not_uploaded_again(tmp_path):
    s3 = FakeS3(tmp_path, "sess-1")
    files = load_scenario("jungle_market_simple")["upload"]
    first = run_eval.upload_data(s3, "bucket-x", "jungle_market_simple", files)
    assert len(s3.uploads) == 2
    assert run_eval.upload_data(s3, "bucket-x", "jungle_market_simple", files) == first
    assert len(s3.uploads) == 2  # same bytes already in S3
    s3.objects[next(iter(s3.objects))] = "stale"
    run_eval.upload_data(s3, "bucket-x", "jungle_market_simple", files)
    assert len(s3.uploads) == 3  # only the changed file goes up


def _tag(tmp_path, tag, rows, configs=None):
    for i, scores in enumerate(rows):
        d = tmp_path / tag / f"jungle_market-x-{i}"
        d.mkdir(parents=True)
        (d / "run.json").write_text(json.dumps({"scenario": "jungle_market"}))
        (d / "scores.json").write_text(json.dumps({"scores": scores}))
        if configs:
            (d / "config.json").write_text(json.dumps(configs[i]))
    return str(tmp_path / tag)


def _table(tmp_path, tags):
    return compare.table("jungle_market", tags, {t: [s for _, s in compare.load_runs(t)] for t in tags})


def _row(text, label):
    return next(l for l in text.splitlines() if l.startswith(f"| {label}"))


def test_compare_flags_clear_regression_only(tmp_path):
    base = _tag(tmp_path, "base", [{"recompute_supported": 12, "cost_usd": 4.0 + i * 0.1, "core_pass": True} for i in range(5)])
    cand = _tag(tmp_path, "cand", [{"recompute_supported": 3, "cost_usd": 4.0 + i * 0.1, "core_pass": True} for i in range(5)])
    text = _table(tmp_path, [base, cand])
    assert "▼ worse" in _row(text, "calculations recomputed")   # 12 → 3 on every run
    cost = _row(text, "cost")
    assert "▼" not in cost and "▲" not in cost                   # same costs


def test_two_of_three_to_three_of_three_is_not_flagged(tmp_path):
    """The old rule called 67% → 100% better; with n=3 that can be luck."""
    base = _tag(tmp_path, "base", [{"core_pass": v} for v in (True, True, False)])
    cand = _tag(tmp_path, "cand", [{"core_pass": True} for _ in range(3)])
    text = _table(tmp_path, [base, cand])
    row = _row(text, "core pass rate")
    assert "67% [21–94%] (2/3)" in row and "100% [44–100%] (3/3)" in row
    assert "▲" not in row
    assert "Fewer than 5 runs" in text
    assert "k=2 33%" in _row(text, "pass^k")                     # C(2,2)/C(3,2)


def test_pass_k_and_wilson():
    assert compare.pass_k([1, 1, 0]) == pytest.approx([2 / 3, 1 / 3, 0.0])
    lo, hi = compare.wilson(3, 3)
    assert round(lo, 2) == 0.44 and hi == 1.0


def test_mixed_configs_within_a_tag_are_flagged(tmp_path):
    cfg = lambda sha: {"git_sha": sha, "runtime_version": "5", "models": {"CODER_MODEL_ID": "global.anthropic.claude-sonnet-5"}}
    base = _tag(tmp_path, "base", [{"core_pass": True}] * 2, configs=[cfg("aaaaaaa1"), cfg("bbbbbbb2")])
    text = _table(tmp_path, [base])
    assert "mixes 2 configurations" in text


def test_constant_series_with_three_runs_are_not_flagged(tmp_path):
    """With n=3, (0,0,0) vs (1,1,1) bootstraps to a zero-width interval; that isn't evidence of a change."""
    base = _tag(tmp_path, "base", [{"core_pass": False, "recompute_supported": 0} for _ in range(3)])
    cand = _tag(tmp_path, "cand", [{"core_pass": True, "recompute_supported": 1} for _ in range(3)])
    text = _table(tmp_path, [base, cand])
    assert "▲" not in _row(text, "core pass rate") and "▲" not in _row(text, "calculations recomputed")
    assert "shown without ▲/▼" in text


def test_constant_series_with_five_runs_are_flagged(tmp_path):
    base = _tag(tmp_path, "base5", [{"recompute_supported": 0} for _ in range(5)])
    cand = _tag(tmp_path, "cand5", [{"recompute_supported": 1} for _ in range(5)])
    assert "▲ better" in _row(_table(tmp_path, [base, cand]), "calculations recomputed")


def test_test_scenarios_need_allow_test():
    scenarios = {n: load_scenario(n) for n in ("jungle_market_simple", "moon_market_kr")}
    assert "moon_market_kr is a test scenario" in run_eval.refuse_test_split(scenarios, allow_test=False)
    assert run_eval.refuse_test_split(scenarios, allow_test=True) is None
    assert run_eval.refuse_test_split({"yummy_food_kr": load_scenario("yummy_food_kr")}, allow_test=False) is None


def test_compare_reports_dev_and_test_apart(tmp_path, monkeypatch, capsys):
    tag = tmp_path / "t"
    for i, (sc, ok) in enumerate([("jungle_market", True), ("yummy_food_kr", False), ("moon_market_kr", True)]):
        d = tag / f"{sc}-x-{i}"
        d.mkdir(parents=True)
        (d / "run.json").write_text(json.dumps({"scenario": sc}))       # no split recorded: taken from scenarios.yaml
        (d / "scores.json").write_text(json.dumps({"scores": {"core_pass": ok}}))
    monkeypatch.setattr("sys.argv", ["compare.py", str(tag)])
    compare.main()
    out = capsys.readouterr().out
    dev, test = out.split("## Test scenarios")
    assert "pooled over jungle_market, yummy_food_kr" in dev and "50% [" in dev and "moon_market_kr" not in dev
    assert "### moon_market_kr" in test and "100% [" in test and "jungle_market" not in test
    monkeypatch.setattr("sys.argv", ["compare.py", str(tag), "--split", "dev"])
    compare.main()
    assert "Test scenarios" not in capsys.readouterr().out


class _Ctl:
    def __init__(self, endpoint_fails):
        self.endpoint_fails = endpoint_fails

    def get_agent_runtime_endpoint(self, **kw):
        if self.endpoint_fails:
            raise RuntimeError("AccessDenied")
        return {"liveVersion": "7"}

    def get_agent_runtime(self, agentRuntimeId, agentRuntimeVersion=None):
        return {"agentRuntimeVersion": agentRuntimeVersion or "9",
                "agentRuntimeArtifact": {"containerConfiguration": {"containerUri": "repo@sha256:x"}},
                "environmentVariables": {"PLANNER_MODEL_ID": "m1"}}


@pytest.mark.parametrize(("fails", "version"), [(False, "7"), (True, "9")])
def test_runtime_config_keeps_the_version_when_the_endpoint_lookup_fails(monkeypatch, fails, version):
    monkeypatch.setattr(run_eval.boto3, "client", lambda *a, **k: _Ctl(fails))
    cfg = run_eval.runtime_config("us-west-2", "arn:x/rt-1", "baseline")
    assert cfg["runtime_version"] == version and cfg["models"] == {"PLANNER_MODEL_ID": "m1"}
    assert ("endpoint_error" in cfg) == fails


def test_archive_copies_the_session_and_run_files(tmp_path):
    """--archive-key: the session goes S3-to-S3 to <key>session/, the run's files next to it; the original stays."""
    meta, _, s3, _, run_dir = run(tmp_path, "jungle_market_simple", n_reviews=1, no_grade=True)
    (run_dir / "config.json").write_text("{}")
    copies = []
    s3.copy_object = lambda CopySource, Bucket, Key: copies.append((CopySource["Key"], Bucket, Key))
    key = "eval-harness/runs/20261201-011023-pr178/candidate/1/"
    run_eval.keep_copy(s3, "bucket-x", meta, run_dir, key)
    assert copies and all(b == "bucket-x" and k.startswith(key + "session/") for _, b, k in copies)
    assert (f"{run_eval.SESSIONS_PREFIX}sess-1/output/job_status.json", "bucket-x", key + "session/output/job_status.json") in copies
    uploaded = {k for _, _, k in s3.uploads if k.startswith(key)}
    assert {key + "run.json", key + "config.json", key + "usage.json", key + "events.jsonl"} <= uploaded
    assert json.loads((run_dir / "run.json").read_text())["archive_s3_key"] == key


def test_failed_archive_is_recorded_not_raised(tmp_path):
    meta, _, s3, _, run_dir = run(tmp_path, "jungle_market_simple", n_reviews=1, no_grade=True)

    def denied(*a, **k):
        raise ClientError({"Error": {"Code": "AccessDenied"}}, "CopyObject")
    s3.copy_object = denied
    run_eval.keep_copy(s3, "bucket-x", meta, run_dir, "eval-harness/runs/x/baseline/1")
    saved = json.loads((run_dir / "run.json").read_text())
    assert "archive_s3_key" not in saved and "AccessDenied" in saved["archive_error"]
