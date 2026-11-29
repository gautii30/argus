"use client";

import { History } from "lucide-react";
import { useState } from "react";

import { Badge, Cell, Chip, Panel, StateView, Table } from "../components/ui";
import { type Credentials, useApi, when } from "../lib/api";
import type { AccuracyCell, ConfusionCounts, ExternalCalibration, ExternalCase } from "../lib/types";

const fmt = (v: number | null | undefined, digits = 3) => (v === null || v === undefined ? "—" : v.toFixed(digits));
const ci = (v: [number, number] | null | undefined) => (v ? `[${fmt(v[0])}, ${fmt(v[1])}]` : "—");
const acc = (a: AccuracyCell | undefined) => (a && a.accuracy !== null ? `${a.correct}/${a.n} (${(a.accuracy * 100).toFixed(1)}%)` : "—");
const verdict = (failure: boolean | null) => (failure === null ? "—" : failure ? "failed" : "resolved");

function Estimate({ label, source, value, interval, note }: { label: string; source: string; value: string; interval: string; note?: string }) {
  return (
    <div className="rounded-lg border border-[var(--line)] bg-[var(--panel-2)] p-4">
      <div className="text-[10px] font-semibold uppercase tracking-wider text-[var(--muted)]">{source}</div>
      <div className="mt-1 text-sm">{label}</div>
      <div className="mt-2 text-3xl font-semibold tracking-tight">{value}</div>
      <div className="mt-1 text-xs text-[var(--muted)]">95%: {interval}</div>
      {note && <div className="mt-1 text-xs text-[var(--muted)]">{note}</div>}
    </div>
  );
}

function Matrix({ title, m }: { title: string; m: ConfusionCounts }) {
  return (
    <div>
      <div className="mb-2 text-xs text-[var(--muted)]">{title}</div>
      <table className="text-xs">
        <thead>
          <tr className="text-[var(--muted)]">
            <th className="p-2" />
            <th className="p-2 font-normal">Truly failed</th>
            <th className="p-2 font-normal">Truly resolved</th>
          </tr>
        </thead>
        <tbody>
          <tr>
            <td className="p-2 text-[var(--muted)]">Judge: failed</td>
            <td className="mono p-2 text-center">{m.tp}</td>
            <td className="mono p-2 text-center text-red-300">{m.fp}</td>
          </tr>
          <tr>
            <td className="p-2 text-[var(--muted)]">Judge: resolved</td>
            <td className="mono p-2 text-center text-red-300">{m.fn}</td>
            <td className="mono p-2 text-center">{m.tn}</td>
          </tr>
        </tbody>
      </table>
    </div>
  );
}

function Cases({ calibration, creds, refresh }: { calibration: ExternalCalibration; creds: Credentials; refresh: number }) {
  const [split, setSplit] = useState<"" | "calibration" | "evaluation">("evaluation");
  const [outcome, setOutcome] = useState<"" | "correct" | "incorrect" | "unjudged">("incorrect");
  const params = new URLSearchParams();
  if (split) params.set("split", split);
  if (outcome) params.set("outcome", outcome);
  const cases = useApi<ExternalCase[]>(`/evaluation/external-calibrations/${calibration.id}/cases?${params}`, creds, refresh);
  const rows = cases.data ?? [];
  return (
    <Panel title="Judged cases" subtitle="One recorded trajectory per GitHub issue. Benchmark outcome = the dataset's hidden-test result. No trajectory text is stored in ARGUS.">
      <div className="mb-4 flex flex-wrap gap-2">
        {(["evaluation", "calibration", ""] as const).map((s) => (
          <Chip key={s || "all"} active={split === s} onClick={() => setSplit(s)}>{s || "both splits"}</Chip>
        ))}
        <span className="mx-2 border-l border-[var(--line)]" />
        {(["incorrect", "correct", "unjudged", ""] as const).map((o) => (
          <Chip key={o || "any"} active={outcome === o} onClick={() => setOutcome(o)}>{o ? `judge ${o}` : "any outcome"}</Chip>
        ))}
      </div>
      <StateView loading={cases.loading} error={cases.error} empty={!rows.length} emptyText="No cases match these filters.">
        <p className="mb-2 text-xs text-[var(--muted)]">{rows.length} cases</p>
        <Table head={["Dataset row", "Issue", "Split", "Benchmark", "Judge", "Judge's reason", "Turns", "Input"]}>
          {rows.map((c) => (
            <tr key={c.row_idx}>
              <Cell><span className="mono text-xs">{c.row_idx}</span></Cell>
              <Cell><span className="mono text-xs">{c.instance_id}</span></Cell>
              <Cell><span className="text-xs">{c.split}</span></Cell>
              <Cell><span className={`text-xs ${c.benchmark_failure ? "text-red-300" : "text-emerald-300"}`}>{verdict(c.benchmark_failure)}</span></Cell>
              <Cell>
                {c.excluded_reason ? (
                  <span className="text-xs text-amber-200">{c.excluded_reason}</span>
                ) : (
                  <span className={`text-xs ${c.judge_failure === c.benchmark_failure ? "" : "font-semibold text-red-300"}`}>{verdict(c.judge_failure)}</span>
                )}
              </Cell>
              <Cell><span className="block max-w-md text-xs text-[var(--muted)]">{c.judge_reason ?? "—"}</span></Cell>
              <Cell><span className="mono text-xs">{c.turns_total ?? "—"}</span></Cell>
              <Cell><span className="text-xs text-[var(--muted)]">{c.truncated === null ? "—" : c.truncated ? "truncated" : "full"}</span></Cell>
            </tr>
          ))}
        </Table>
      </StateView>
    </Panel>
  );
}

