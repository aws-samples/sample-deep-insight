# 계획: baseline/candidate 반복 실행 비교 (#179)

상태: PR-1 (3~5절, 7~9절) 과 S3 평가 폴더 (4-1절) 는 #180 에서 구현. PR-2 (6절) 와 PR-3 은 남음.
전제: #178 (baseline/candidate 를 한 평가 Runtime 의 두 endpoint 에서 실행) 머지됨.

정한 것 (2026-12-23): compare 기본 n=3, 라벨 `evaluation_compare`, smoke 는 core_pass 비율 기준을 표시만,
평가 폴더 이름은 UTC 시각 + PR 번호, fargate_sessions 원본은 그대로 둔다.

## 1. 배경

#178 의 검증 run 47957602835 에서 baseline 과 candidate 는 `managed-agentcore/`
tree hash 가 같았다 (`29e89acb1afaebe6f0b1d3f13d714c71423b7d77`, main 2c6fa9a 와
PR 306c95e). 같은 코드인데 결과는 이렇게 달랐다.

| 항목 | baseline | candidate |
|---|---|---|
| 비용 | $2.08 | $7.33 |
| 소요 시간 | 11.6분 | 19.0분 |
| Reporter 입력 토큰 | 0.19M | 2.31M |
| 코드 실행 횟수 | 63 | 130 |
| Rules core_pass | True | True |

비용 차이 $5.25 중 $4.67 이 Reporter 에서 나왔다. 그 전 run 에서는 같은 코드의
baseline 이 Rules 를 통과하지 못한 적도 있다. 즉 세션 1개씩 비교하면 코드 차이와
실행마다 생기는 흔들림을 구분할 수 없다.

`compare.py` 는 이미 이 문제를 다룬다.

- pass/fail 지표: 95% Wilson 구간
- 수치 지표: 평균 ± 표준편차
- Δ: 95% bootstrap 구간. 한쪽당 5회 이상이고 구간이 0 을 포함하지 않을 때만 ▲/▼ 표시
- pass^k: k 번 연속 통과할 확률
- 한 태그 안에서 git SHA, Runtime 버전, 모델 구성이 섞이면 경고

#178 의 폴더 구조 `eval_results/ci/<side>/<run 폴더>/scores.json` 은 compare.py 가
읽는 "태그 폴더 / run 폴더" 구조와 같다. 빠진 것은 한쪽당 여러 세션을 돌리는 부분과
그 결과를 compare.py 에 넘기는 부분이다.

## 2. 목표와 범위

목표

- 한쪽당 n 개 세션을 돌리고 compare.py 표를 job summary 에 올린다.
- 단일 실행 결과는 "명백한 고장" 확인용으로만 쓴다.
- 같은 baseline 을 매번 다시 돌리지 않도록 baseline 표본을 저장하고 재사용한다.

범위 밖

