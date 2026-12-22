"""Run n baseline and n candidate sessions on the evaluation Runtime (eval-harness/CI.md).

    python ci_runs.py --scenario jungle_market_simple --repeat 3 --max-parallel 4 \\
        --baseline-commit <sha> --candidate-commit <sha> \\
        --archive-prefix eval-harness/runs/20261201-011023-pr178/

Each session is one `run_eval.py --no-grade --repeat 1 --first-repeat i`
process on its side's endpoint (`baseline` or `candidate`), so run folders go
to eval_results/ci/<side>/<scenario>-<time>-<i>/ and their numbers never
collide. Baseline i and candidate i start together, so a slow period on
Bedrock does not land on one side only. At most --max-parallel sessions run
at once: the evaluation Runtime shares Fargate and Bedrock quotas with the
users' Runtime.

With --archive-prefix each session is also copied to
<prefix><side>/<i>/ in the Runtime's bucket (run_eval.py --archive-key).

Each process's output goes to logs/<side>-<i>.log and, prefixed with
[<side>#<i>], to this process's output as it happens.

Exit status: with --repeat 1 (smoke) every session must complete; with more
(compare) a failed session is a failed sample, so it is enough that each side
has at least one completed session.
"""
import argparse
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

HERE = Path(__file__).resolve().parent
SIDES = ("baseline", "candidate")


def plan(repeat):
    """(side, i) in start order: baseline 1, candidate 1, baseline 2, ..."""
    return [(side, i) for i in range(1, repeat + 1) for side in SIDES]


def command(args, side, i):
    cmd = [sys.executable, "-u", str(HERE / "run_eval.py"), "--scenario", args.scenario, "--tag", f"ci/{side}",
           "--qualifier", side, "--no-grade", "--timeout", str(args.timeout),
           "--repeat", "1", "--first-repeat", str(i)]
    commit = getattr(args, f"{side}_commit")
    if commit:
        cmd += ["--code-commit", commit]
    session = getattr(args, f"{side}_session_id")
    if session:
        cmd += ["--session-id", session]
    if args.archive_prefix:
        cmd += ["--archive-key", f"{args.archive_prefix.rstrip('/')}/{side}/{i}/"]
    return cmd


def run_one(cmd, name, log_path, lock):
    """Run one session process, stream its output with a prefix and to its log file; returns the exit code."""
    with open(log_path, "w", encoding="utf-8") as logf:
        proc = subprocess.Popen(cmd, cwd=HERE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        for line in proc.stdout:
            logf.write(line)
            with lock:
                sys.stdout.write(f"[{name}] {line}")
                sys.stdout.flush()
        return proc.wait()


def run_all(jobs, max_parallel, runner):
    """Run jobs ((side, i), command) with at most max_parallel at once, in order; returns {(side, i): exit code}."""
    slots = threading.Semaphore(max_parallel)
    results, threads = {}, []

    def work(job, cmd):
        try:
            results[job] = runner(job, cmd)
        except Exception as e:  # a crash in one session is that session's failure
            print(f"[{job[0]}#{job[1]}] could not run: {e}", flush=True)
            results[job] = 1
        finally:
            slots.release()

    for job, cmd in jobs:
        slots.acquire()
        t = threading.Thread(target=work, args=(job, cmd))
        t.start()
        threads.append(t)
    for t in threads:
        t.join()
    return results


def exit_code(results, repeat):
    ok = {side: sum(1 for (s, _), rc in results.items() if s == side and rc == 0) for side in SIDES}
    if repeat == 1:
        return 0 if all(rc == 0 for rc in results.values()) else 1
    return 0 if all(ok[side] >= 1 for side in SIDES) else 1


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--scenario", required=True)
    ap.add_argument("--repeat", type=int, default=1, help="sessions per side")
    ap.add_argument("--max-parallel", type=int, default=4, help="sessions running at once, both sides together")
    ap.add_argument("--timeout", type=int, default=3000, help="seconds per session (run_eval.py --timeout)")
    ap.add_argument("--baseline-commit")
    ap.add_argument("--candidate-commit")
    ap.add_argument("--baseline-session-id", help="re-grade: download this session instead (with --repeat 1)")
    ap.add_argument("--candidate-session-id")
    ap.add_argument("--archive-prefix", help="copy each session to <prefix><side>/<i>/ in the Runtime's bucket")
    ap.add_argument("--logs", default=str(HERE / "logs"))
    args = ap.parse_args()
    if args.repeat < 1:
        ap.error("--repeat must be at least 1")
    if args.max_parallel < 1:
        ap.error("--max-parallel must be at least 1")
    if (args.baseline_session_id or args.candidate_session_id) and args.repeat != 1:
        ap.error("session IDs re-grade one session per side: use --repeat 1")

    logs = Path(args.logs)
    logs.mkdir(parents=True, exist_ok=True)
    lock = threading.Lock()
    jobs = [((side, i), command(args, side, i)) for side, i in plan(args.repeat)]
    print(f"{len(jobs)} sessions ({args.repeat} per side), at most {args.max_parallel} at once", flush=True)
    results = run_all(jobs, args.max_parallel,
                      lambda job, cmd: run_one(cmd, f"{job[0]}#{job[1]}", logs / f"{job[0]}-{job[1]}.log", lock))

    for side in SIDES:
        codes = [results[(side, i)] for i in range(1, args.repeat + 1)]
        print(f"{side}: {sum(c == 0 for c in codes)}/{len(codes)} completed", flush=True)
    rc = exit_code(results, args.repeat)
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
            f.write(f"completed={json.dumps({side: sum(1 for (s, _), c in results.items() if s == side and c == 0) for side in SIDES})}\n")
    return rc


if __name__ == "__main__":
    sys.exit(main())
