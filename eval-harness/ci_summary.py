"""Markdown summary of the CI run folders, for $GITHUB_STEP_SUMMARY.

    python ci_summary.py eval_results/ci/baseline eval_results/ci/candidate [--compare results/compare.md] [--scenario S]

One column per side folder (baseline, candidate), each holding one run folder
per session (run_eval.py). With one session per side the rows are that
session's; with several they are counts and means over the sessions, and the
compare.py table (--compare) follows. Reads run.json and config.json
(run_eval.py) and scores.json (grade.py) if present. Never fails: a missing
file shows as "-".

With --scenario, a "Factcheck" section follows the table: for each side, every
answer-key fact the report talked about, what it stated, the answer and the
verdicts (from each run folder's factcheck.json), wrong ones first.
"""
import argparse
import json
import statistics
from pathlib import Path


def load(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def runs_of(side_dir):
    out = []
    for run_json in sorted(Path(side_dir).glob("*/run.json")):
        d = run_json.parent
        out.append((load(d / "run.json"), load(d / "config.json"), load(d / "scores.json").get("scores", {})))
    return out


def one(cell):
    """The value if all sessions agree, else the distinct values joined."""
    vals = sorted({str(v) for v in cell if v not in (None, "")})
    return ", ".join(vals) if vals else None


def count(runs, pred):
    return f"{sum(1 for r in runs if pred(r))}/{len(runs)}"


def mean(vals, fmt):
    vals = [v for v in vals if isinstance(v, (int, float))]
    if not vals:
        return None
    m = statistics.fmean(vals)
    return fmt(m) + (f" (n={len(vals)})" if len(vals) > 1 else "")


def factcheck_state(runs):
    if any(s.get("factcheck_error") for _, _, s in runs):
        return "error"
    if any(s.get("factcheck_skipped") for _, _, s in runs):
        return "not run"
    return None


def column(side_dir):
    runs = runs_of(side_dir)
    if not runs:
        return {"Sessions": "0"}
    archive = [r.get("archive_s3_key") for r, _, _ in runs]
    prefixes = {k.rstrip("/").rsplit("/", 1)[0] + "/" for k in archive if k}
    col = {
        "Endpoint": one(c.get("qualifier") for _, c, _ in runs),
        "Sessions": str(len(runs)),
        "Completed": count(runs, lambda r: r[0].get("status") == "completed"),
        "job_status.json Success": count(runs, lambda r: r[0].get("job_status") == "Success"),
        "core_pass (rules + factcheck)": count(runs, lambda r: r[2].get("core_pass") is True) if any(s for _, _, s in runs) else "not graded",
        "Duration": mean([r.get("duration_s") / 60 for r, _, _ in runs if r.get("duration_s") is not None],
                         lambda m: f"{m:.1f} min") or "re-download",
        "Cost (USD)": mean([s.get("cost_usd") for _, _, s in runs], lambda m: f"{m:.2f}"),
        "Factcheck: facts stated correctly": mean([s["facts_found"] for _, _, s in runs if "facts_found" in s],
                                                  lambda m: f"{m:g}") or factcheck_state(runs),
        "Factcheck: facts stated wrongly": mean([len(s.get("factcheck_wrong_ids") or []) for _, _, s in runs if "facts_found" in s],
                                                lambda m: f"{m:g}"),
        "Factcheck: required facts missing": one(", ".join(f"`{x}`" for x in s.get("required_facts_missing") or []) or "none"
                                                 for _, _, s in runs if "facts_found" in s),
        "Factcheck: to review": mean([s["factcheck_needs_review"] for _, _, s in runs if "factcheck_needs_review" in s],
                                     lambda m: f"{m:g}"),
        "Code commit": one(f"`{c['evaluated_commit'][:7]}`" for _, c, _ in runs if c.get("evaluated_commit")),
        "Runtime version": one(f"v{c['runtime_version']}" for _, c, _ in runs if c.get("runtime_version"))
                           or ("unknown (re-grade)" if any(c.get("runtime_note") for _, c, _ in runs) else None),
        "Runtime image": one(f"`...{c['runtime_image'][-16:]}`" for _, c, _ in runs if c.get("runtime_image")),
        "S3 copy": one(f"`{p}`" for p in prefixes) if prefixes else None,
    }
    if len(runs) == 1:
        run, _, scores = runs[0]
        col.update({
            "Session": run.get("session_id"),
            "Artifact files": run.get("artifact_files"),
            "core_pass fail reasons": ", ".join(scores.get("core_fail_reasons") or []) or None,
        })
    else:
        reasons = sorted({x for _, _, s in runs for x in (s.get("core_fail_reasons") or [])})
        col["core_pass fail reasons (any session)"] = ", ".join(reasons) or None
    return col


# --- Factcheck details -------------------------------------------------------------

# Worst first; out_of_scope (a statement about another period or subset) matters least.
STATUS_ORDER = ("wrong_confirmed", "needs_review", "unverified_quote", "correct", "out_of_scope")


def answer_text(fact):
    """The answer as a reader would compare it with the report."""
    if fact["kind"] == "ranking":
        return " > ".join(fact["order"][:3]) + (" > ..." if len(fact["order"]) > 3 else "")
    if fact["kind"] == "relation":
        return fact["relation"]
    v, unit = fact["value"], fact["unit"]
    if unit == "count":
        return f"{v:,.0f}"
    if unit == "percent":
        return f"{v:.2f}%"
    if unit == "ratio":
        return f"{v:,.2f}"
    return f"{v:,.2f} {unit}"


def factcheck_rows(side_dir, facts):
    """(fact id, stated values, verdict counts, quote of the worst statement), worst facts first.

    Stated values leave out out_of_scope statements unless that is all there is:
    a figure for one category is not the report's claim about the whole.
    """
    records = {}
    for fc_path in sorted(Path(side_dir).glob("*/factcheck.json")):
        for r in load(fc_path).get("records", []):
            if r.get("status") in STATUS_ORDER and r["fact_id"] in facts:
                records.setdefault(r["fact_id"], []).append(r)
    rows = []
    for fid, recs in records.items():
        recs.sort(key=lambda r: STATUS_ORDER.index(r["status"]))
        worst = recs[0]
        shown = [r for r in recs if r["status"] != "out_of_scope"] or recs
        stated = list(dict.fromkeys(((r["statement"].get("subject") or "") + " " + r["statement"].get("stated", "")).strip()
                                    for r in shown))
        counts = {}
        for r in recs:
            counts[r["status"]] = counts.get(r["status"], 0) + 1
        verdicts = ", ".join(f"{k} {v}" for k, v in counts.items())
        rows.append((STATUS_ORDER.index(worst["status"]), fid, stated, verdicts, worst["statement"].get("quote", "")))
    rows.sort(key=lambda t: (t[0], t[1]))
    return [t[1:] for t in rows]


def md(text, limit):
    text = " ".join(str(text or "").split()).replace("|", "\\|")
    return text if len(text) <= limit else text[:limit - 1] + "…"


def factcheck_section(side_dirs, answer_key_path):
    facts = {f["id"]: f for f in load(answer_key_path).get("facts", [])}
    if not facts:
        return []
    out = ["", "### Factcheck", "",
           "Each answer-key fact the report stated, compared with the answer. `wrong_confirmed`: code and the "
           "checking model both say wrong (fails the run). `needs_review`: they disagree (a person should look). "
           "Details per statement: `factcheck.json` in each run folder (`eval-scores` artifact and the S3 copy)."]
    for d in side_dirs:
        rows = factcheck_rows(d, facts)
        if not rows:
            continue
        out += ["", f"**{Path(d).name}**", "", "| fact | report says | answer | verdicts | quote |", "|---|---|---|---|---|"]
        for fid, stated, verdicts, quote in rows:
            out.append(f"| `{fid}` | {md(', '.join(stated), 60)} | {md(answer_text(facts[fid]), 40)} | {verdicts} | "
                       f"{md(quote, 90)} |")
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("side_dirs", nargs="+")
    ap.add_argument("--compare", help="compare.py --out file to append")
    ap.add_argument("--scenario", help="adds the Factcheck section, using the scenario's answer key")
    args = ap.parse_args()
    names = [Path(d).name for d in args.side_dirs]
    cols = [column(d) for d in args.side_dirs]
    first = next((r for r, _, _ in runs_of(args.side_dirs[0])), {})
    print(f"### Eval harness run: {first.get('scenario') or '-'}\n")
    keys = list(dict.fromkeys(k for c in cols for k in c))
    print("| | " + " | ".join(names) + " |")
    print("|---|" + "---|" * len(names))
    for key in keys:
        print(f"| {key} | " + " | ".join("-" if c.get(key) in (None, "") else str(c[key]) for c in cols) + " |")
    for name, d in zip(names, args.side_dirs):
        for run, _, _ in runs_of(d):
            for field in ("error", "archive_error"):
                if run.get(field):
                    print(f"\n{name} {field}: `{run[field]}`")
        for _, _, scores in runs_of(d):
            if scores.get("factcheck_error"):
                print(f"\n{name} factcheck_error: `{scores['factcheck_error']}`")
    if args.scenario:
        from grade import load_scenario
        key = load_scenario(args.scenario).get("answer_key")
        if key:
            print("\n".join(factcheck_section(args.side_dirs, key)))
    if args.compare and Path(args.compare).is_file():
        print("\n" + Path(args.compare).read_text(encoding="utf-8"))


if __name__ == "__main__":
    main()
