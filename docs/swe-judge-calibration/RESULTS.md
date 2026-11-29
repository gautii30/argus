# SWE-agent judge calibration: final results (stage 2, 2026-10-30)

**Data:** HISTORICAL EXTERNAL AGENT TRAJECTORIES from `nebius/SWE-agent-trajectories@68195a14`.
These are recorded runs of an open-weight SWE-agent, **not ARGUS executions**.
- **Benchmark truth:** the dataset's hidden-test outcome (`target`); failure is the positive class.
- **Judge:** `gpt-5.4-mini-2026-03-17` at low reasoning effort, with frozen rubric
  `swe-judge-rubric-v1` (SHA-256 `40f8d421…`) and frozen input `swe-judge-input-v1`.
- **Source of every number:** `experiments/swe-judge-calibration/results/stage2-analysis-20261030.json`.

## Design (frozen before any paid call)

- **Exclusions:**
  - 9,397 rows without eval logs and 1,665 rows whose test patch never applied were excluded (no
    test evidence);
  - 68,974 eligible rows over 3,490 issues remain.
- **Sampling:**
  - instance-hashed split, one trajectory per issue;
  - stratified **calibration**: 50 failed + 50 resolved, of which 1 row (21808) was excluded for an
    evaluation-harness string inside its trajectory, leaving **99**;
  - simple-random **evaluation**: **200**, of which 1 judge output was invalid JSON, leaving
    **199** usable.
- **Spend:**
  - smoke: 10 calls, $0.0457;
  - stage 1: 189 calls, $0.8161;
  - stage 2: 100 calls, $0.4377;
  - **total: 299 calls, $1.2995**;
  - 0 API errors, 1 invalid output (0.3%), every call `finish_reason=stop`;
  - 1,399,034 input tokens, 55,601 output tokens, of which 41,394 were reasoning; latency
    averaged 1.74 s, with a maximum of 4.65 s.
- **Why 200 evaluation rows, not 300:** the frozen plan contains exactly 200. A third batch would
  have been drawn after seeing results, so it was not added.

## 1. Judge confusion matrices

| | Calibration (n=99) | Evaluation (n=199, vs hidden labels) |
|---|---|---|
| Judge failed / truly failed (TP) | 44 | 148 |
| Judge failed / truly resolved (FP) | 14 | 4 |
| Judge resolved / truly resolved (TN) | 36 | 17 |
| Judge resolved / truly failed (FN) | 5 | 30 |
| Sensitivity | **0.898** [0.782, 0.956] | 0.831 (148/178) |
| Specificity | **0.720** [0.583, 0.825] | 0.810 (17/21) |
| Accuracy | 80/99 (80.8%) | 165/199 (82.9%) |

Youden J on calibration is 0.618 (standard error 0.077).

## 2. Calibration-to-evaluation drift

- **Sensitivity:** fell from 0.898 to 0.831 (−0.067). The evaluation value is inside the
  calibration interval [0.782, 0.956], but toward its low end.
- **Specificity:** rose from 0.720 to 0.810 (+0.09). The evaluation value rests on only 21
  resolved trajectories.
- **Consequence:** the correction depends on calibration sensitivity transferring, and the
  judge missed more failures on evaluation than in calibration. That is why the corrected
  estimate stays low.

## 3–5. Failure rate: raw, corrected and truth

| | Estimate | 95% interval | Absolute error vs truth |
|---|---|---|---|
| **Benchmark truth** (hidden tests, the 199 usable rows) | **0.894** | [0.844, 0.930] Wilson | — |
| ARGUS raw judge | 0.764 | [0.704, 0.819] bootstrap | 0.131 |
| ARGUS Rogan–Gladen, unclamped | **0.783** | [0.634, 0.952] instance bootstrap | **0.112** |
| Shipped `/calibration/adjusted-failure-rate` (clamped, row bootstrap) | 0.783 | [0.627, 0.943] | 0.112 |

- **Bootstrap:** 4,000 draws, resampling instances in both samples. 3,971 were in range, **29
  (0.7%) fell outside [0, 1]** and were kept unclamped, and 0 were unidentifiable.
- **Did correction reduce the error?** Yes, but modestly: from 0.131 to 0.112 (−0.019).
  - The corrected point estimate is still 0.11 below the truth.
  - The corrected 95% interval **contains** the truth; the raw interval does **not**.
  - Stage 1 alone showed the same pattern (0.160 → 0.149).
