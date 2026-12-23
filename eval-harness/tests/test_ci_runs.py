"""ci_runs.py (n sessions per side), ci_gate.py (hard failures) and ci_summary.py."""
import json
import threading
import time
import types

import ci_gate
import ci_runs
import ci_summary


def args(**kw):
    base = dict(scenario="jungle_market_simple", timeout=3000, baseline_commit="a" * 40, candidate_commit="b" * 40,
                baseline_session_id=None, candidate_session_id=None, archive_prefix="eval-harness/runs/x-pr1/")
    return types.SimpleNamespace(**{**base, **kw})


def test_plan_pairs_baseline_and_candidate():
    assert ci_runs.plan(2) == [("baseline", 1), ("candidate", 1), ("baseline", 2), ("candidate", 2)]


def test_command_uses_the_side_endpoint_its_number_and_archive_key():
    cmd = ci_runs.command(args(), "candidate", 2)
    joined = " ".join(cmd)
    assert "--qualifier candidate" in joined and "--tag ci/candidate" in joined
    assert "--repeat 1 --first-repeat 2" in joined and "--code-commit " + "b" * 40 in joined
    assert cmd[cmd.index("--archive-key") + 1] == "eval-harness/runs/x-pr1/candidate/2/"
    assert "--session-id" not in cmd


def test_command_passes_a_session_to_regrade():
    cmd = ci_runs.command(args(baseline_session_id="s-1", archive_prefix=None), "baseline", 1)
    assert cmd[cmd.index("--session-id") + 1] == "s-1" and "--archive-key" not in cmd


def test_run_all_keeps_to_the_parallel_limit_and_runs_everything():
    running, peak, lock = [0], [0], threading.Lock()

    def runner(job, cmd):
        with lock:
            running[0] += 1
            peak[0] = max(peak[0], running[0])
        time.sleep(0.02)
        with lock:
            running[0] -= 1
        return 0 if job != ("baseline", 2) else 3

    jobs = [(j, []) for j in ci_runs.plan(3)]
    results = ci_runs.run_all(jobs, 2, runner)
    assert peak[0] == 2 and len(results) == 6 and results[("baseline", 2)] == 3


def test_a_crashing_session_is_a_failed_session():
    def runner(job, cmd):
        if job == ("candidate", 1):
            raise OSError("no python")
        return 0
    results = ci_runs.run_all([(j, []) for j in ci_runs.plan(1)], 2, runner)
    assert results == {("baseline", 1): 0, ("candidate", 1): 1}


def test_smoke_needs_every_session_compare_needs_one_per_side():
    one_failed = {("baseline", 1): 0, ("candidate", 1): 1}
    assert ci_runs.exit_code(one_failed, 1) == 1
    some = {("baseline", 1): 0, ("candidate", 1): 1, ("baseline", 2): 1, ("candidate", 2): 0}
    assert ci_runs.exit_code(some, 2) == 0
    no_candidate = {("baseline", 1): 0, ("candidate", 1): 1, ("baseline", 2): 0, ("candidate", 2): 1}
    assert ci_runs.exit_code(no_candidate, 2) == 1


def write_run(side_dir, name, run=None, scores=None, cfg=None):
    d = side_dir / name
    d.mkdir(parents=True)
    (d / "run.json").write_text(json.dumps({"scenario": "jungle_market_simple", "status": "completed",
                                            "job_status": "Success", "duration_s": 600, **(run or {})}))
    (d / "config.json").write_text(json.dumps({"qualifier": side_dir.name, **(cfg or {})}))
    if scores is not None:
        (d / "scores.json").write_text(json.dumps({"scores": scores}))
    return d


OK = {"core_pass": False, "all_required_ok": True, "broken_citation_refs": 0, "cost_usd": 2.0,
      "core_fail_reasons": ["match_rate"]}


def test_gate_problems_by_kind(tmp_path):
    ok = write_run(tmp_path, "r-1", scores=OK)                          # core_pass false alone is not a problem
    assert ci_gate.problems(ok) == []
    broken = write_run(tmp_path, "r-2", scores={**OK, "broken_citation_refs": 2})
    assert ci_gate.problems(broken) == [("output", "2 broken [n] references")]
    failed = write_run(tmp_path, "r-3", run={"status": "timeout", "job_status": None}, scores=OK)
    assert [k for k, _ in ci_gate.problems(failed)] == ["run", "run"]
    assert ci_gate.problems(write_run(tmp_path, "r-4")) == [("run", "not graded")]
    wrong = write_run(tmp_path, "r-5", scores={**OK, "factcheck_wrong_confirmed": 3, "factcheck_wrong_ids": ["total_revenue"],
                                                "required_facts_missing": ["total_revenue"]})
    assert ci_gate.problems(wrong) == [("facts", "wrong facts: total_revenue"),
                                       ("facts", "required facts not stated correctly: total_revenue")]
    skipped = write_run(tmp_path, "r-6", scores={**OK, "factcheck_skipped": True})  # no grader role: not a failure
    assert ci_gate.problems(skipped) == []


def test_gate_modes(tmp_path, monkeypatch, capsys):
    side = tmp_path / "candidate"
    write_run(side, "r-1", scores=OK)
    write_run(side, "r-2", run={"status": "timeout"}, scores=OK)
    for mode, rc in (("smoke", 1), ("compare", 0)):          # an unfinished session is a failed sample in compare
        monkeypatch.setattr("sys.argv", ["ci_gate.py", str(side), "--mode", mode])
        assert ci_gate.main() == rc
    write_run(side, "r-3", scores={**OK, "factcheck_wrong_confirmed": 1, "factcheck_wrong_ids": ["avg_order_value"]})
    reason = tmp_path / "reason.txt"
    monkeypatch.setattr("sys.argv", ["ci_gate.py", str(side), "--mode", "compare", "--reason-file", str(reason)])
    assert ci_gate.main() == 1                               # a wrong fact fails compare too
    assert reason.read_text().strip() == "wrong facts: avg_order_value"
    assert "1/3 candidate runs without problems" in capsys.readouterr().out


