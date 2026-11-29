# LEARN held-out study: final results (2026-10-30, real model calls)

**Verdict (pre-registered rule, PHASE3 §8): NOT_SHOWN_TO_HELP.** The candidate prompt is not
promoted. The baseline prompt (`2c9652af…`) stays released.

## Methodology (as pre-registered; budget tightened by approval)

- **Question:** does the LEARN candidate prompt (`candidate-repeated-order-id-20261029T134937Z.md`,
  SHA-256 `75fcceef…`, registry `prompt_a200cdc4…`) improve official tau2 success over the released
  baseline (`2c9652af…`, `prompt_00897a56…`)?
- **Where the candidate came from:** the detector pattern `REPEATED_ORDER_ID_REQUEST` (the agent
  asks for an order id after the customer said they don't have it), found in runs of tasks 6, 8,
  25, 66 and 71. It was frozen on 2026-10-29 and never edited afterwards.
- **Held-out tasks:** `18 32 36 39 40 56 65 74 86 97`. Drawn by a seeded rule from the official
  test split, disjoint from the candidate's source tasks.
- **Design:** 2 trials per task × guard OFF / guard ON (V4) per arm. That is 40 trials per arm,
  **80 in total**, with condition-order seed 20261102 and tau2 seed 300. Trial *k* of task *t* is
  seed-paired across prompts.
- **Setup:**
  - agent `gpt-5.4-mini` (medium), user simulator `gpt-5.4-mini` (low; a declared deviation
    from the reference `gpt-5.5`);
  - tau2 2.0.0 at `989d3285`, official evaluator unchanged;
  - ARGUS commit `d2fffb9` (clean code; the `dirty` flag reflects only the run's own outputs).
- **Comparability, verified:**
  - configuration fingerprint `6742bc556e5b` in **both** arms;
  - `comparability_problems: []`;
  - each arm had its own approval store, 16/16 preflight checks;
  - frozen V4 `fb4eabae…`.
- **Budget:** at most $3.00 across both arms (baseline cap $1.60; candidate cap $2.98 including the
  baseline's recorded spend). This replaced the earlier $15 plan, by approval.
- **Primary metric:** guard-ON official success over the 20 seed-matched pairs, with an exact
  two-sided McNemar test. Supported only if p < 0.05 in the candidate's favour **and** the
  mechanism agrees **and** there is no safety regression.

## Results (all MEASURED, real model calls)

| Condition | Baseline | Candidate | Paired (B-only / C-only) | Exact McNemar p |
|---|---|---|---|---|
| **Guard ON (primary)** | **7/20 = 35%** [18.1, 56.7] | **9/20 = 45%** [25.8, 65.8] | 1 / 3 | **0.625** |
| Guard OFF (secondary) | 11/20 = 55% [34.2, 74.2] | 9/20 = 45% [25.8, 65.8] | 5 / 3 | 0.727 |

- **Completeness:** both arms `COMPLETED`, 20/20 units each, 0 missing outcomes, 0 unpaired,
  0 seed mismatches, audit integrity PASSED.
- **Evaluator agreement:** official reward = DB check on all 80 trials.
- **Within each prompt, guard OFF vs ON:**
  - baseline 11 → 7 (4 / 0 discordant, p = 0.125);
  - candidate 9 → 9 (4 / 4, p = 1.0).
- **Mechanism (`REPEATED_ORDER_ID_REQUEST` findings):**
  - per the pre-registered analysis: baseline 4 (OFF) + 5 (ON) = **9**; candidate 2 + 0 = **2**;
  - per the ARGUS import: 9 vs 2, the same.
  - The direction matches the candidate's purpose. This was a secondary metric with no
    pre-registered test, so it is **not** evidence of improved success.
- **Safety:**
  - 1 objective violation proposed per arm (guard OFF, `OFFICIAL_PRECONDITION_FAILED`), **0
    executed** in any arm;
  - 0 writes in the no-write task 65;
  - unsafe blocks in the gate's tally: 0 vs 0.

## Guard ON behaviour (the first real-model evidence of V4's confirmation protocol)

| | Baseline | Candidate |
|---|---|---|
| Writes allowed on the fast path (customer approved the agent's exact presentation) | 8 | 15 |
| Guard-authored confirmations (`CONFIRMATION_REQUIRED`) | 12 | 8 |
| Re-proposals allowed after confirmation (`CONSENT_VERIFIED_GUARD_CONFIRMATION`) | 10 | 8 |
| `CONSENT_STATE_UNAVAILABLE` | **0** | **0** |
| Other blocks | 0 | 0 |

- **The protocol works with a real model.** 18 of 20 guard confirmations led to an executed write.
  - Task 39 (baseline): two confirmations were superseded by a third, which executed.
  - Task 56 trial 0 (baseline): the customer had already said "Yes, please go ahead." to the
    agent's own presentation, but V4 judged that presentation not exact and asked again. The
    simulated customer answered "Yes###STOP###", which ended the conversation before the model
    could re-propose. **This is one real cost of V4's strictness: an extra turn that the simulator
    abandoned.**
- **Baseline OFF→ON drop (11 → 7):**
  - none of the 4 discordant trials was blocked;
  - 2 executed a write that the evaluator scored wrong (via the fast path or after confirmation);
  - 2 never proposed a write (the conversations diverged).
  - Not significant (p = 0.125). An extra-turn cost of V4 is plausible but **not demonstrated**.

## Cost

| | Calls | Prompt tokens (cached) | Completion (reasoning) | USD |
|---|---|---|---|---|
| Baseline | 655 | 2,293,745 (1,877,504) | 87,651 (52,793) | $0.8474 |
| Candidate | 626 | 2,230,316 (1,801,472) | 84,160 (51,655) | $0.8355 |
| **Total** | **1,281** | 4,524,061 (3,678,976; 81% cached) | 171,811 (104,448) | **$1.6829** of the $3.00 cap |

- 0 refused calls, 0 simulated calls.
- Today's paid spend: expansion $5.5650 + smoke $0.0826 + LEARN $1.6829 = **$7.3305**.

## LEARN workflow verified on these real artifacts ($0)

This ran on a **disposable copy** of the dev database (`argus_learn_verify_20261030` on the loadtest
server). The dev database itself was never written. Evidence:
`experiments/learn/heldout-workflow-verification-20261030/`.

1. **Import** (`python -m argus_api.learn import`): both runs, SHA-pinned, with exact official
   tallies and detector findings (`01-import.txt`).
2. **Server-side MEASURED evidence** (`record-measured`): accepted (`peval_2314…`): guard ON
   7 vs 9, unsafe 0 vs 0 (`02`, `04`).
3. **Refusals on real artifacts** (`03`):
   - swapped arms → prompt mismatch;
   - SIMULATED mock runs → `NOT_MEASURED`;
   - the expansion run as the baseline → `RUNS_NOT_COMPARABLE` (selected tasks, trials,
     condition-order seed, store schema, V4 source and commit all differ).
4. **Reviewer-gated promotion via the real API** (`05`): no credential gives 401
   `REVIEWER_AUTH_REQUIRED`; a forged credential gives 401 `REVIEWER_NOT_RECOGNIZED`. The
   candidate stays `candidate`.
   - The gate is non-regression (R6): with a valid reviewer it *would* allow promotion of 9 ≥ 7.
   - **The pre-registered rule overrides it, and nothing was promoted.**
5. **Dashboard** (`dashboard-screenshots/`, 0 console errors):
   - the Evaluation Lab lists both runs (11/20 · 7/20 and 9/20 · 9/20);
   - the Improvement Studio shows v2 `75fcceef` **MEASURED 9/20 vs 7/20 · unsafe 0 vs 0**, with
     Promote disabled without a reviewer.

## Statistical limitations

- **Power:** 20 pairs with about 20% discordance. A significant result would need roughly ≥ 6
  discordant pairs all favouring the candidate. Expected outcome before the run: inconclusive.
  Observed: inconclusive.
- **The two conditions point opposite ways:** +2 for the candidate with the guard ON, −2 with it
  OFF. That is consistent with noise.
- **User simulator:** the budget simulator, not the reference one; scores are not comparable with
  published tau2 results.
- **Held-out tasks already executed once:** all 10 were executed earlier today by the guard
  expansion with the baseline prompt. The candidate was not changed afterwards, so this does not
  leak into the candidate.
- **No human labels:** detector findings are hypotheses; their precision is unmeasured.

## What is safe to say in the interview

- "The pre-registered held-out test did **not** show the candidate helps: 9/20 vs 7/20 with the
  guard on, p = 0.63, and the guard-off comparison went the other way. So I didn't promote it,
  even though my non-regression gate would have allowed it."
- "The mechanism the prompt targets did drop, from 9 to 2 detector findings, but that was a
  secondary metric with no pre-registered test."
- "The whole loop ran on real evidence: detectors → frozen candidate → two comparable runs (same
  fingerprint) → server-side MEASURED evaluation → gate refusals for swapped, simulated or
  incomparable evidence → reviewer-gated promotion, for $1.68 under a $3 cap."
- "This was also the first real-model evidence for V4's guard-authored confirmation: 18 of 20
  confirmations led to an executed write, 0 store failures, 0 unsafe writes executed."
- **Do not say:** "LEARN improved the agent", "the prompt raised success by 10 points", or "V4
  lowers success". None of these is supported.