- **Sensitivity check:** counting the one invalid output by its verdict text (NOT_RESOLVED, true
  failure) gives raw 0.765 and corrected 0.785, with errors 0.130 and 0.110, so the conclusion is
  unchanged. The primary result keeps the frozen rule that invalid outputs are excluded, never
  imputed.

## 6. Baselines

| Method | J (cal) | Raw | Corrected | 95% interval | Error |
|---|---|---|---|---|---|
| LLM judge | 0.618 | 0.764 | 0.783 | [0.634, 0.952] | 0.112 |
| Turn rule (failure if 20 or more agent turns; threshold fit outside the sample) | 0.350 | 0.395 | 0.671 | [0.361, **1.178**] | 0.224 |
| Always predict failure | 0 | 1.000 | unidentifiable | — | 0.105 (raw) |

- **Against the turn rule:** the judge is clearly better at telling runs apart, with about twice
  the Youden J and half the corrected error.
- **Against always predicting failure:** with 89% prevalence that trivial rule's raw error
  (0.105) is about the same as the corrected judge's (0.112).
  - It carries **no information about individual runs** and cannot be checked or corrected.
  - Its low error is only an artifact of high prevalence, and it would be badly wrong on a better
    agent.
  - This is the main "unfavourable" comparison, and we report it as such.

## 7. Performance by length, truncation and class

All 298 valid judgments:
- **Short vs long** (under 20 vs 20 or more turns): 142/187 (75.9%) vs 103/111 (92.8%).
- **Truncated vs full input:** 196/229 (85.6%) vs 49/69 (71.0%).
- **Calibration by truncation:**
  - truncated: sensitivity 35/36, specificity 24/34;
  - full: sensitivity 9/13, specificity 12/16.
- **Where the turn rule is wrong:** the judge is right on 105/138 (76.1%), so it is not mainly
  reading length.
- **By true class:**
  - evaluation: failed 148/178 (83.1%), resolved 17/21 (81.0%);
  - calibration: failed 44/49 (89.8%), resolved 36/50 (72.0%).
- **Interpretation:**
  - Truncation does not hide failures; the judge's misses concentrate in short, fully shown runs
    whose patches look plausible but fail hidden tests.
  - Several false alarms describe genuinely questionable code that still passed the narrower
    hidden tests. Test-derived truth is not code-quality truth.
  - Length and truncation are confounded here and cannot be separated.

## 8. What this establishes

- **The pipeline works on real data:** an imperfect LLM judge, calibrated on a small independent
  set with known outcomes, can be applied to **previously recorded, non-Retail agent
  trajectories**. The aggregate error is reported with an honest interval that covered the truth,
  where the uncorrected rate's did not.
- **The judge measurably beats the trajectory-length heuristic**, at about $0.0043 per trajectory
  and 1.7 s per judgment.
- **Rogan–Gladen correction moved the estimate in the right direction** but did **not** remove the
  bias. Calibration error rates transfer only approximately (sensitivity drift −0.07), and the
  remaining error is driven by that drift.
- **Pre-registered statistics behave as designed:**
  - a free 200-repetition sampling study showed about nominal coverage for the method;
  - the frozen rules caught a leaked row, an invalid output and an in-sample threshold bias;
  - nothing was clamped or imputed.

## 9. What it cannot establish

- **Not individual correctness:** an aggregate rate says nothing about whether any single
  judgment is right.
- **Not code correctness:** test-derived labels are not ground truth for code correctness. Hidden
  tests are narrow, so the judge and the tests can disagree for good reasons.
- **Not transfer to other settings:** the 99 calibration labels came from the same dataset and
  agent family. Nothing here shows that sensitivity and specificity carry over to other agents,
  domains, prompts or a later model version. Each needs its own labelled calibration sample.
- **Without trustworthy labels, nothing can be calibrated:**
  - the judge's error cannot be measured;
  - the correction cannot be computed;
  - the right output is "not measured", not a number.
- **Not precision:** the corrected interval is still wide (0.63–0.95). Narrowing it needs a
  stronger judge (higher J) or more labelled calibration data.
- **Not live behaviour:** nothing here is an ARGUS execution or a measurement of live agent
  behaviour.
