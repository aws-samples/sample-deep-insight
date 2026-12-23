"""Grade one run folder and write scores.json next to it.

A run folder is what run_eval.py writes (or a manual download from S3):

    <run_dir>/
      artifacts/          final_report_with_citations.docx, citations.json, ...
      usage.json          optional, token usage by agent
      run.json            optional, runner metadata (status, timings)

Usage:
    python grade.py <run_dir> --scenario jungle_market
    python grade.py <run_dir> --csv path/to.csv
    python grade.py <run_dir> --scenario jungle_market --factcheck   # + answer-key fact check (paid)

Without --factcheck: rule graders only, no model calls. --factcheck adds the
answer-key fact check (graders/factcheck.py, a model on Bedrock, settings in
config/llm.yaml) for scenarios with an `answer_key`; its result is cached in
<run_dir>/factcheck.json, so grading the same report again costs nothing.
"""
import argparse
import hashlib
import json
import sys
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from graders import artifacts, audit, citations, executions, recompute, report  # noqa: E402
from graders import cost  # noqa: E402

# Thresholds a scenario can override in scenarios.yaml under `pass:`.
DEFAULT_PASS = {
    "min_cited_checked": 5,      # "number [n]" pairs actually compared
    "min_recompute": 10,         # calculations actually re-derived from the CSV
    "required_facts": ["total_revenue"],  # answer-key facts the report must state correctly
    "min_other_facts": 0,        # answer-key facts besides the required ones
}


def pass_rules(scenario=None):
    return {**DEFAULT_PASS, **((scenario or {}).get("pass") or {})}


def fail_reasons(scores, rules):
    """The single definition of "core functionality works" for a run.

    A check that produced no result is a failure, not a pass: a grader that
    crashed, or found nothing it could check, proves nothing. Only a check that
    was deliberately not run (the fact check without --factcheck) is skipped.
    """
    out = []
    if scores.get("status") not in (None, "completed"):
        out.append("status")
    out += sorted(k for k in scores if k.endswith("_grader_error") or k == "factcheck_error")

    def need(name, ok):
        if not ok:
            out.append(name)

    need("all_required_ok", scores.get("all_required_ok") is True)
    need("citations_ok", scores.get("citations_ok") is True)
    need("broken_citation_refs", scores.get("broken_citation_refs") == 0)
    need("cited_value_checked", (scores.get("cited_value_checked") or 0) >= rules["min_cited_checked"])
    need("cited_value_match_rate", (scores.get("cited_value_match_rate") or 0) >= 0.95)
    need("citation_inside_number", scores.get("citation_inside_number", 0) == 0)
    need("recompute_supported", (scores.get("recompute_supported") or 0) >= rules["min_recompute"])
    need("recompute_match_rate", scores.get("recompute_match_rate") == 1.0)
    if "facts_found_ids" in scores:  # the fact check ran
        need("required_facts", not scores.get("required_facts_missing"))
        need("other_facts_found", (scores.get("other_facts_found") or 0) >= rules["min_other_facts"])
        # only statements both code and the adjudicating model call wrong; disagreements are needs_review
        need("factcheck_wrong_confirmed", scores.get("factcheck_wrong_confirmed", 0) == 0)
    return out


# dev: tuned against (prompts, thresholds). test: checked before a release only.
SPLITS = ("dev", "test")


def load_scenarios():
    return yaml.safe_load((HERE / "config" / "scenarios.yaml").read_text(encoding="utf-8"))["scenarios"]


def load_scenario(name):
    data = load_scenarios()
    if name not in data:
        raise SystemExit(f"unknown scenario {name!r}; known: {', '.join(data)}")
    s = dict(data[name])
    if s.get("split") not in SPLITS:
        raise SystemExit(f"scenario {name!r}: split must be one of {', '.join(SPLITS)}, not {s.get('split')!r}")
    s["csv"] = str((HERE / s["csv"]).resolve())
    if s.get("answer_key"):
        s["answer_key"] = str((HERE / s["answer_key"]).resolve())
    return s


def artifacts_dir(run_dir):
    run_dir = Path(run_dir)
    return run_dir / "artifacts" if (run_dir / "artifacts").is_dir() else run_dir


def run_factcheck(run_dir, adir, answer_key_path, factcheck_ctx, rules):
    """Answer-key fact check, cached in factcheck.json by report hash and checker version."""
    from graders import factcheck, llm
    from graders.report import read_docx
    client, cfg = factcheck_ctx
    paragraphs = read_docx(Path(adir) / "final_report_with_citations.docx")
    key_bytes = Path(answer_key_path).read_bytes()
    digest = hashlib.sha256("\n".join(paragraphs).encode("utf-8")).hexdigest()
    ver = factcheck.version(cfg, hashlib.sha256(key_bytes).hexdigest())
    cache = Path(run_dir) / "factcheck.json"
    if cache.is_file():
        prev = json.loads(cache.read_text(encoding="utf-8"))
        if prev.get("report_sha256") == digest and prev.get("version") == ver:
            return factcheck.with_requirements(prev["metrics"], rules), factcheck.describe(prev["records"])
    metrics, records, usages = factcheck.check(client, cfg, json.loads(key_bytes), paragraphs)
    metrics["factcheck_cost_usd"] = llm.calls_cost(usages)
    metrics["factcheck_version"] = ver
    cache.write_text(json.dumps({"version": ver, "report_sha256": digest, "metrics": metrics, "records": records, "usage": usages},
                                indent=2, ensure_ascii=False), encoding="utf-8")
    return factcheck.with_requirements(metrics, rules), factcheck.describe(records)