def test_summary_one_session_per_side(tmp_path, monkeypatch, capsys):
    for side in ("baseline", "candidate"):
        write_run(tmp_path / side, "r-1", run={"session_id": f"{side}-s", "artifact_files": 9,
                                                "archive_s3_key": f"eval-harness/runs/x-pr1/{side}/1/"}, scores=OK)
    monkeypatch.setattr("sys.argv", ["ci_summary.py", str(tmp_path / "baseline"), str(tmp_path / "candidate")])
    ci_summary.main()
    out = capsys.readouterr().out
    assert "| Session | baseline-s | candidate-s |" in out
    assert "| S3 copy | `eval-harness/runs/x-pr1/baseline/` | `eval-harness/runs/x-pr1/candidate/` |" in out
    assert "| core_pass (rules + factcheck) | 0/1 | 0/1 |" in out and "| Duration | 10.0 min | 10.0 min |" in out


def test_summary_several_sessions_and_the_comparison(tmp_path, monkeypatch, capsys):
    for i, cost in enumerate((2.0, 4.0), 1):
        write_run(tmp_path / "candidate", f"r-{i}", scores={**OK, "cost_usd": cost, "core_pass": i == 1},
                  cfg={"runtime_version": "8"})
    write_run(tmp_path / "baseline", "r-1", scores=OK, cfg={"runtime_version": "7"})
    (tmp_path / "compare.md").write_text("## Eval comparison: baseline vs candidate\n")
    monkeypatch.setattr("sys.argv", ["ci_summary.py", str(tmp_path / "baseline"), str(tmp_path / "candidate"),
                                     "--compare", str(tmp_path / "compare.md")])
    ci_summary.main()
    out = capsys.readouterr().out
    assert "| Sessions | 1 | 2 |" in out and "| core_pass (rules + factcheck) | 0/1 | 1/2 |" in out
    assert "3.00 (n=2)" in out and "| Runtime version | v7 | v8 |" in out
    assert out.rstrip().endswith("## Eval comparison: baseline vs candidate")


def test_summary_shows_the_fact_check(tmp_path, monkeypatch, capsys):
    fc = {"facts_found": 12, "facts_total": 44, "factcheck_wrong_confirmed": 1, "factcheck_wrong_ids": ["sydney_revenue"],
          "factcheck_needs_review": 2}
    write_run(tmp_path / "candidate", "r-1", scores={**OK, **fc})
    write_run(tmp_path / "baseline", "r-1", scores={**OK, "factcheck_skipped": True})
    monkeypatch.setattr("sys.argv", ["ci_summary.py", str(tmp_path / "baseline"), str(tmp_path / "candidate")])
    ci_summary.main()
    out = capsys.readouterr().out
    assert "| Factcheck: facts stated correctly | not run | 12 |" in out
    assert "| Factcheck: facts stated wrongly | - | 1 |" in out


def test_summary_factcheck_section(tmp_path, monkeypatch, capsys):
    run = write_run(tmp_path / "candidate", "r-1", scores=OK)
    rec = lambda fid, stated, status, quote="q": {"fact_id": fid, "status": status, "adjudication": {"reason": "r"},
                                                  "statement": {"stated": stated, "subject": "", "quote": quote}}
    (run / "factcheck.json").write_text(json.dumps({"records": [
        rec("order_count", "2,987건", "correct"), rec("total_revenue", "19,733.25", "out_of_scope"),
        rec("total_revenue", "111,065.13 USD", "wrong_confirmed", "총 매출액은 111,065.13 USD [1]")]}, ensure_ascii=False))
    write_run(tmp_path / "baseline", "r-1", scores=OK)
    monkeypatch.setattr("sys.argv", ["ci_summary.py", str(tmp_path / "baseline"), str(tmp_path / "candidate"),
                                     "--scenario", "jungle_market_simple"])
    ci_summary.main()
    out = capsys.readouterr().out.split("### Factcheck", 1)[1]
    lines = [l for l in out.splitlines() if l.startswith("| `")]
    # wrong first, out-of-scope figures not shown as what the report says, the answer next to it
    assert lines[0] == "| `total_revenue` | 111,065.13 USD | 110,270.26 USD | wrong_confirmed 1, out_of_scope 1 | 총 매출액은 111,065.13 USD [1] |"
    assert lines[1].startswith("| `order_count` | 2,987건 | 2,987 | correct 1 |")


def test_scores_go_next_to_the_s3_copy(tmp_path, capsys):
    import ci_store_scores
    side = tmp_path / "candidate"
    d = write_run(side, "r-1", run={"archive_s3_key": "eval-harness/runs/x-pr1/candidate/1/"}, scores=OK,
                  cfg={"bucket": "deep-insight-logs-us-west-2-<aws-account-id>"})
    (d / "factcheck.json").write_text("{}")
    write_run(side, "r-2", scores=OK)                                  # no S3 copy: skipped, reported
    uploads = []
    s3 = types.SimpleNamespace(upload_file=lambda path, bucket, key: uploads.append((bucket, key)))
    assert ci_store_scores.store(s3, [side], "111122223333") == 1
    assert uploads == [("deep-insight-logs-us-west-2-111122223333", "eval-harness/runs/x-pr1/candidate/1/scores.json"),
                       ("deep-insight-logs-us-west-2-111122223333", "eval-harness/runs/x-pr1/candidate/1/factcheck.json")]
    assert "r-2: no S3 copy" in capsys.readouterr().out
