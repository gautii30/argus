import { useState } from "react";

import { Badge, Cell, Chip, Panel, StateView, Table } from "../components/ui";
import { type Credentials, useApi, when } from "../lib/api";
import type { GuardDecisions } from "../lib/types";

type Filter = { decision: string; reason_code: string; action: string; provenance: string };

export function GuardrailsSection({ creds, refresh }: { creds: Credentials; refresh: number }) {
  const [filter, setFilter] = useState<Filter>({ decision: "", reason_code: "", action: "", provenance: "" });
  const params = new URLSearchParams({ limit: "200" });
  for (const [key, value] of Object.entries(filter)) if (value) params.set(key, value);
  const result = useApi<GuardDecisions>(`/guard-decisions?${params.toString()}`, creds, refresh);
  const facets = result.data?.facets;
  const rows = result.data?.decisions ?? [];

  function facet(name: keyof Filter, label: string) {
    const values = facets?.[name] ?? {};
    return (
      <div className="flex flex-wrap items-center gap-2">
        <span className="w-24 text-xs uppercase tracking-wider text-[var(--muted)]">{label}</span>
        <Chip active={!filter[name]} onClick={() => setFilter({ ...filter, [name]: "" })}>All</Chip>
        {Object.entries(values).sort((a, b) => b[1] - a[1]).map(([value, count]) => (
          <Chip key={value} active={filter[name] === value} onClick={() => setFilter({ ...filter, [name]: value })}>{value} · {count}</Chip>
        ))}
      </div>
    );
  }

  return (
    <div className="space-y-5">
      <div className="rounded-lg border border-amber-400/20 bg-amber-400/5 px-4 py-3 text-sm text-amber-200">Each decision is labeled with its provenance. SIMULATED decisions come from test scenarios chosen to exercise blocks; their counts describe the tests, not production safety.</div>
      <Panel title="Filters" subtitle="Counts cover every persisted guard decision in this project">
        <div className="space-y-3">{facet("provenance", "Provenance")}{facet("decision", "Decision")}{facet("reason_code", "Reason")}{facet("action", "Action")}</div>
      </Panel>
      <Panel title="Guard decisions" subtitle={`${rows.length} shown (most recent 200). Arguments are stored redacted.`}>
        <StateView loading={result.loading} error={result.error} empty={!rows.length} emptyText="No guard decisions recorded for this filter.">
          <Table head={["When", "Provenance", "Action", "Decision", "Reason", "Policy", "Explanation"]}>
            {rows.map((d) => (
              <tr key={d.id}>
                <Cell><span className="text-xs">{when(d.created_at)}</span><span className="mono block max-w-36 truncate text-[10px] text-[var(--muted)]">{d.trace_id}</span></Cell>
                <Cell><Badge value={d.provenance} /></Cell>
                <Cell><span className="mono text-xs">{d.action}</span></Cell>
                <Cell><Badge value={d.decision} /></Cell>
                <Cell><span className="mono text-xs">{d.reason_code}</span></Cell>
                <Cell><span className="text-xs">{d.policy_id} {d.policy_version}</span></Cell>
                <Cell><span className="text-xs leading-5 text-slate-300">{d.explanation}</span></Cell>
              </tr>
            ))}
          </Table>
        </StateView>
      </Panel>
    </div>
  );
}