export function ExternalCalibrationSection({ creds, refresh }: { creds: Credentials; refresh: number }) {
  const list = useApi<ExternalCalibration[]>("/evaluation/external-calibrations", creds, refresh);
  const items = list.data ?? [];
  const c = items[0];
  return (
    <div className="space-y-5">
      <div className="flex items-start gap-2 rounded-lg border border-violet-400/25 bg-violet-400/5 px-4 py-3 text-sm text-violet-200">
        <History size={16} className="mt-0.5 shrink-0" />
        <span>
          <b>HISTORICAL EXTERNAL AGENT TRAJECTORIES.</b> Recorded runs of a third-party software agent from a public dataset, scored by their own hidden tests. They are not ARGUS executions and are not counted in Overview or Agents. Imported only by the operator CLI.
        </span>
      </div>
      <StateView loading={list.loading} error={list.error} empty={!c} emptyText="No external calibration imported. Operator: python -m argus_api.external_eval import --plan … --judgments … --analysis … --stage 2">
        {c && <Calibration c={c} creds={creds} refresh={refresh} />}
      </StateView>
    </div>
  );
}

function Calibration({ c, creds, refresh }: { c: ExternalCalibration; creds: Credentials; refresh: number }) {
  const s = c.summary;
  const j = s.judge;
  const t = s.turn_count_baseline;
  const e = j.evaluation;
  const len = s.length_and_truncation_checks as Record<string, AccuracyCell>;
  const draws = e.bootstrap.status_counts;
  const totalDraws = Object.values(draws).reduce((a, b) => a + b, 0);
  return (
    <div className="space-y-5">
      <Panel
        title="Judge calibration: can an imperfect LLM judge estimate an aggregate failure rate?"
        subtitle={`${c.dataset}@${c.dataset_revision.slice(0, 8)} · stage ${c.stage} · judge ${c.judge_model} · rubric ${c.rubric_version} · imported ${when(c.imported_at)}`}
        actions={<div className="flex gap-2"><Badge value={c.provenance} /><Badge value={c.status} /></div>}
      >
        <div className="grid gap-3 md:grid-cols-3">
          <Estimate source="Benchmark measured (independent)" label="Hidden-test failure rate" value={fmt(e.hidden_label_failure_rate)} interval={ci(e.hidden_label_failure_rate_wilson95)} note={`n = ${e.n} evaluation trajectories (Wilson)`} />
          <Estimate source="ARGUS estimate · raw judge" label="Share the judge called failed" value={fmt(e.raw_judge_failure_rate)} interval={ci(e.raw_bootstrap95)} note={`absolute error ${fmt(e.absolute_error_raw)}`} />
          <Estimate source="ARGUS estimate · Rogan–Gladen corrected" label={`Corrected (unclamped) · ${e.rogan_gladen_status}`} value={fmt(e.rogan_gladen_failure_rate_unclamped)} interval={ci(e.rogan_gladen_bootstrap95_unclamped)} note={`absolute error ${fmt(e.absolute_error_corrected)} · bootstrap by instance: ${Object.entries(draws).map(([k, v]) => `${k} ${v}`).join(", ")} of ${totalDraws}`} />
        </div>
        <p className="mt-4 text-xs text-[var(--muted)]">{s.scope} Benchmark truth is shown only to score ARGUS&apos;s estimate; the judge never saw labels, eval logs, exit status or model name.</p>
      </Panel>

      <div className="grid gap-5 lg:grid-cols-2">
        <Panel title="Judge error, measured on the calibration split" subtitle={`${j.calibration.n} trajectories from issues disjoint from evaluation (stratified by outcome)`}>
          <div className="flex flex-wrap gap-8">
            <Matrix title="Calibration" m={j.calibration.confusion_matrix} />
            <Matrix title={`Evaluation (vs hidden labels, n=${e.n})`} m={e.judge_confusion_matrix_vs_hidden_labels} />
          </div>
          <dl className="mt-4 grid grid-cols-2 gap-2 text-xs">
            <dt className="text-[var(--muted)]">Sensitivity (failures caught)</dt><dd className="mono">{fmt(j.calibration.sensitivity)} {ci(j.calibration.sensitivity_wilson95)}</dd>
            <dt className="text-[var(--muted)]">Specificity (resolved recognised)</dt><dd className="mono">{fmt(j.calibration.specificity)} {ci(j.calibration.specificity_wilson95)}</dd>
            <dt className="text-[var(--muted)]">Youden J</dt><dd className="mono">{fmt(j.calibration.youden_j)}</dd>
            <dt className="text-[var(--muted)]">Accuracy (cal / eval)</dt><dd className="mono">{acc(s.judge_accuracy.calibration)} · {acc(s.judge_accuracy.evaluation)}</dd>
            <dt className="text-[var(--muted)]">Invalid outputs (never imputed)</dt><dd className="mono">{j.invalid_judge_outputs.calibration} cal · {j.invalid_judge_outputs.evaluation} eval</dd>
            <dt className="text-[var(--muted)]">Excluded for leakage</dt><dd className="mono">{s.excluded_for_leakage.calibration.length + s.excluded_for_leakage.evaluation.length} (row {[...s.excluded_for_leakage.calibration, ...s.excluded_for_leakage.evaluation].join(", ") || "—"})</dd>
          </dl>
        </Panel>

        <Panel title="Baselines and checks" subtitle="Does the LLM judge add anything over trivial rules?">
          <Table head={["Method", "Youden J (cal)", "Raw (eval)", "Corrected", "95% interval", "|error|"]}>
            <tr>
              <Cell><span className="text-xs">LLM judge</span></Cell>
              <Cell><span className="mono text-xs">{fmt(j.calibration.youden_j)}</span></Cell>
              <Cell><span className="mono text-xs">{fmt(e.raw_judge_failure_rate)}</span></Cell>
              <Cell><span className="mono text-xs">{fmt(e.rogan_gladen_failure_rate_unclamped)}</span></Cell>
              <Cell><span className="mono text-xs">{ci(e.rogan_gladen_bootstrap95_unclamped)}</span></Cell>
              <Cell><span className="mono text-xs">{fmt(e.absolute_error_corrected)}</span></Cell>
            </tr>
            <tr>
              <Cell><span className="text-xs">{t.rule}</span></Cell>
              <Cell><span className="mono text-xs">{fmt(t.calibration.youden_j)}</span></Cell>
              <Cell><span className="mono text-xs">{fmt(t.evaluation.raw_judge_failure_rate)}</span></Cell>
              <Cell><span className="mono text-xs">{fmt(t.evaluation.rogan_gladen_failure_rate_unclamped)}</span></Cell>
              <Cell><span className="mono text-xs">{ci(t.evaluation.rogan_gladen_bootstrap95_unclamped)}</span></Cell>
              <Cell><span className="mono text-xs">{fmt(t.evaluation.absolute_error_corrected)}</span></Cell>
            </tr>
            <tr>
              <Cell><span className="text-xs">Always predict failure</span></Cell>
              <Cell><span className="mono text-xs">0.000</span></Cell>
              <Cell><span className="mono text-xs">{fmt(s.always_predict_failure_baseline.raw_failure_rate)}</span></Cell>
              <Cell><span className="text-xs">{s.always_predict_failure_baseline.rogan_gladen_status}</span></Cell>
              <Cell><span className="text-xs">—</span></Cell>
              <Cell><span className="mono text-xs">{fmt(s.always_predict_failure_baseline.absolute_error_raw)} (raw)</span></Cell>
            </tr>
          </Table>
          <dl className="mt-4 grid grid-cols-2 gap-2 text-xs">
            <dt className="text-[var(--muted)]">Judge accuracy where turn rule wrong</dt><dd className="mono">{acc(len.judge_accuracy_where_turn_rule_wrong)}</dd>
            <dt className="text-[var(--muted)]">Short / long trajectories</dt><dd className="mono">{acc(len.judge_accuracy_short_trajectories)} · {acc(len.judge_accuracy_long_trajectories)}</dd>
            <dt className="text-[var(--muted)]">Truncated / full judge input</dt><dd className="mono">{acc(len.judge_accuracy_truncated_input)} · {acc(len.judge_accuracy_full_input)}</dd>
            <dt className="text-[var(--muted)]">Shipped ARGUS endpoint (clamped, row bootstrap)</dt><dd className="mono">{fmt(s.argus_measure_endpoint_equivalent.adjusted_failure_rate)} {ci(s.argus_measure_endpoint_equivalent.confidence_interval_95)}</dd>
            <dt className="text-[var(--muted)]">Pre-registered expansion criteria</dt><dd className="mono">{Object.entries(s.expansion_criteria).filter(([k]) => k !== "all_passed").map(([k, v]) => `${v ? "✓" : "✗"} ${k}`).join(" · ")}</dd>
            <dt className="text-[var(--muted)]">Judge usage</dt><dd className="mono">{s.usage.judgments} judgments · ${s.usage.cost_usd.toFixed(3)} · {s.usage.reasoning_tokens.toLocaleString()} reasoning tokens · {fmt(s.usage.latency_mean_s, 2)}s mean</dd>
          </dl>
        </Panel>
      </div>

      <Cases calibration={c} creds={creds} refresh={refresh} />
    </div>
  );
}