- merge 차단 판정 자체 (#175 에서 다룬다. 여기서는 판정에 쓸 숫자를 만든다)
- Factcheck, LLM Judge, Pairwise 의 실제 구현 (지금은 entry point)
- `fargate-runtime/` 평가 (CI.md 의 "Not evaluated" 그대로)

## 3. 두 가지 모드

| 모드 | 시작 | 한쪽당 세션 수 | 결과 쓰임 |
|---|---|---|---|
| smoke | `evaluation_needed` 라벨 (지금과 같음) | 1 | 명백한 고장만 실패 처리 |
| compare | 새 라벨 `evaluation_compare` 또는 수동 실행 `repeat` 입력 | 기본 3, 최대 `EVAL_MAX_REPEAT` | compare.py 표 |

- n=3 은 경향을 보는 용도다. compare.py 는 5회 미만이면 Δ 를 표시하지 않는다.
  변화라고 말하려면 n=5 가 필요하다.
- compare 라벨도 smoke 와 같은 규칙을 따른다: 새 커밋이 오면 라벨을 떼고 pending.
  두 라벨 모두 `mark-not-evaluated`, `queued`, `cancelled` 의 조건에 넣는다.
- 수동 실행 입력: `repeat` (숫자, 기본 1). 1 이면 smoke, 2 이상이면 compare.

## 4. 한쪽당 n 개 세션 실행

`analysis` job 의 run 단계를 바꾼다.

- 이미지 빌드와 endpoint 고정은 지금처럼 한쪽당 한 번 (`build_image.py`).
- 각 쪽에서 `run_eval.py --repeat 1 --first-repeat i` 프로세스를 n 개 띄운다.
  `--first-repeat` 덕분에 같은 태그 아래 run 폴더 번호가 겹치지 않는다.
- 동시 실행 상한: 환경 변수 `EVAL_MAX_PARALLEL` (기본 4, baseline 과 candidate 합계).
  평가 Runtime 은 사용자 Runtime 과 Fargate, Bedrock 할당량을 같이 쓴다.
  상한을 넘는 세션은 앞 세션이 끝나면 시작한다 (`xargs -P` 또는 작은 Python 스케줄러).
- baseline i 와 candidate i 를 같은 시각에 짝지어 시작한다. 시간대별 Bedrock 지연이
  한쪽에만 몰리지 않게 하기 위함이다.
- 폴더: `eval_results/ci/<side>/<scenario>-<시각>-<i>/` (run_eval.py 의 지금 이름 규칙).
  로그: `logs/<side>-<i>.log`, 화면 접두어 `[<side>#<i>]`.
- 세션 하나가 실패해도 나머지는 계속 돈다. 실패한 세션도 run 폴더와 run.json 을 남기고,
  compare.py 에서 core_pass=false 로 세어진다 (빠진 표본이 아니라 실패 표본).
- timeout: smoke 는 지금 값. compare 는 `ceil(2n / EVAL_MAX_PARALLEL)` 묶음 × 20분 +
  빌드 30분으로 잡는다. job 최대 6시간, OIDC 세션 2시간 제약이 있으므로
  n 과 병렬 상한으로 2시간 안에 끝나게 제한한다 (아래 7절).
- job outputs 의 `*_s3_key` 는 쪽마다 하나에서 목록 (JSON 배열) 으로 바뀐다.

## 4-1. S3 평가 폴더

런타임과 Fargate 코드 실행기는 세션을 항상 `deep-insight/fargate_sessions/<session_id>/` 에 쓴다.
사용자 세션과 같은 버킷, 같은 prefix 이고, 경로는 두 코드에 고정돼 있다 (Fargate 이미지는 평가에서 다시 빌드하지 않는다).
그래서 세션이 끝나면 `run_eval.py --archive-key` 가 S3 안에서 복사해 workflow run 하나를 한 폴더에 모은다.

```text
eval-harness/runs/20261201-011023-pr178/      UTC 시작 시각 + PR 번호 (수동 실행은 -manual)
  baseline/1/   run.json config.json usage.json events.jsonl session/...
  candidate/1/
  baseline/2/   (compare: 세션마다 하나)
```

- 원본은 지우지 않는다. 그 prefix 에 사용자 세션도 있어서 GitHub 역할에 삭제 권한을 주지 않는다.
- 복사가 실패하면 `run.json` 의 `archive_error` 로 남기고 세션은 실패로 보지 않는다.
- 보관 기간은 버킷 쪽 lifecycle 로 정할 일이라 이 PR 에서는 두지 않는다.

## 5. 채점

`grade` job:

1. 각 run 폴더에 Rules (`grade.py`) 를 돌려 `scores.json` 을 만든다.
2. smoke 게이트 (아래) 를 확인한다.
3. compare 모드면 다음을 돌려 job summary 에 붙인다.

   ```bash
   python compare.py eval_results/ci/baseline eval_results/ci/candidate \
     --scenario "$SCENARIO" --out results/compare.md
   ```

4. Pairwise 는 i 번째 baseline 과 i 번째 candidate 를 짝지어 승률로, LLM Judge 는
   쪽마다 평균으로 낸다 (실제 채점기가 생긴 뒤).
5. `ci_summary.py` 의 두 열 표는 쪽마다 대표 1개 대신 "n 회 중 core_pass 몇 회, 비용
   평균, 시간 평균" 으로 줄인다. 자세한 표는 compare.md 에 둔다.

smoke 게이트 (명백한 고장만): candidate 쪽 run 마다

- run status 가 completed, `job_status.json` 이 Success
- 필수 산출물 존재 (`all_required_ok`)
- 깨진 인용 0 (`broken_citation_refs == 0`)

core_pass 의 비율 기준 (match_rate 0.95, recompute_match_rate 1.0 등) 은 실행마다
흔들리므로 smoke 에서는 표시만 하고 실패 처리하지 않는다. 이 점이 지금 동작과 다르다:
지금은 candidate 의 core_pass=false 가 grade 실패다.

## 6. baseline 표본 저장과 재사용

baseline 은 대부분 main 이고 PR 마다 같은 코드다. 매번 n 회 다시 돌리면 비용이 두 배다.

- 위치: 4-1절의 `eval-harness/runs/` 복사본을 그대로 쓰고, 찾기 위한 색인만 둔다:
  `eval-harness/baselines/<scenario>/<tree hash>/<settings hash>.json` (복사본 key 목록)
  - tree hash: `git rev-parse <baseline rev>:managed-agentcore` (#178 검증에서 본 그 값)
  - settings hash: 다음을 정렬한 JSON 의 sha256 앞 12자
    - 이미지 digest
    - Runtime 환경 변수 중 모델과 동작 설정 (`*_MODEL_ID` 등, 버킷 이름 같은 계정 값 제외)
    - `config/scenarios.yaml` 의 해당 시나리오 정의와 데이터 CSV 의 MD5
- 저장 대상: 채점 전 run 폴더 전체 (세션 산출물 포함). 계정 ID 는 S3 안이므로 지우지 않는다.
  GitHub artifact 로 나갈 때만 지금처럼 `ci_scrub.py` 를 거친다.
- 재사용: 저장된 표본이 n 개 이상이면 baseline 은 돌리지 않고 가장 최근 n 개를 내려받는다.
  모자라면 모자란 수만 돌리고, 돌린 것은 다시 저장한다.
- 채점기 버전이 바뀌어도 재사용할 수 있게, 저장은 채점 전 run 폴더로 한다. 채점은 매번 다시 한다.
- 수동 실행 입력 `fresh_baseline` (boolean) 으로 재사용을 끌 수 있게 한다.
- 보관: S3 lifecycle 로 `eval-harness/baselines/` 90일 만료 (기본값, 아래 결정 사항).
- IAM: GitHub 역할에 `eval-harness/baselines/*` 의 Get, Put, List 를 추가한다
  (`infra/github-oidc.yaml`). 지금 허용 prefix 는 `uploads/eval-*`, `deep-insight/feedback/*`,
  `deep-insight/fargate_sessions/*`.

주의: tree hash 가 같아도 Fargate 코드 실행기 이미지가 바뀌면 결과가 달라질 수 있다.
settings hash 에 ECS task definition revision 을 넣는다.

## 7. 비용과 용량

- 세션 1개: $2~7, 10~20분 (jungle_market_simple 기준, run 47957602835).
- compare n=3: 세션 6개, $15~45, 병렬 4 로 약 40분.
- compare n=5: 세션 10개, $25~70, 병렬 4 로 약 60분.
- baseline 재사용이 되면 candidate 쪽만 들어서 대략 절반.
- 상한: `EVAL_MAX_REPEAT` (기본 5). 이보다 큰 `repeat` 입력은 거절한다.
- 할당량: Fargate 동시 task 와 Bedrock 분당 토큰을 사용자 Runtime 과 같이 쓴다.
  `EVAL_MAX_PARALLEL` 을 넘기지 않는다. 처음에는 2 로 시작해 throttling 지표를 보고 올린다.

## 8. 결과 보고와 commit status

| 결과 | status | 설명 |
|---|---|---|
| smoke, 고장 없음 | success | "Smoke passed (1 run per side). Not a comparison." |
| smoke, 고장 | failure | 고장 항목 |
| compare 완료 | success | "Compared n runs per side; see summary." |
| compare 중 세션 일부 실패 | success | 실패도 표본으로 세고 표에 표시 |
| 실행 자체 실패 (빌드, 인증 등) | failure | 지금과 같음 |

compare 결과로 실패 처리할지는 #175 에서 정한다. 이 계획의 범위에서는 compare 가
status 를 실패로 바꾸지 않는다.

## 9. 테스트 계획

- 단위 테스트
  - 병렬 스케줄러: 상한 지키기, 한 세션 실패 시 나머지 계속, 폴더 번호 겹치지 않음
  - settings hash: 계정 값이 빠지는지, 모델 ID 하나 바뀌면 hash 가 바뀌는지
  - 표본 재사용: n 이상이면 실행 0, 모자라면 모자란 수만 실행 (가짜 S3)
  - smoke 게이트: 비율 기준 실패는 통과, 깨진 인용은 실패
  - `ci_summary.py` 의 n 회 요약
- 워크플로
  - actionlint
  - 수동 실행 `repeat=1` 이 지금 동작과 같은지
  - `repeat=3` 실제 실행 1회: 세션 6개, compare.md 생성, 계정 ID 0건
  - baseline 재사용 확인: 같은 main 으로 두 번째 실행 시 baseline 0회 실행
  - 라벨 `evaluation_compare` 추가, 새 커밋 시 라벨 제거

## 10. 정할 것

1. compare 기본 n: 3 (경향, 저렴) 또는 5 (Δ 표시 가능)
2. 라벨 이름 `evaluation_compare` 로 할지, 라벨 하나에 수동 입력만 둘지
3. smoke 에서 core_pass 비율 기준을 실패로 볼지 (이 계획은 "표시만")
4. baseline 표본 보관 기간 (제안 90일)
5. 한 번 실행의 비용 상한을 둘지 (예: 예상 비용이 $X 넘으면 거절)

## 11. PR 나누기

| PR | 내용 | 바뀌는 파일 |
|---|---|---|
| PR-1 (#180, 구현) | 한쪽당 n 회 실행, compare.py 를 summary 에, smoke 게이트, S3 평가 폴더 | `.github/workflows/eval-harness.yml`, `run_eval.py --archive-key`, 새 `ci_runs.py`, 새 `ci_gate.py`, `ci_summary.py`, `infra/github-oidc.yaml`, `CI.md`, tests |
| PR-2 | baseline 표본 저장과 재사용 | 새 `baseline_store.py`, workflow, `infra/github-oidc.yaml`, `CI.md`, tests |
| PR-3 | compare 결과를 판정에 연결 | #175 과 함께 |

PR-1 만으로도 "같은 코드인데 다르게 나온 것" 을 숫자로 볼 수 있다. PR-2 는 비용을 줄인다.

---

## English summary

Plan only, no code. Follows #178 (baseline and candidate on two endpoints of one
evaluation Runtime). Tracks #179.

Why: in run 47957602835, baseline and candidate had the same `managed-agentcore/`
tree hash, yet cost $2.08 vs $7.33 and took 11.6 vs 19.0 minutes; the Reporter
accounted for $4.67 of the $5.25 gap. One session per side cannot separate a code
change from run-to-run variance. `compare.py` already reports Wilson intervals,
mean ± std, bootstrap deltas (flagged only with at least 5 runs per side) and
pass^k, and #178's folder layout `eval_results/ci/<side>/<run>/` is already what
it reads.

Plan:

1. Two modes. Smoke (`evaluation_needed`, 1 run per side) fails only on hard
   failures: incomplete run, `job_status` not Success, missing required
   artifacts, broken citation refs. Compare (`evaluation_compare` label or a
   manual `repeat` input, default 3, capped by `EVAL_MAX_REPEAT`) runs n
   sessions per side and puts the `compare.py` table in the job summary.
2. Run n sessions per side with `run_eval.py --first-repeat i`, pairing
   baseline i with candidate i, under an `EVAL_MAX_PARALLEL` cap (start at 2)
   because the evaluation Runtime shares Fargate and Bedrock quotas with the
   users' Runtime. A failed session counts as a failed sample.
3. Store baseline samples (ungraded run folders) in S3 under
   `eval-harness/baselines/<scenario>/<tree hash>/<settings hash>/`, where the
   settings hash covers the image digest, model settings, scenario definition,
   data MD5 and the ECS task definition revision. Reuse them when at least n
   exist, run only the missing ones otherwise. Grading always reruns.
4. Cost: $2 to $7 per session; n=5 is about $25 to $70 and an hour at 4 in
   parallel, roughly half with baseline reuse.
5. Compare mode does not fail the commit status; gating on it is #175.

Open decisions: default n (3 or 5), label names, whether smoke fails on the
core_pass ratio thresholds, baseline retention (90 days proposed), a per-run
cost cap.

Split: PR-1 repeat and compare in CI, PR-2 baseline store and reuse, PR-3 gating
with #175.
