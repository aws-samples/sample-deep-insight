# Eval harness: sequential evaluators in GitHub Actions

## Intended flow

### When it runs

The evaluation runs only for a pull request with one of two labels:

| Label | Sessions per side | Result |
|---|---|---|
| `evaluation_needed` (smoke) | 1 | fails on an unfinished run, broken output or a wrong fact (below) |
| `evaluation_compare` | `EVAL_COMPARE_REPEAT`, default 3 | the compare.py table; fails on broken output or a wrong fact in any candidate session, not on score thresholds |

It starts when the label is added to an open pull request, or when a pull
request is opened with it.

Why two: one session varies from run to run. In #179 the same
`managed-agentcore/` (same tree hash) cost $2.08 on one side and $7.33 on the
other, 11.6 against 19.0 minutes. One session per side can show that
something is broken, not that the pull request made the results better or
worse; that needs several sessions per side and intervals (`compare.py`,
which flags a change only with at least 5 a side).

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
2. Remove the `evaluation_needed` and `evaluation_compare` labels. Adding one
   again evaluates the new commit.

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
evaluation_needed / evaluation_compare label (or manual run)
  → analysis job  (environment eval-harness, OIDC, about 15 to 90 minutes)
       build_image.py twice, on the one evaluation Runtime:
         baseline  = HEAD^1 (base side of the PR merge commit) → endpoint `baseline`
         candidate = HEAD   (the PR merge commit)              → endpoint `candidate`
         each: eval-<commit> image in the eval-only ECR repository (skipped if
         the tag exists), endpoint pinned
         to a Runtime version running that digest (unchanged if it already is)
       ci_runs.py: n sessions per side (1, or n for compare), baseline i and
         candidate i together, at most EVAL_MAX_PARALLEL at once; each is
         run_eval.py --no-grade: invoke, answer plan reviews, wait for
         workflow_complete, download the session, check job_status.json, and
         copy it to eval-harness/runs/<run>/<side>/<i>/ in the Runtime bucket
       → `eval-run` artifact (ci/baseline/<run>..., ci/candidate/<run>..., logs)
       → job output archive_prefix (eval-harness/runs/<run>/, no bucket)
  → grade job     (needs: analysis, environment eval-harness-grade: no approval,
                   OIDC role that can only call the grader model on Bedrock)
       Rules on every session → Factcheck (answer key, every session)
       → LLM Judge → Pairwise → compare.py baseline vs candidate
       → candidate check: unfinished run, broken output, wrong facts
       → scores.json + factcheck.json stored next to the S3 copies
       → job summary (both columns + comparison), `eval-scores` artifact, commit status
