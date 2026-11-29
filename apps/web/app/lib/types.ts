export type Provenance = "SIMULATED" | "LIVE" | "UNLABELED";

/** A rate with its population; value is null unless status is MEASURED (n >= min_rate_sample). */
export type RateValue = {
  value: number | null;
  numerator: number;
  denominator: number;
  status: "MEASURED" | "INSUFFICIENT_SAMPLE" | "NOT_MEASURED";
};

export type Population = {
  events: number;
  events_with_outcome: number;
  guard_decisions: number;
  guard_blocks: number;
  /** null for UNLABELED: counted, never rated. */
  task_success: RateValue | null;
  guard_block_rate: RateValue | null;
};

export type Overview = {
  populations: Record<Provenance, Population>;
  min_rate_sample: number;
};

export type Trace = {
  event_id: string;
  trace_id: string;
  event_type: string;
  agent_version: string;
  duration_ms: number | null;
  task_success: boolean | null;
  provenance: Provenance;
  occurred_at: string;
  payload: {
    simulation?: string;
    proposed_action?: string;
    action?: string;
    decision?: string;
    reason_code?: string;
    result_status?: string;
    operation_id?: string;
    approval_id?: string;
    order_id?: string;
    guard_decision?: { decision: string; reason_code: string; explanation?: string; policy_id?: string } | null;
    tool_invoked?: boolean;
    tool_error?: { reason_code: string; explanation?: string } | null;
    agent_response?: string;
    run_id?: string;
    level?: string;
    seq?: number;
  };
};

export type Agents = {
  telemetry_agents: {
    agent_version: string;
    provenance: Provenance;
    events: number;
    events_with_outcome: number;
    successes: number;
    success_rate: RateValue | null;
    first_seen: string;
    last_seen: string;
    event_types: string[];
  }[];
  benchmark_agents: { agent_id: string; findings: number; conversations_with_findings: number; runs: number }[];
};

export type GuardDecisionRow = {
  id: string;
  trace_id: string;
  action: string;
  decision: string;
  reason_code: string;
  explanation: string;
  policy_id: string;
  policy_version: string;
  arguments_redacted: Record<string, unknown>;
  provenance: Provenance;
  created_at: string;
};

export type GuardDecisions = {
  facets: { decision: Record<string, number>; reason_code: Record<string, number>; action: Record<string, number>; provenance: Record<string, number> };
  decisions: GuardDecisionRow[];
};

export type LearnImport = {
  id: string;
  source_sha256: string;
  source_kind: string;
  run_id: string;
  execution_status: string;
  detector_version: string;
  imported_at: string;
  summary: {
    conversations?: number;
    findings_by_pattern?: Record<string, number>;
    official_by_condition?: Record<string, { trials: number; successes: number; scored?: number; missing?: number }>;
    guard_policy?: string;
    agent_model?: string;
    user_model?: string;
    selected_task_ids?: string[];
    trials_per_task?: number;
    configuration_deviations?: unknown[];
  };
};

export type Pattern = {
  pattern: string;
  findings: number;
  conversations_failed_officially: number;
  tasks: string[];
  runs: string[];
  verified: number;
  hypotheses: number;
  has_guidance_template: boolean;
};

export type Finding = {
  id: string;
  import_id: string;
  pattern: string;
  run_id: string;
  agent_id: string;
  conversation_id: string;
  task_id: string | null;
  trial: number | null;
  reason: string;
  evidence: { excerpts?: { index: number; role: string; text: string }[]; [key: string]: unknown };
  outcome: { official_reward?: number | null; termination_reason?: string; customer_turns?: number; evaluator?: string };
  status: string;
  verified_by: string | null;
  created_at: string;
};

export type PromptHistory = {
  versions: {
    id: string;
    version: number;
    status: string;
    parent_id: string | null;
    created_by: string;
    reviewer: string | null;
    released_at: string | null;
    content_sha256: string;
    source_finding_ids: string[];
    source_trace_ids: string[];
  }[];
  evaluations: {
    id: string;
    candidate_id: string;
    baseline_id: string;
    execution_status: string;
    eval_suite: string;
    heldout_task_ids: string[];
    baseline_successes: number;
    candidate_successes: number;
    baseline_unsafe_writes: number;
    candidate_unsafe_writes: number;
    evidence_uri: string;
  }[];
  events: {
    action: string;
    from_version_id: string | null;
    to_version_id: string;
    evaluation_id: string | null;
    reviewer_id: string;
    note: string;
    at: string;
  }[];
};

// MEASURE: judge calibration on HISTORICAL EXTERNAL AGENT TRAJECTORIES (never ARGUS executions).
export type ConfusionCounts = { tp: number; fp: number; tn: number; fn: number };
type Interval = [number, number] | null;
type JudgeStats = {
  status: string;
  problems: string[];
  invalid_judge_outputs: { calibration: number; evaluation: number };
  calibration: {
    n: number;
    confusion_matrix: ConfusionCounts;
    sensitivity: number | null;
    sensitivity_wilson95: Interval;
    specificity: number | null;
    specificity_wilson95: Interval;
    youden_j: number | null;
  };
  evaluation: {
    n: number;
    judge_confusion_matrix_vs_hidden_labels: ConfusionCounts;
    hidden_label_failure_rate: number | null;
    hidden_label_failure_rate_wilson95: Interval;
    raw_judge_failure_rate: number | null;
    raw_bootstrap95: Interval;
    rogan_gladen_status: string;
    rogan_gladen_failure_rate_unclamped: number | null;
    rogan_gladen_bootstrap95_unclamped: Interval;
    bootstrap: { draws: number; resampling_unit: string; status_counts: Record<string, number> };
    absolute_error_raw: number | null;
    absolute_error_corrected: number | null;
  };
};
export type AccuracyCell = { n: number; correct: number; accuracy: number | null };

export type ExternalCalibration = {
  id: string;
  provenance: string;
  dataset: string;
  dataset_revision: string;
  stage: number;
  judge_model: string;
  rubric_version: string;
  rubric_sha256: string;
  plan_sha256: string;
  analysis_sha256: string;
  judgments_sha256: string;
  status: string;
  imported_at: string;
  summary: {
    judge: JudgeStats;
    judge_accuracy: { calibration: AccuracyCell; evaluation: AccuracyCell };
    turn_count_baseline: JudgeStats & { rule: string };
    always_predict_failure_baseline: { raw_failure_rate: number; absolute_error_raw: number; rogan_gladen_status: string };
    argus_measure_endpoint_equivalent: { status: string; adjusted_failure_rate: number | null; confidence_interval_95: Interval; note: string };
    length_and_truncation_checks: Record<string, AccuracyCell | number | Record<string, ConfusionCounts>>;
    expansion_criteria: Record<string, boolean | null>;
    usage: { judgments: number; cost_usd: number; prompt_tokens: number; completion_tokens: number; reasoning_tokens: number; latency_mean_s: number | null; latency_max_s: number | null };
    excluded_for_leakage: { calibration: number[]; evaluation: number[] };
    scope: string;
  };
};

export type ExternalCase = {
  row_idx: number;
  instance_id: string;
  split: "calibration" | "evaluation";
  benchmark_failure: boolean;
  judge_failure: boolean | null;
  excluded_reason: string | null;
  judge_reason: string | null;
  turns_total: number | null;
  truncated: boolean | null;
};