def grade_run(run_dir, csv_path=None, scenario=None, factcheck_ctx=None):
    """Scores for one run folder. factcheck_ctx = (Bedrock client, llm.yaml config) runs the fact check."""
    run_dir = Path(run_dir)
    adir = artifacts_dir(run_dir)

    scores, details = {}, {}
    sections = [
        ("artifacts", lambda: artifacts.grade(adir)),
        ("citations", lambda: citations.grade(adir)),
        ("report", lambda: report.grade(adir)),
        ("audit", lambda: audit.grade(adir)),
        ("executions", lambda: executions.grade(run_dir)),
    ]
    if csv_path:
        sections.append(("recompute", lambda: recompute.grade(adir, csv_path)))
    for name, fn in sections:
        try:
            result = fn()
        except Exception as e:  # a grader bug must not hide the other scores
            result = {"details": [f"grader error: {type(e).__name__}: {e}"], f"{name}_grader_error": True}
        details[name] = result.pop("details", [])
        scores.update(result)

    rules = pass_rules(scenario)
    answer_key = (scenario or {}).get("answer_key")
    if answer_key and factcheck_ctx is None:
        scores["factcheck_skipped"] = True
    elif answer_key:
        try:
            metrics, details["factcheck"] = run_factcheck(run_dir, adir, answer_key, factcheck_ctx, rules)
            scores.update(metrics)
        except Exception as e:  # a failed check is reported, never silently passed
            scores["factcheck_error"] = f"{type(e).__name__}: {e}"[:300]
            details["factcheck"] = [scores["factcheck_error"]]

    usage_path = run_dir / "usage.json"
    if usage_path.is_file():
        c = cost.compute(json.loads(usage_path.read_text(encoding="utf-8")))
        scores.update({k: v for k, v in c.items() if k != "by_agent"})
        details["cost_by_agent"] = c["by_agent"]

    run_meta_path = run_dir / "run.json"
    if run_meta_path.is_file():
        meta = json.loads(run_meta_path.read_text(encoding="utf-8"))
        for k in ("status", "duration_s", "time_to_first_plan_s", "plan_revisions", "agent_calls", "agent_span_s", "warning", "session_id_source"):
            if k in meta:
                scores[k] = meta[k]

    failed = fail_reasons(scores, rules)
    # The Auditor passed a report the rule graders find a defect in: the defects
    # its engine exists to block (wrong cited value, broken [n], [n] inside a number).
    if scores.get("audit_present"):
        rate = scores.get("cited_value_match_rate")
        missed = [k for k, bad in (("cited_value", rate is not None and rate < 1),  # 0.0 is every value wrong
                                   ("broken_ref", (scores.get("broken_citation_refs") or 0) > 0),
                                   ("inside_number", (scores.get("citation_inside_number") or 0) > 0)) if bad]
        scores["audit_missed"] = scores.get("audit_verdict") == "pass" and bool(missed)
        scores["audit_missed_kinds"] = missed if scores.get("audit_verdict") == "pass" else []
    scores["core_pass"] = not failed
    scores["core_fail_reasons"] = failed
    return {"scores": scores, "details": details}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("run_dir")
    ap.add_argument("--scenario")
    ap.add_argument("--csv")
    ap.add_argument("--factcheck", action="store_true",
                    help="also run the answer-key fact check (model calls on Bedrock; needs --scenario with an answer_key)")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    csv_path, scenario = args.csv, None
    if args.scenario:
        scenario = load_scenario(args.scenario)
        csv_path = csv_path or scenario["csv"]
    ctx = None
    if args.factcheck:
        if not (scenario or {}).get("answer_key"):
            ap.error("--factcheck needs --scenario with an answer_key in scenarios.yaml")
        from graders import llm
        cfg = llm.load_config()
        llm.check_available(cfg)
        ctx = (llm.make_client(cfg), cfg)

    result = grade_run(args.run_dir, csv_path, scenario, factcheck_ctx=ctx)
    out = Path(args.run_dir) / "scores.json"
    out.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if not args.quiet:
        s = result["scores"]
        print(json.dumps(s, indent=2, ensure_ascii=False))
        print(f"\n{'PASS' if s['core_pass'] else 'FAIL'}  → {out}")
    return 0 if result["scores"]["core_pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