```

### Baseline and candidate on one Runtime

An AgentCore Runtime keeps numbered versions, and each endpoint serves one
version (`DEFAULT` follows the latest). So the single evaluation Runtime gets
two more endpoints, `baseline` and `candidate`, each pinned to a version that
runs its image, and the two analyses are separate sessions on those endpoints.
Both use the same scenario, the same uploaded data and the same Runtime
settings (models, environment variables), so the only difference is the
code.

- **Baseline** for a pull request is `HEAD^1` of its merge commit, the base
  branch as it was merged against, so the comparison shows only the pull
  request's change. A manual run uses `baseline_ref` (default `main`; a branch,
  a tag or a full commit SHA). The
  production image (`latest`) is not the baseline: it can lag behind the base
  branch and would mix in unrelated changes.
- **Reuse:** an endpoint that already serves the wanted digest with the current
  settings is left alone, so an unchanged base branch costs no build and no new
  version (about 3 seconds). A version is created only when the image or the
  settings differ. The decision is made only on a READY endpoint: one left
  CREATING or UPDATING by a cancelled run is waited for first, since its
  `liveVersion` is about to change.
- **Each side's commit** is recorded as `evaluated_commit` in its
  `config.json` (the base commit for the baseline, the merge commit for the
  candidate) and shown in the summary; `git_sha` stays the checkout's commit.
- **Live logs:** every session prints to the job log while it runs, prefixed
  `[baseline#1]`, `[candidate#1]`, ..., and to `logs/<side>-<i>.log`, so a
  timeout or cancellation still leaves its output.
- **Which sessions must complete.** Smoke (one per side): both, since Pairwise
  and LLM Judge need both outputs. Compare: at least one per side; a failed
  session is a failed sample in the table, not a reason to drop the rest.
  Rules on the baseline never gates: a failing base branch is shown in the
  summary, not blamed on the pull request.
- **Cost:** two sessions per smoke evaluation ($2 to $7 each for
  jungle_market_simple), 2n for compare (n=3: about $15 to $45 and 40
  minutes). Reusing baseline sessions for an unchanged base commit, scenario
  and settings would halve it; planned as a follow-up (see Not done yet).
- **Where the sessions are kept.** The Runtime and the Fargate code executor
  always write a session to `deep-insight/fargate_sessions/<session_id>/`, the
  same prefix as the users' sessions in the same bucket, and that path is
  fixed in their code (the Fargate image is not rebuilt here). So after each
  session `run_eval.py --archive-key` copies it, S3 to S3, to one folder per
  workflow run:

  ```text
  eval-harness/runs/20261201-011023-pr178/   (UTC start time, PR number; manual runs: -manual)
    baseline/1/  run.json  config.json  usage.json  events.jsonl  session/...
    candidate/1/ ...
    baseline/2/  ...                          (compare: one folder per session)
  ```

  The original under `fargate_sessions/` stays; the GitHub role has no delete
  permission there, since that prefix also holds the users' sessions. A copy
  that fails is recorded as `archive_error` in `run.json` and shown in the
  summary; it does not fail the session.
- **S3 for graders:** only the bucket-less `archive_prefix` reaches the
  `grade` job (`EVAL_ARCHIVE_PREFIX`); the bucket name contains the account
  ID, and GitHub drops job outputs that contain a masked value. Graders that
  read S3 directly will run with AWS credentials and take the bucket from the
  evaluation Runtime's `S3_BUCKET_NAME`, never from GitHub.
- `DEFAULT` ends up on whichever version was created last. CI does not use it;
  check `eval_runtime.py status` before using the evaluation Runtime by hand.

The two jobs run on separate runners. `needs: analysis` starts `grade` only
after `analysis` succeeded, and the run folder travels between them as an
artifact. Splitting them means a transient `grade` failure can be retried
with "Re-run failed jobs" without repeating the analysis, the approval applies
only to `analysis`, and only `analysis` has to be serialized.

Graders 2 to 4 (Factcheck, LLM Judge, Pairwise) call a model on Bedrock, so
`grade` gets AWS credentials too, from its own environment
`eval-harness-grade`. Every job that uses `eval-harness` waits for its own
approval, so sharing that environment would ask for a second approval per
evaluation; `eval-harness-grade` has no required reviewers, and its role can
do nothing but call the one grader model (no S3, no Runtime). The trade-off:
a workflow change in a pull request from this repository could get that role
without approval, so the exposure is model spend, which the role limits to
one model. Without the `EVAL_GRADE_ROLE_ARN` secret the model-graded steps are
skipped with a notice instead of failing.

A re-run uses the workflow and code of the original commit, so it does not pick
up a grader fix pushed afterwards. To grade an existing session with fixed
graders, run the workflow manually with `session_id` from a ref that has the
fix and that the environment allows (for example `main` after the fix is
merged), or push the fix to the pull request and add the label again (a new
analysis).

There is one evaluation Runtime, so `analysis` uses a repository-wide
`concurrency` group (`eval-harness-runtime`, `cancel-in-progress: false`):
image update and analysis from different pull requests run one at a time, so
a pull request never runs on another pull request's image. The build is a step
of `analysis` rather than its own job because every job that uses the
`eval-harness` environment needs its own approval; one job means one approval
per evaluation. GitHub keeps at most
one pending run per group, so a third request while one runs and one waits
replaces the waiting one. The `queued` job marks the commit "Queued for the
evaluation Runtime." before the lock, and the `cancelled` job turns a cancelled
evaluation (queued or running) into an error status and removes the label, so
adding it again re-runs the evaluation.

The run counts as completed only when the stream ends with `workflow_complete`
carrying a session ID **and** the session's `output/job_status.json` says
`Success`. The Runtime writes that file before it releases
`workflow_complete`. If the response stream breaks, the Runtime stops the run
(and records `Failed`), so there is nothing to wait for: `analysis` fails.
Runtime images built since 2026-10-07 (#134) write `job_status.json`; an older
image is never built by this workflow, and a session from one is reported as
`job_status_missing` rather than assumed successful. A failed S3 download is
reported as `download_failed`.

## Implemented now

- **Triggers** as above. `mark-not-evaluated` handles new commits.
  `analysis` runs for `labeled` (our two labels only), `opened` with one of
  them, and manual `workflow_dispatch`; pull requests from forks never reach
  it.
- **Manual run inputs:** `scenario` (empty means the `EVAL_SCENARIO`
  variable), `baseline_ref` (default `main`), `repeat` (sessions per side;
  1 is smoke, 2 or more compare, at most `EVAL_MAX_REPEAT`), `baseline_session_id` and
  `candidate_session_id` (re-download and grade two existing sessions without
  a build or analysis; both or neither, `repeat` 1) and `build_image` (default
  true; false uses the endpoints as they are). A re-grade does not change the
  commit status, since it does not evaluate the commit; its duration and cost
  show as unknown.
- **Run plan check** (first step after the checkout): `repeat` must be 1 to
  `EVAL_MAX_REPEAT`, and the sessions must fit in the 2-hour AWS role
  session: batches of `EVAL_MAX_PARALLEL` at about 25 minutes each, plus 30
  minutes for the builds. With the defaults (4 at once) that allows up to 5
  per side; at 2 at once, up to 3.
- **`build_image.py --rev <git revision> --endpoint <name>`**: the revision
  resolves to one commit, which gives both the tag `eval-<first 12
  characters>` and the source. Images go to the eval-only ECR repository
  `deep-insight-eval-runtime`. If it has the tag, no build. Otherwise `git
  archive` of `managed-agentcore/` at that commit goes to
  `s3://<Runtime bucket>/eval-harness/image-sources/<tag>.zip` and the
  `deep-insight-eval-image-builder` CodeBuild project builds and pushes it
  (about 2 minutes). A build still running after 25 minutes is stopped. Once
  the evaluation Runtime is READY (a cancelled run can leave it UPDATING), the
  endpoint is pointed at a version running the image pinned by digest, as
  described above. It refuses the users' Runtime. A failed build is reported
  as "Image build failed".
- **Not evaluated: `managed-agentcore/fargate-runtime/`.** Only the AgentCore
  Runtime images are rebuilt. Both endpoints (and the users' Runtime) start
  code-executor tasks from the same deployed ECS task definition, so a pull
  request's Fargate changes do not run here. The `analysis` job adds a warning
  (annotation and job summary) when a pull request touches that folder.
  Evaluating them would need a per-evaluation Fargate image and task
  definition.
- **`run_eval.py --qualifier <endpoint>`** invokes that endpoint and records
  the endpoint's own version, image and models in `config.json` (not the
  Runtime's latest; if the endpoint lookup fails, the latest is recorded with
  an `endpoint_error`), and the session's S3 key and URI in `run.json` (CI
  passes only the key, since the bucket name contains the account ID).
  `--code-commit` adds `evaluated_commit`. A re-grade (`--session-id`) records
  no runtime version, since the endpoint may have moved since the session ran.
- **`run_eval.py`**
  - `--no-grade`: run and download only. The exit status is 0 only if every
    run completed (see above) and downloaded at least one file.
  - `--session-id`: download an existing session instead of invoking the
    Runtime (one scenario, `--repeat 1`).
  - Scenario data is uploaded only when the S3 copy differs from the checkout
    (MD5 against the single-part ETag), so it always matches the CSV the
    recompute grader reads, without re-uploading the same 1.8 MB every run.
  - `config.json` also records the Runtime image and, in Actions, the run ID,
    ref and run URL.
- **`grade`**
  - Rules (`grade.py`) on every session of both sides, written to each run
    folder's `scores.json`. `core_pass` is reported, not gating: its thresholds
    (match rates, recompute counts) move from run to run.
  - `ci_gate.py` checks every candidate session for three kinds of problem:
    - run: the run did not complete or `job_status.json` is not Success
    - output: required artifacts are missing, or the report has `[n]`
      references with no citation
    - facts: the fact check confirmed a wrong statement, a required fact
      (`required_facts`, default `total_revenue`) was not stated correctly, or
      the check failed. A skipped check (no grade role) is not a problem.

    Smoke fails on any of them. Compare fails on output and facts (a wrong
    report is wrong however many sessions there are) but not on run, since an
    unfinished session is a failed sample in the table. The first reason goes
    into the commit status, e.g. "Evaluation failed: wrong facts:
    total_revenue". The ratio thresholds of `core_pass` are shown, not gating.
  - `compare.py eval_results/ci/baseline eval_results/ci/candidate`: rates
    with Wilson intervals, means ± std, Δ with a bootstrap interval (▲/▼ only
    with at least 5 a side), pass^k. It goes under the table in the job
    summary and into `eval-scores`.
  - **Factcheck** (`python -m graders.factcheck <side dirs> --scenario`): the
    answer-key fact check on every session of both sides. The model gets the
    fact definitions without the answers and quotes every statement the report
    makes about them; code checks that each quote is in the report and
    compares the number (display rounding, ratios as %, rankings by
    position); mismatches and unclear scopes go back to the model with the
    answer. A statement is `wrong_confirmed` only when code and the model both
    say wrong (that fails `core_pass`, like a missing required fact); when they
    disagree it is `needs_review`. Results are cached in `factcheck.json` per
    report and checker version. The Factcheck step itself fails only if the
    check could not run at all; wrong facts fail the candidate check above. Answer keys: `answer_keys/<dataset>.json`, built from the data by
    `answer_keys/build_answer_key.py`; scenarios point to them with
    `answer_key`. They are never uploaded, so the agents cannot see them.
    Model and settings: `config/llm.yaml` (`graders/llm.py`, shared with the
    LLM Judge and Pairwise later).
  - LLM Judge and Pairwise are entry points that receive the side folders and
    print Hello World.
  - `ci_summary.py`: one column per side; with one session the session's own
    values, with several the counts (completed, Success, core_pass) and means
    (duration, cost), plus the S3 copy folder. Then a **Factcheck** table per
    side: each answer-key fact the reports stated, what they said, the answer,
    the verdicts and a quote, wrong ones first.
  - **Where the details are.** Each run folder keeps `scores.json` (every
    grader, `core_pass` and its reasons) and `factcheck.json` (every statement
    the fact check looked at: quote, stated value, code verdict, the model's
    reason, final status). Both are in the `eval-scores` artifact (14 days)
    and, through `ci_store_scores.py`, next to the session copy in S3:
    `eval-harness/runs/<run>/<side>/<i>/scores.json`, `factcheck.json`.
- **Commit status** `Eval harness / evaluated commit`: pending ("Queued")
  from `queued`, pending ("Analysis running") when `analysis` starts, failure
  or error if it does not complete, success, failure or error when `grade`
  ends, and error from `cancelled`. Success says which it was: "Smoke passed
  (1 session per side): run, output and facts OK. Not a comparison." or
  "Compared n sessions per side; no wrong facts."; a failure gives the first
  reason from `ci_gate.py`.
- **AWS account ID stays out of GitHub.** The repository is public, so logs,
  job summaries and artifacts can be read by any signed-in user. The two ARNs
  are environment secrets (printed as `***`), the account ID is masked with
  `::add-mask::` right after the AWS login, and `ci_scrub.py` replaces it with
  `<aws-account-id>` in the run folder's text files before the upload.
  Internal copies (S3, CloudWatch, local runs) keep the real values.
- **Timeouts:** `analysis` 120 minutes (two build steps of 30, `run_eval.py
  --timeout 3000`), `grade` 30 minutes (Factcheck 15: about 2 model calls of
  1 to 3 minutes per session).

### Configuration

GitHub environment `eval-harness`:

| Name | Kind | Value |
|---|---|---|
| `EVAL_AWS_ROLE_ARN` | secret | role from `infra/github-oidc.yaml` |
| `EVAL_RUNTIME_ARN` | secret | evaluation Runtime (`eval_runtime.py create`) |
| `EVAL_REGION` | variable | `us-west-2` |
| `EVAL_SCENARIO` | variable | scenario for labeled runs, e.g. `jungle_market_simple` |
| `EVAL_IMAGE_BUILDER` | variable | optional; CodeBuild project, default `deep-insight-eval-image-builder` |
| `EVAL_COMPARE_REPEAT` | variable | optional; sessions per side for `evaluation_compare`, default 3 |
| `EVAL_MAX_REPEAT` | variable | optional; largest `repeat` accepted, default 5 |
| `EVAL_MAX_PARALLEL` | variable | optional; sessions at once, both sides together, default 4 |

The environment's required reviewers approve each `analysis` run. Its
deployment branch policy must allow the refs the workflow runs on: for
`pull_request` events that is `refs/pull/<number>/merge`, so add the pattern
`refs/pull/*/merge`; for manual runs, the selected branch.

GitHub environment `eval-harness-grade` (for `grade`): **no required
reviewers**, the same deployment branch policy (`main`, `refs/pull/*/merge`).

| Name | Kind | Value |
|---|---|---|
| `EVAL_GRADE_ROLE_ARN` | secret | `GradeRoleArn` output of `infra/github-oidc.yaml` |
| `EVAL_REGION` | variable | `us-west-2` |

GitHub creates an environment the first time a job names it, with no rules;
set the branch policy and the secret before relying on it.

AWS side, once per account (`infra/github-oidc.yaml`):

```bash
aws cloudformation deploy --region us-west-2 \
  --stack-name deep-insight-eval-harness-github \
  --template-file eval-harness/infra/github-oidc.yaml \
  --capabilities CAPABILITY_NAMED_IAM \
  --parameter-overrides EvalRuntimeArn=<eval runtime ARN> BucketName=<its S3_BUCKET_NAME>
```

It creates the GitHub OIDC provider (skip with `CreateOidcProvider=false` if
the account has one) and a role that only
`repo:aws-samples/sample-deep-insight:environment:eval-harness` can assume,
for at most 2 hours, and a grade role that only
`repo:aws-samples/sample-deep-insight:environment:eval-harness-grade` can
assume, for at most 1 hour, allowed to call only the grader model
(`GraderModelId`, default `global.openai.gpt-6-astra`; keep it equal to
`config/llm.yaml`) and to put files under `eval-harness/runs/` (the grading
results; no reads, no deletes). The analysis role can invoke the evaluation Runtime, read its
configuration, put and get `uploads/eval-*`, `deep-insight/feedback/*` and
`eval-harness/runs/*` (the session copies), and list and get
`deep-insight/fargate_sessions/*`. It cannot delete anything and cannot
invoke the Runtime that serves users.

Then the image builder (`infra/eval-image-builder.yaml`):

```bash
aws cloudformation deploy --region us-west-2 \
  --stack-name deep-insight-eval-image-builder \
  --template-file eval-harness/infra/eval-image-builder.yaml \
  --capabilities CAPABILITY_IAM \
  --parameter-overrides SourceBucketName=<Runtime S3_BUCKET_NAME> \
    EvalRuntimeArn=<eval runtime ARN> EvalRuntimeRoleArn=<its execution role ARN>
```

It creates the eval-only ECR repository `deep-insight-eval-runtime` (it keeps
the newest 100 images), the CodeBuild project (ARM64, privileged for Docker)
and its role. The build role can read the source zips and push **only to the
eval repository**, so neither `build_image.py` nor an overridden buildspec can
write the repository the users' Runtime pulls from (its `latest` or any other
tag). The buildspec's `eval-*` tag check only catches mistakes early. The
evaluation Runtime's execution role must be able to pull from the eval
repository. The stack also adds a policy to the GitHub role: upload source
zips, start, read and stop that build, describe the eval repository and its
images, and update only the evaluation Runtime (passing only its own
execution role).

### Not done yet

- Reusing baseline sessions: look up earlier baseline copies of the same
  `managed-agentcore/` tree, scenario and Runtime settings and grade them
  instead of running them again (plans/repeated-runs.md, PR-2).
- No retention for `eval-harness/runs/`: the copies stay until removed. A
  lifecycle rule belongs to the bucket's own stack, not to this harness.
- Source zips are not cleaned up: each built commit leaves one in S3 (ECR
  expires images beyond the newest 100).
- Evaluating `managed-agentcore/fargate-runtime/` changes (see above).
- The real LLM Judge and Pairwise graders, Langfuse logging and a
  merge-blocking verdict (#175).

## References

- [GitHub Actions workflow syntax: steps and job dependencies](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax)
- [Using jobs: `needs`](https://docs.github.com/en/actions/how-tos/write-workflows/choose-what-workflows-do/use-jobs)
- [Deployment environments](https://docs.github.com/en/actions/how-tos/deploy/configure-and-manage-deployments/manage-environments)
- [Configuring OpenID Connect in AWS](https://docs.github.com/en/actions/how-tos/secure-your-work/security-harden-deployments/oidc-in-aws)
- [Events that trigger workflows: pull_request](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#pull_request)
