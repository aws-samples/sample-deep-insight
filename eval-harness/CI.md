# Eval harness: sequential evaluators in GitHub Actions

## Intended flow

### When it runs

The evaluation runs only for a pull request labeled `evaluation_needed`:

- when the label is added to an open pull request, or
- when a pull request is opened with the label.

The full evaluation takes about 30 minutes, and the evaluation Runtime shares
Fargate and Bedrock quotas with the Runtime that serves users, so it runs only
when someone asks for it with the label. Branch pushes do not start it.
Manual `workflow_dispatch` is kept for running it by hand.

### New commits after an evaluation

A check result belongs to the commit it ran on. Without extra handling, a new
commit would show no evaluation check, while the other checks (CodeQL) still
make the pull request show "All checks have passed". To keep that from reading
as "evaluated", new commits on a labeled pull request do this instead of
re-running the evaluation:

1. Set the commit status `Eval harness / evaluated commit` to **pending** on
   the new commit ("Not evaluated yet. Add the evaluation_needed label to
   evaluate this commit."). The pull request then shows "Some checks haven't
   completed yet" instead of green.
2. Remove the `evaluation_needed` label. Adding it again evaluates the new
   commit.

The evaluation job sets the same status to pending when it starts, and to
success, failure or error (cancelled) when it ends.

| State of the latest commit | Pull request shows |
|---|---|
| Evaluated, all steps passed | green |
| New commit, not evaluated yet | pending, label removed |
| Evaluation running | pending |
| Evaluation failed | red |

Limits:

- Pull requests from forks get a read-only token, so neither the status nor
  the label is changed for them.
- A pull request that was never labeled gets no evaluation status at all.
  `main` has no required checks, so nothing blocks merging an unevaluated or
  failed pull request. Making the status a required check is left for the
  verdict step, because it would also block unlabeled pull requests.

### Full evaluation

```text
Full evaluation triggered
  → Deploy the matching evaluation image if the analysis revision changed
  → Invoke the evaluation AgentCore Runtime once
  → Wait for successful analysis completion
  → Download that run's reports, citations, execution logs and usage
  → Rules → Factcheck → LLM Judge → Pairwise (on the GitHub runner)
  → Upload evaluation results
```

Run only one full evaluation at a time across all branches. Serialize the full
workflow, including any image update before analysis. There is one evaluation
Runtime, so concurrent updates could make one branch run another branch's code.

This is supported by GitHub Actions: steps in one job execute in order, and
subsequent steps normally run only after earlier steps succeed. If Runtime
execution is moved to a separate job later, the evaluation job can use `needs`
to wait for it and download the artifacts it uploaded.

A Runtime callback that starts a new workflow is unnecessary for this design.
The original Actions job can keep the Runtime invocation stream open until
completion, then continue with its next step. For a long asynchronous run,
that step can instead poll a durable status record until it reaches success or
failure; accepting a request is not a completion signal.

## Implemented now

Runtime integration is **deferred**. The current workflow is an evaluator
entry-point smoke check, not a Runtime-to-Actions integration test.

- The `pull_request` trigger listens for `opened`, `labeled` and
  `synchronize`. The `evaluate` job runs for `labeled` only when the label
  just added is `evaluation_needed` (an unrelated label starts nothing), and
  for `opened` only when the pull request has the label. `synchronize` runs
  only the `mark-not-evaluated` job described above. Manual
  `workflow_dispatch` runs `evaluate`.
- Events that start or invalidate an evaluation share one `concurrency`
  group per pull request, so a new commit or a re-added label cancels an
  evaluation still in progress. Other events get their own group. When the
  Runtime is connected, the full evaluation needs a repository-wide group
  instead (see above).
- Write permissions are per job: `mark-not-evaluated` gets `statuses`,
  `issues` and `pull-requests` write; `evaluate` gets `statuses` write.
  The workflow default stays `contents: read`.
- For a pull request from a fork, `pull_request` runs with a read-only token,
  no secrets and no OIDC credentials. The current job needs none of them.
  Before adding the AWS steps, restrict them to pull requests from this
  repository.
- One Ubuntu job checks out the pull request's merge commit (or the selected
  ref for a manual run) and sets up Python 3.12.
- Four ordinary steps run the checked-out scripts on the GitHub runner:

| Order | Actions step | Command | Log |
|---|---|---|---|
| 1 | Rules | `python graders/rules.py` | `results/rules.log` |
| 2 | Factcheck | `python graders/factcheck.py` | `results/factcheck.log` |
| 3 | LLM Judge | `python graders/judge.py` | `results/judge.log` |
| 4 | Pairwise | `python graders/pairwise.py` | `results/pairwise.log` |

All four scripts currently print Hello World. They do not read analysis
artifacts, evaluate reports, call models or compare baselines yet. No matrix,
background process, AWS login or Runtime invocation is used. Python's standard
library is sufficient for these entry points, so no dependency install is
needed yet.

Each evaluator has a one-minute step timeout. The explicit Bash shell enables
`pipefail`, so a failed Python command is not hidden by `tee`. A failed or timed
out evaluator stops the remaining evaluator steps; logs from the steps that
ran are uploaded with `if: always()` as the `eval-evaluator-logs` artifact.
These are script logs, not grading scores. Revisit timeouts and dependencies
when implementing the real evaluators.

## Deferred Runtime connection

Add the following Runtime and artifact steps to the full-evaluation workflow
before its Rules step:

1. Obtain AWS credentials through OIDC and the protected `eval-harness`
   environment, then invoke the **analysis** entry point on the evaluation
   Runtime once. Run the evaluators on the GitHub runner.
2. Wait for an explicit successful terminal event (`workflow_complete` in the
   current analysis stream) and validate the run/session ID. Stop on a failed,
   incomplete or timed out run; HTTP 200 alone is insufficient.
3. Fetch only that session's artifacts and write a manifest containing the
   run/session ID, S3 location, deployed Runtime version/image and code revision.
   All four evaluators must consume that same run's files.
4. Pass the local artifact directory or manifest to each evaluator, implement
   their grading logic, and retain the manifest and scores as Actions artifacts.

`run_eval.py` already contains analysis invocation, automatic plan-review
feedback, completion-event handling and S3 download logic. It also calls
`grade.py` automatically; separate generation/download from grading before
using it as the upstream stage here. The existing invocation-only OIDC role
will also need appropriately scoped permissions for any chosen S3 feedback,
upload and download operations. Those changes are deferred with the connection.

New commits on the pull request update the scripts checked out by Actions.
They do **not** rebuild or redeploy an AgentCore Runtime image. If analysis code changes are to be
measured, deploy the matching evaluation image before invoking it and record
its revision separately from the Actions checkout revision.

## References

- [GitHub Actions workflow syntax: steps and job dependencies](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax)
- [Events that trigger workflows: pull_request](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#pull_request)
