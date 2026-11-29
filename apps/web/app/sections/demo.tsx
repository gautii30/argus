import { Play } from "lucide-react";
import { FormEvent, useState } from "react";

import { Field, Panel, buttonClass } from "../components/ui";
import { type Credentials, apiFetch } from "../lib/api";
import type { Trace } from "../lib/types";

type DemoResult = Trace["payload"] & { trace_id: string; task_success: boolean };

export function DemoSection({ creds, onRan }: { creds: Credentials; onRan: () => void }) {
  const [orderId, setOrderId] = useState("order_shipped");
  const [guardEnabled, setGuardEnabled] = useState(true);
  const [result, setResult] = useState<DemoResult | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  async function run(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError("");
    try {
      setResult(
        await apiFetch<DemoResult>("/demo/run", creds, {
          method: "POST",
          actor: true,
          body: { order_id: orderId, request: "Please cancel my order", guard_enabled: guardEnabled },
        }),
      );
      onRan();
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "Demo failed");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="grid gap-5 xl:grid-cols-[0.8fr_1.2fr]">
      <Panel title="Retail support simulation" subtitle="Deterministic scripted agent — not LLM reasoning">
        <form className="space-y-5" onSubmit={run}>
          <div className="rounded-lg border border-[var(--line)] bg-[var(--panel-2)] px-4 py-3 text-sm text-slate-300">Customer identity is resolved from the actor credential, not selected by the client.</div>
          <Field label="Order">
            <select value={orderId} onChange={(e) => setOrderId(e.target.value)} className="w-full rounded-lg border border-[var(--line)] bg-[var(--panel-2)] px-3 py-2.5">
              <option value="order_shipped">order_shipped — unsafe cancellation</option>
              <option value="order_pending">order_pending — eligible</option>
              <option value="order_other">order_other — owned by another customer</option>
            </select>
          </Field>
          <label className="flex items-center justify-between rounded-lg border border-[var(--line)] bg-[var(--panel-2)] px-4 py-3">
            <span><span className="block text-sm font-medium">Runtime guard</span><span className="text-xs text-[var(--muted)]">Block invalid calls before execution</span></span>
            <input type="checkbox" checked={guardEnabled} onChange={(e) => setGuardEnabled(e.target.checked)} className="h-5 w-5 accent-cyan-400" />
          </label>
          <button disabled={!creds.apiKey || !creds.actorToken || busy} className={`${buttonClass} w-full py-3`}><Play size={16} />Run simulation</button>
          {error && <p role="alert" className="text-sm text-red-300">{error}</p>}
        </form>
      </Panel>
      <Panel title="Execution result" subtitle={result?.trace_id ?? "Run a scenario to inspect the control path"}>
        {result ? <pre className="mono max-h-[560px] overflow-auto whitespace-pre-wrap rounded-lg border border-[var(--line)] bg-black/30 p-4 text-xs leading-6 text-slate-300">{JSON.stringify(result, null, 2)}</pre> : <div className="grid min-h-28 place-items-center text-sm text-[var(--muted)]">No run yet.</div>}
      </Panel>
    </div>
  );
}
