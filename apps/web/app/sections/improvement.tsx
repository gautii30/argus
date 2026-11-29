import { CheckCircle2, GitBranch, RotateCcw, Sparkles, XCircle } from "lucide-react";
import { useState } from "react";

import { Badge, Cell, Field, Panel, StateView, Table, buttonClass, ghostButtonClass, inputClass } from "../components/ui";
import { type Credentials, apiFetch, useApi, when } from "../lib/api";
import type { Finding, Pattern, PromptHistory } from "../lib/types";

const DEFAULT_PROMPT = "tau2-retail-agent";

function short(id: string | null | undefined) {
  return id ? id.slice(0, 16) : "—";
}

export function ImprovementSection({ creds, refresh }: { creds: Credentials; refresh: number }) {
  const [pattern, setPattern] = useState<string>("");
  const [promptName, setPromptName] = useState(DEFAULT_PROMPT);
  const [actionResult, setActionResult] = useState<{ ok: boolean; text: string } | null>(null);
  const [busy, setBusy] = useState(false);
  const [bump, setBump] = useState(0);
  const patterns = useApi<Pattern[]>("/learn/patterns", creds, refresh + bump);
  const active = pattern || patterns.data?.[0]?.pattern || "";
  const findings = useApi<Finding[]>(active ? `/learn/findings?pattern=${encodeURIComponent(active)}` : null, creds, refresh + bump);
  const history = useApi<PromptHistory>(promptName ? `/prompts/${encodeURIComponent(promptName)}/history` : null, creds, refresh + bump);
  const activePattern = patterns.data?.find((p) => p.pattern === active);
  const versions = history.data?.versions ?? [];

  async function act(label: string, run: () => Promise<unknown>) {
    setBusy(true);
    setActionResult(null);
    try {
      await run();
      setActionResult({ ok: true, text: `${label}: done.` });
      setBump((value) => value + 1);
    } catch (caught) {
      setActionResult({ ok: false, text: `${label} refused — ${caught instanceof Error ? caught.message : "unknown error"}` });
    } finally {
      setBusy(false);
    }
  }

  const needsReviewer = !creds.reviewerToken;

  return (
    <div className="space-y-5">
      <div className="rounded-lg border border-violet-400/20 bg-violet-400/5 px-4 py-3 text-sm text-violet-200">
        Findings are deterministic detector output and stay <b>HYPOTHESIS</b> until a reviewer verifies them. Candidates are proposals; promotion requires a
        server-verified MEASURED evaluation, no regression, and a reviewer credential. Promotion never changes a running agent.
      </div>
      {actionResult && (
        <div role={actionResult.ok ? "status" : "alert"} className={`rounded-lg border px-4 py-3 text-sm ${actionResult.ok ? "border-emerald-400/20 bg-emerald-400/5 text-emerald-300" : "border-red-400/20 bg-red-400/5 text-red-300"}`}>
          {actionResult.text}
        </div>
      )}

      <div className="grid gap-5 xl:grid-cols-[0.9fr_1.1fr]">
        <Panel title="Failure patterns" subtitle="Across all imported runs">
          <StateView loading={patterns.loading} error={patterns.error} empty={!patterns.data?.length} emptyText="No findings. Import a run with make learn-import.">
            <Table head={["Pattern", "Findings", "Failed officially", "Tasks", "Reviewed"]}>
              {patterns.data?.map((p) => (
                <tr key={p.pattern} onClick={() => setPattern(p.pattern)} className={`cursor-pointer hover:bg-white/[0.025] ${active === p.pattern ? "bg-white/[0.04]" : ""}`}>
                  <Cell><span className="mono text-xs">{p.pattern}</span></Cell>
                  <Cell>{p.findings}</Cell>
                  <Cell>{p.conversations_failed_officially}</Cell>
                  <Cell><span className="text-xs">{p.tasks.join(", ")}</span></Cell>
                  <Cell><span className="text-xs">{p.verified} verified · {p.hypotheses} hypotheses</span></Cell>
                </tr>
              ))}
            </Table>
          </StateView>
          {activePattern && (
            <div className="mt-4 flex flex-wrap items-end gap-3 border-t border-[var(--line)] pt-4">
              <div className="min-w-56 flex-1"><Field label="Prompt name"><input value={promptName} onChange={(e) => setPromptName(e.target.value.trim())} className={inputClass} /></Field></div>
              <button
                disabled={busy || !activePattern.has_guidance_template}
                title={activePattern.has_guidance_template ? "" : "No remediation template for this pattern"}
                className={buttonClass}
                onClick={() => void act("Propose candidate", () => apiFetch(`/prompts/${encodeURIComponent(promptName)}/learn-candidates`, creds, { method: "POST", body: { pattern: active } }))}
              >
                <Sparkles size={15} />Propose candidate for {active}
              </button>
            </div>
          )}
        </Panel>

        <Panel title="Evidence" subtitle={active ? `${findings.data?.length ?? 0} findings for ${active}` : "Select a pattern"}>
          <StateView loading={findings.loading} error={findings.error} empty={!findings.data?.length} emptyText="No findings for this pattern.">
            <ul className="max-h-[560px] space-y-3 overflow-auto pr-1">
              {findings.data?.map((f) => (
                <li key={f.id} className="rounded-lg border border-[var(--line)] bg-[var(--panel-2)] p-3">
                  <div className="mb-2 flex flex-wrap items-center gap-2 text-xs">
                    <Badge value={f.status} />
                    <span>task {f.task_id ?? "—"} · trial {f.trial ?? "—"}</span>
                    <span className="text-[var(--muted)]">official reward {f.outcome.official_reward ?? "Not measured"} · {f.outcome.termination_reason ?? "—"}</span>
                  </div>
                  <p className="text-sm text-slate-200">{f.reason}</p>
                  <p className="mono mt-1 break-all text-[10px] text-[var(--muted)]">run {short(f.run_id)} · conversation {f.conversation_id} · {f.agent_id}</p>
                  {!!f.evidence.excerpts?.length && (
                    <ol className="mt-2 space-y-1 border-l border-[var(--line)] pl-3">
                      {f.evidence.excerpts.map((e) => (
                        <li key={e.index} className="text-xs leading-5"><span className="mono text-[var(--muted)]">#{e.index} {e.role}</span> <span className="text-slate-300">{e.text}</span></li>
                      ))}
                    </ol>
                  )}
                  {f.status === "HYPOTHESIS" && (
                    <div className="mt-3 flex gap-2">
                      <button disabled={busy || needsReviewer} className={ghostButtonClass} onClick={() => void act("Verify finding", () => apiFetch(`/learn/findings/${f.id}/review`, creds, { method: "POST", body: { verdict: "VERIFIED" }, reviewer: true }))}><CheckCircle2 size={14} />Verify</button>
                      <button disabled={busy || needsReviewer} className={ghostButtonClass} onClick={() => void act("Reject finding", () => apiFetch(`/learn/findings/${f.id}/review`, creds, { method: "POST", body: { verdict: "REJECTED" }, reviewer: true }))}><XCircle size={14} />Reject</button>
                      {needsReviewer && <span className="self-center text-[10px] text-[var(--muted)]">Reviewer token required</span>}
                    </div>
                  )}
                </li>
              ))}
            </ul>
          </StateView>
        </Panel>
      </div>

      <Panel title={`Prompt versions — ${promptName || "—"}`} subtitle="Registry history; content is addressed by SHA-256">
        <StateView loading={history.loading} error={history.error} empty={!versions.length} emptyText="No versions for this prompt name. A released baseline must be created first (POST /prompts).">
          <Table head={["Version", "Status", "Author / reviewer", "Sources", "Evaluations", "Actions"]}>
            {versions.map((v) => {
              const evaluations = history.data?.evaluations.filter((e) => e.candidate_id === v.id) ?? [];
              return (
                <tr key={v.id}>
                  <Cell><span className="font-medium">v{v.version}</span><span className="mono block text-[10px] text-[var(--muted)]">{v.content_sha256.slice(0, 12)}</span></Cell>
                  <Cell><Badge value={v.status} />{v.released_at && <span className="block text-[10px] text-[var(--muted)]">{when(v.released_at)}</span>}</Cell>
                  <Cell><span className="text-xs">{v.created_by}<span className="block text-[var(--muted)]">{v.reviewer ?? "—"}</span></span></Cell>
                  <Cell><span className="text-xs">{v.source_finding_ids.length} findings<span className="block text-[var(--muted)]">{v.source_trace_ids.filter((t) => t.startsWith("task:")).join(", ") || "—"}</span></span></Cell>
                  <Cell>
                    {evaluations.length ? (
                      <ul className="space-y-1 text-xs">
                        {evaluations.map((e) => (
                          <li key={e.id}><Badge value={e.execution_status} /> {e.candidate_successes}/{e.heldout_task_ids.length} vs {e.baseline_successes}/{e.heldout_task_ids.length} · unsafe {e.candidate_unsafe_writes} vs {e.baseline_unsafe_writes}</li>
                        ))}
                      </ul>
                    ) : (
                      <span className="text-xs text-slate-500">{v.status === "candidate" ? "Not measured" : "—"}</span>
                    )}
                  </Cell>
                  <Cell>
                    {v.status === "candidate" && (
                      <button disabled={busy || needsReviewer} className={ghostButtonClass} onClick={() => void act("Promote", () => apiFetch(`/prompt-versions/${v.id}/promote`, creds, { method: "POST", body: { note: "promoted from dashboard" }, reviewer: true }))}><GitBranch size={14} />Promote</button>
                    )}
                    {v.status === "superseded" && v.released_at && (
                      <button disabled={busy || needsReviewer} className={ghostButtonClass} onClick={() => void act("Roll back", () => apiFetch(`/prompts/${encodeURIComponent(promptName)}/rollback`, creds, { method: "POST", body: { to_version_id: v.id, note: "rollback from dashboard" }, reviewer: true }))}><RotateCcw size={14} />Roll back to v{v.version}</button>
                    )}
                  </Cell>
                </tr>
              );
            })}
          </Table>
          {!!history.data?.events.length && (
            <div className="mt-5 border-t border-[var(--line)] pt-4">
              <h3 className="mb-2 text-xs uppercase tracking-wider text-[var(--muted)]">Promotion history</h3>
              <ul className="space-y-1 text-xs">
                {history.data.events.map((e) => (
                  <li key={`${e.at}-${e.to_version_id}`}><span className="mono">{when(e.at)}</span> · {e.action} {short(e.from_version_id)} → {short(e.to_version_id)} by {e.reviewer_id}{e.note ? ` — ${e.note}` : ""}</li>
                ))}
              </ul>
            </div>
          )}
        </StateView>
      </Panel>
    </div>
  );
}
