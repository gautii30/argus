import { AlertTriangle } from "lucide-react";

import { Badge, Cell, Panel, StateView, Table } from "../components/ui";
import { type Credentials, pct, useApi, when } from "../lib/api";
import type { LearnImport } from "../lib/types";
import { ExternalCalibrationSection } from "./external-calibration";

function arm(run: LearnImport, condition: string) {
  const value = run.summary.official_by_condition?.[condition];
  if (!value) return <span className="text-xs text-slate-500">Not measured</span>;
  // Success is over trials with an official reward; unscored trials are reported, not failed.
  const scored = value.scored ?? value.trials;
  const missing = value.missing ?? 0;
  return (
    <span>
      {value.successes}/{scored}
      <span className="block text-xs text-[var(--muted)]">{pct(value.successes, scored)}</span>
      {missing > 0 && <span className="block text-xs text-amber-300">{missing} without official reward</span>}
    </span>
  );
}

export function EvaluationSection({ creds, refresh }: { creds: Credentials; refresh: number }) {
  const imports = useApi<LearnImport[]>("/learn/imports", creds, refresh);
  const runs = imports.data ?? [];
  return (
    <div className="space-y-5">
      <div className="flex items-start gap-2 rounded-lg border border-amber-400/20 bg-amber-400/5 px-4 py-3 text-sm text-amber-200">
        <AlertTriangle size={16} className="mt-0.5 shrink-0" />
        <span>Official tau2 rewards, copied unmodified from imported run artifacts. Each run has only a few tasks and trials, so differences between guard arms are not statistically meaningful. SIMULATED runs are plumbing checks, not results.</span>
      </div>
      <Panel title="Imported tau2 runs" subtitle="Success = official reward ≥ 1 per trial">
        <StateView loading={imports.loading} error={imports.error} empty={!runs.length} emptyText="No runs imported. Run make learn-import RUNS=<run directory name under experiments/results>.">
          <Table head={["Run", "Status", "Agent / simulator", "Consent policy", "Tasks × trials", "Guard OFF", "Guard ON", "Findings", "Artifacts"]}>
            {runs.map((run) => (
              <tr key={run.id}>
                <Cell><span className="mono block max-w-44 truncate text-xs" title={run.run_id}>{run.run_id}</span><span className="block text-[10px] text-[var(--muted)]">imported {when(run.imported_at)}</span></Cell>
                <Cell><Badge value={run.execution_status} /></Cell>
                <Cell><span className="text-xs">{run.summary.agent_model ?? "—"}<span className="block text-[var(--muted)]">{run.summary.user_model ?? "—"}</span></span></Cell>
                <Cell>{run.summary.guard_policy ? <span className="mono text-xs">{run.summary.guard_policy}</span> : <span className="text-xs text-slate-500">Not recorded in run</span>}</Cell>
                <Cell><span className="text-xs">{run.summary.selected_task_ids?.join(", ") ?? "—"} × {run.summary.trials_per_task ?? "?"}</span></Cell>
                <Cell>{arm(run, "guard_off")}</Cell>
                <Cell>{arm(run, "guard_on")}</Cell>
                <Cell>
                  <ul className="space-y-1 text-xs">
                    {Object.entries(run.summary.findings_by_pattern ?? {}).map(([p, n]) => <li key={p}><span className="mono">{p}</span> {n}</li>)}
                  </ul>
                </Cell>
                <Cell><span className="mono text-[10px] text-[var(--muted)]" title={run.source_sha256}>sha256 {run.source_sha256.slice(0, 10)}…</span><span className="block text-[10px] text-[var(--muted)]">{run.detector_version}</span></Cell>
              </tr>
            ))}
          </Table>
        </StateView>
      </Panel>
      <ExternalCalibrationSection creds={creds} refresh={refresh} />
    </div>
  );
}
