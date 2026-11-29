import { Badge, Cell, Panel, StateView, Table } from "../components/ui";
import { type Credentials, rateHint, rateValue, useApi, when } from "../lib/api";
import type { Agents } from "../lib/types";

export function AgentsSection({ creds, refresh }: { creds: Credentials; refresh: number }) {
  const agents = useApi<Agents>("/agents", creds, refresh);
  const telemetry = agents.data?.telemetry_agents ?? [];
  const benchmark = agents.data?.benchmark_agents ?? [];
  return (
    <div className="space-y-5">
      <Panel title="Agents in telemetry" subtitle="Grouped by agent_version and provenance; synthetic and live rows are never combined. Rates need ≥ 10 outcomes.">
        <StateView loading={agents.loading} error={agents.error} empty={!telemetry.length} emptyText="No agent has reported telemetry yet.">
          <Table head={["Agent version", "Provenance", "Events", "Task success", "Event types", "First seen", "Last seen"]}>
            {telemetry.map((a) => (
              <tr key={`${a.agent_version}|${a.provenance}`}>
                <Cell><span className="mono text-xs">{a.agent_version}</span></Cell>
                <Cell><Badge value={a.provenance} /></Cell>
                <Cell>{a.events}</Cell>
                <Cell>{rateValue(a.success_rate)}<span className="block text-xs text-[var(--muted)]">{rateHint(a.success_rate, "with outcome", 10)}</span></Cell>
                <Cell><span className="text-xs text-slate-300">{a.event_types.join(", ")}</span></Cell>
                <Cell><span className="text-xs">{when(a.first_seen)}</span></Cell>
                <Cell><span className="text-xs">{when(a.last_seen)}</span></Cell>
              </tr>
            ))}
          </Table>
        </StateView>
      </Panel>
      <Panel title="Benchmark agents" subtitle="tau2 agent configurations (model | consent policy | condition) named by imported runs">
        <StateView loading={agents.loading} error={agents.error} empty={!benchmark.length} emptyText="No imported runs with findings.">
          <Table head={["Agent", "Findings", "Conversations with findings", "Runs"]}>
            {benchmark.map((a) => (
              <tr key={a.agent_id}>
                <Cell><span className="mono break-all text-xs">{a.agent_id}</span></Cell>
                <Cell>{a.findings}</Cell>
                <Cell>{a.conversations_with_findings}</Cell>
                <Cell>{a.runs}</Cell>
              </tr>
            ))}
          </Table>
        </StateView>
      </Panel>
    </div>
  );
}
