import { Activity, AlertTriangle, CheckCircle2, FlaskConical, Lightbulb, Radio, ShieldCheck } from "lucide-react";

import { Badge, Metric, Panel, StateView } from "../components/ui";
import { type Credentials, rateHint, rateValue, useApi } from "../lib/api";
import type { LearnImport, Overview, Pattern, Trace } from "../lib/types";
import { TraceTable } from "./traces";

export function OverviewSection({ creds, refresh, onOpenTrace }: { creds: Credentials; refresh: number; onOpenTrace: (trace: Trace) => void }) {
  const overview = useApi<Overview>("/overview", creds, refresh);
  const traces = useApi<Trace[]>("/traces?limit=8", creds, refresh);
  const imports = useApi<LearnImport[]>("/learn/imports", creds, refresh);
  const patterns = useApi<Pattern[]>("/learn/patterns", creds, refresh);
  const o = overview.data;
  const sim = o?.populations.SIMULATED;
  const live = o?.populations.LIVE;
  const unlabeled = o?.populations.UNLABELED;
  const min = o?.min_rate_sample ?? 10;
  const hypotheses = patterns.data?.reduce((sum, p) => sum + p.hypotheses, 0) ?? 0;
  const verified = patterns.data?.reduce((sum, p) => sum + p.verified, 0) ?? 0;

  return (
    <div className="space-y-6">
      <div className="flex items-start gap-2 rounded-lg border border-amber-400/20 bg-amber-400/5 px-4 py-3 text-sm text-amber-200">
        <AlertTriangle size={16} className="mt-0.5 shrink-0" />
        <span>Three separate sources, never combined: <b>synthetic test activity</b> (SIMULATED), <b>live agent telemetry</b> (declared LIVE by the client), and <b>imported official tau2 benchmark runs</b>. Each rate uses only its own population and needs at least {min} observations. Unlabeled rows are counted but never rated.</span>
      </div>
      {overview.error && <div role="alert" className="rounded-lg border border-red-400/20 bg-red-400/5 px-4 py-3 text-sm text-red-300">{overview.error}</div>}

      <Panel title="Synthetic test activity" subtitle="SIMULATED: scripted demo, staging verification, load and chaos tools. Not production traffic and not a safety metric." actions={<Badge value="SIMULATED" />}>
        <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
          <Metric label="Synthetic events" value={sim ? String(sim.events) : "—"} icon={Activity} hint={sim ? `${sim.events_with_outcome} report a task outcome` : undefined} />
          <Metric label="Task success (synthetic)" value={sim ? rateValue(sim.task_success) : "—"} icon={CheckCircle2} hint={sim ? rateHint(sim.task_success, "events with an outcome", min) : undefined} />
          <Metric label="Guard decisions (synthetic tests)" value={sim ? `${sim.guard_blocks} BLOCK / ${sim.guard_decisions}` : "—"} icon={ShieldCheck} hint="Counts of test scenarios, chosen to exercise blocks" />
          <Metric label="Block rate (synthetic tests)" value={sim ? rateValue(sim.guard_block_rate) : "—"} icon={ShieldCheck} hint={sim ? `${rateHint(sim.guard_block_rate, "decisions", min)}. Not a production safety metric.` : undefined} />
        </div>
      </Panel>

      <div className="grid gap-5 xl:grid-cols-2">
        <Panel title="Live agent telemetry" subtitle="Only events and guard calls the client declares LIVE. Client-reported, not independently verified." actions={<Badge value="LIVE" />}>
          {live && live.events === 0 && live.guard_decisions === 0 ? (
            <p className="text-sm text-[var(--muted)]">No live agent traffic has been received by this deployment. All activity shown elsewhere is synthetic or imported.</p>
          ) : (
            <div className="grid gap-4 sm:grid-cols-2">
              <Metric label="Live events" value={live ? String(live.events) : "—"} icon={Radio} />
              <Metric label="Task success (live)" value={live ? rateValue(live.task_success) : "—"} icon={CheckCircle2} hint={live ? rateHint(live.task_success, "events with an outcome", min) : undefined} />
              <Metric label="Live guard decisions" value={live ? `${live.guard_blocks} BLOCK / ${live.guard_decisions}` : "—"} icon={ShieldCheck} />
              <Metric label="Block rate (live)" value={live ? rateValue(live.guard_block_rate) : "—"} icon={ShieldCheck} hint={live ? rateHint(live.guard_block_rate, "decisions", min) : undefined} />
            </div>
          )}
          {unlabeled && (unlabeled.events > 0 || unlabeled.guard_decisions > 0) && (
            <p className="mt-4 text-xs text-[var(--muted)]"><Badge value="UNLABELED" /> {unlabeled.events} events and {unlabeled.guard_decisions} guard decisions carry no provenance (legacy rows or clients that declare none). They are excluded from every rate.</p>
          )}
        </Panel>
        <Panel title="Official tau2 benchmark runs" subtitle="Imported run artifacts; official rewards are shown per run in the Evaluation Lab" actions={<Badge value="MEASURED_OFFICIAL_RUN" />}>
          <div className="grid gap-4 sm:grid-cols-2">
            <Metric label="Imported runs" value={imports.data ? String(imports.data.length) : "—"} icon={FlaskConical} hint="Separate source; never mixed with telemetry" />
            <Metric label="Detector findings" value={patterns.data ? String(hypotheses + verified) : "—"} icon={Lightbulb} hint={patterns.data ? `${hypotheses} hypotheses · ${verified} human-verified` : undefined} />
          </div>
        </Panel>
      </div>

      <div className="grid gap-5 xl:grid-cols-[1.2fr_0.8fr]">
        <Panel title="Latest executions" subtitle="Persisted telemetry, each event labeled with its provenance">
          <StateView loading={traces.loading} error={traces.error} empty={!traces.data?.length} emptyText="No persisted telemetry yet. Run make secure-demo or the Live Demo tab.">
            <TraceTable traces={traces.data ?? []} onSelect={onOpenTrace} />
          </StateView>
        </Panel>
        <Panel title="Top failure patterns" subtitle="From imported benchmark runs. Deterministic detector output; hypotheses until reviewed">
          <StateView loading={patterns.loading} error={patterns.error} empty={!patterns.data?.length} emptyText="No runs imported. Use make learn-import RUNS=…">
            <ul className="space-y-3">
              {patterns.data?.slice(0, 5).map((p) => (
                <li key={p.pattern} className="flex items-center justify-between gap-3 text-sm">
                  <span className="flex items-center gap-2"><Lightbulb size={14} className="text-violet-300" /><span className="mono text-xs">{p.pattern}</span></span>
                  <span className="text-xs text-[var(--muted)]">{p.findings} found · {p.conversations_failed_officially} failed officially</span>
                </li>
              ))}
            </ul>
          </StateView>
        </Panel>
      </div>
      <Panel title="Imported benchmark runs" subtitle="Official tau2 rewards copied from run artifacts">
        <StateView loading={imports.loading} error={imports.error} empty={!imports.data?.length} emptyText="No benchmark runs imported.">
          <ul className="space-y-2 text-sm">
            {imports.data?.map((run) => (
              <li key={run.id} className="flex flex-wrap items-center gap-3">
                <Badge value={run.execution_status} />
                <span className="mono max-w-56 truncate text-xs text-slate-300" title={run.run_id}>{run.run_id}</span>
                <span className="text-xs text-[var(--muted)]">{run.summary.agent_model ?? "model not recorded"} · {run.summary.guard_policy ?? "policy not recorded"} · tasks {run.summary.selected_task_ids?.join(", ") ?? "—"}</span>
              </li>
            ))}
          </ul>
        </StateView>
      </Panel>
    </div>
  );
}
