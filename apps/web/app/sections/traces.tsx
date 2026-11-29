import { useMemo, useState } from "react";

import { Badge, Chip, Empty, Panel, StateView } from "../components/ui";
import { type Credentials, useApi, when } from "../lib/api";
import type { Trace } from "../lib/types";

export function decisionOf(trace: Trace): string {
  return trace.payload.guard_decision?.decision ?? trace.payload.decision ?? "—";
}

export function TraceTable({ traces, onSelect, selected }: { traces: Trace[]; onSelect: (trace: Trace) => void; selected?: string }) {
  if (!traces.length) return <Empty>No events match.</Empty>;
  return (
    <div className="overflow-x-auto">
      <table className="w-full border-collapse text-left text-sm">
        <thead className="text-xs uppercase tracking-wider text-slate-500">
          <tr><th className="pb-3 font-medium">Trace</th><th className="pb-3 font-medium">Decision</th><th className="pb-3 font-medium">Outcome</th><th className="pb-3 text-right font-medium">Latency</th></tr>
        </thead>
        <tbody>
          {traces.map((trace) => {
            const outcome = trace.payload.result_status ?? (trace.payload.tool_invoked === undefined ? "—" : trace.payload.tool_invoked ? "invoked" : "not invoked");
            return (
              <tr key={trace.event_id} onClick={() => onSelect(trace)} className={`cursor-pointer border-t border-[var(--line)] transition hover:bg-white/[0.025] ${selected === trace.event_id ? "bg-white/[0.04]" : ""}`}>
                <td className="py-3 pr-3">
                  <span className="mono block max-w-48 truncate text-xs text-slate-300">{trace.trace_id}</span>
                  <span className="flex items-center gap-2 text-xs text-[var(--muted)]"><Badge value={trace.provenance} />{trace.event_type}</span>
                </td>
                <td className="py-3 pr-3"><Badge value={decisionOf(trace)} /></td>
                <td className="py-3 pr-3 text-xs text-slate-300">{outcome}</td>
                <td className="py-3 text-right text-xs text-[var(--muted)]">{trace.duration_ms === null ? "—" : `${trace.duration_ms} ms`}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

function TraceDetail({ trace }: { trace: Trace }) {
  const decision = trace.payload.guard_decision;
  const action = trace.payload.proposed_action ?? trace.payload.action;
  const rows: [string, string | undefined][] = [
    ["Provenance", trace.provenance],
    ["Event type", trace.event_type],
    ["Agent version", trace.agent_version],
    ["Occurred", when(trace.occurred_at)],
    ["Action", action],
    ["Decision", decision?.decision ?? trace.payload.decision],
    ["Reason", decision?.reason_code ?? trace.payload.reason_code],
    ["Result", trace.payload.result_status],
    ["Operation id", trace.payload.operation_id],
    ["Approval id", trace.payload.approval_id],
    ["Task success", trace.task_success === null ? undefined : String(trace.task_success)],
  ];
  return (
    <div className="space-y-4">
      <dl className="grid grid-cols-[140px_1fr] gap-x-4 gap-y-2 text-sm">
        {rows.filter(([, v]) => v !== undefined && v !== "").map(([k, v]) => (
          <div key={k} className="contents"><dt className="text-[var(--muted)]">{k}</dt><dd className="mono break-all text-xs leading-5 text-slate-200">{v}</dd></div>
        ))}
      </dl>
      {decision?.explanation && <p className="rounded-lg border border-[var(--line)] bg-black/20 p-3 text-xs leading-5 text-slate-300">{decision.explanation}</p>}
      {trace.payload.agent_response && <p className="rounded-lg border border-[var(--line)] bg-black/20 p-3 text-sm leading-6 text-slate-300">{trace.payload.agent_response}</p>}
      <details className="text-xs text-[var(--muted)]"><summary className="cursor-pointer">Stored (allowlisted) payload</summary><pre className="mono mt-2 max-h-72 overflow-auto whitespace-pre-wrap rounded-lg border border-[var(--line)] bg-black/30 p-3 text-slate-300">{JSON.stringify(trace.payload, null, 2)}</pre></details>
    </div>
  );
}

export function TracesSection({ creds, refresh, initial }: { creds: Credentials; refresh: number; initial: Trace | null }) {
  const [eventType, setEventType] = useState("");
  const [decision, setDecision] = useState("");
  const [origin, setOrigin] = useState("");
  const [selected, setSelected] = useState<Trace | null>(initial);
  const query = eventType ? `/traces?limit=100&event_type=${encodeURIComponent(eventType)}` : "/traces?limit=100";
  const traces = useApi<Trace[]>(query, creds, refresh);
  const all = useApi<Trace[]>("/traces?limit=100", creds, refresh);
  const types = useMemo(() => [...new Set((all.data ?? []).map((t) => t.event_type))].sort(), [all.data]);
  const shown = (traces.data ?? []).filter((t) => (!decision || decisionOf(t) === decision) && (!origin || t.provenance === origin));

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-xs uppercase tracking-wider text-[var(--muted)]">Event type</span>
        <Chip active={!eventType} onClick={() => setEventType("")}>All</Chip>
        {types.map((t) => <Chip key={t} active={eventType === t} onClick={() => setEventType(t)}>{t}</Chip>)}
        <span className="ml-4 text-xs uppercase tracking-wider text-[var(--muted)]">Decision</span>
        {["", "ALLOW", "BLOCK"].map((d) => <Chip key={d || "any"} active={decision === d} onClick={() => setDecision(d)}>{d || "Any"}</Chip>)}
        <span className="ml-4 text-xs uppercase tracking-wider text-[var(--muted)]">Provenance</span>
        {["", "SIMULATED", "LIVE", "UNLABELED"].map((p) => <Chip key={p || "all"} active={origin === p} onClick={() => setOrigin(p)}>{p || "All"}</Chip>)}
      </div>
      <div className="grid gap-5 xl:grid-cols-[minmax(420px,1fr)_minmax(380px,0.9fr)]">
        <Panel title="Events" subtitle={`${shown.length} shown · most recent 100 per query`}>
          <StateView loading={traces.loading} error={traces.error} empty={!traces.data?.length} emptyText="No persisted telemetry for this filter.">
            <TraceTable traces={shown} selected={selected?.event_id} onSelect={setSelected} />
          </StateView>
        </Panel>
        <Panel title="Trace detail" subtitle={selected?.trace_id ?? "Select an event"}>
          {selected ? <TraceDetail trace={selected} /> : <Empty>Select an event to inspect it.</Empty>}
        </Panel>
      </div>
    </div>
  );
}
