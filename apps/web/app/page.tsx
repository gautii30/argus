"use client";

import { Beaker, Bot, Gauge, KeyRound, Play, RefreshCw, Search, ShieldCheck, Sparkles, UserCheck } from "lucide-react";
import { useEffect, useMemo, useState } from "react";

import { Notice } from "./components/ui";
import type { Credentials } from "./lib/api";
import type { Trace } from "./lib/types";
import { AgentsSection } from "./sections/agents";
import { DemoSection } from "./sections/demo";
import { EvaluationSection } from "./sections/evaluation";
import { GuardrailsSection } from "./sections/guardrails";
import { ImprovementSection } from "./sections/improvement";
import { OverviewSection } from "./sections/overview";
import { TracesSection } from "./sections/traces";

type Tab = "overview" | "agents" | "traces" | "guardrails" | "evaluation" | "improvement" | "demo";

const NAVIGATION = [
  { id: "overview" as const, label: "Overview", icon: Gauge },
  { id: "agents" as const, label: "Agents", icon: Bot },
  { id: "traces" as const, label: "Trace Explorer", icon: Search },
  { id: "guardrails" as const, label: "Guardrails", icon: ShieldCheck },
  { id: "evaluation" as const, label: "Evaluation Lab", icon: Beaker },
  { id: "improvement" as const, label: "Improvement Studio", icon: Sparkles },
  { id: "demo" as const, label: "Live Demo", icon: Play },
];

function stored(key: string): string {
  try {
    return typeof window === "undefined" ? "" : (localStorage.getItem(key) ?? "");
  } catch {
    return "";
  }
}

function store(key: string, value: string) {
  try {
    localStorage.setItem(key, value);
  } catch {
    /* storage unavailable; the value still lives in memory */
  }
}

export default function Home() {
  // Start empty on both server and client so hydration matches; stored values load after mount.
  const [apiKey, setApiKey] = useState("");
  const [actorToken, setActorToken] = useState("");
  // The reviewer credential is never persisted: it lives in memory for this tab only.
  const [reviewerToken, setReviewerToken] = useState("");
  const [tab, setTab] = useState<Tab>("overview");
  const [refresh, setRefresh] = useState(0);
  const [openTrace, setOpenTrace] = useState<Trace | null>(null);
  useEffect(() => {
    const timer = window.setTimeout(() => {
      setApiKey(stored("argus_api_key"));
      setActorToken(stored("argus_actor_token"));
    }, 0);
    return () => window.clearTimeout(timer);
  }, []);
  const creds: Credentials = useMemo(() => ({ apiKey, actorToken, reviewerToken }), [apiKey, actorToken, reviewerToken]);

  const input = "w-48 rounded-lg border border-[var(--line)] bg-[var(--panel)] py-2 pl-9 pr-3 text-sm";

  return (
    <main className="min-h-screen lg:grid lg:grid-cols-[232px_1fr]">
      <aside className="border-b border-[var(--line)] bg-[#090d13]/95 p-5 lg:min-h-screen lg:border-b-0 lg:border-r">
        <div className="mb-8 flex items-center gap-3">
          <div className="grid h-10 w-10 place-items-center rounded-xl border border-cyan-400/30 bg-cyan-400/10 text-cyan-300"><ShieldCheck size={23} /></div>
          <div><div className="font-semibold tracking-[0.18em]">ARGUS</div><div className="text-xs text-[var(--muted)]">Reliability console</div></div>
        </div>
        <nav aria-label="Primary navigation" className="flex gap-1 overflow-x-auto lg:block lg:space-y-1">
          {NAVIGATION.map(({ id, label, icon: Icon }) => (
            <button key={id} onClick={() => setTab(id)} aria-current={tab === id ? "page" : undefined} className={`flex shrink-0 items-center gap-3 rounded-lg px-3 py-2.5 text-left text-sm transition lg:w-full ${tab === id ? "bg-white/8 text-white" : "text-[var(--muted)] hover:bg-white/5 hover:text-white"}`}>
              <Icon size={17} />{label}
            </button>
          ))}
        </nav>
      </aside>

      <section className="min-w-0 p-5 md:p-8 lg:p-10">
        <header className="mb-8 flex flex-col justify-between gap-4 border-b border-[var(--line)] pb-6 xl:flex-row xl:items-center">
          <div>
            <p className="mb-1 text-xs font-medium uppercase tracking-[0.18em] text-cyan-300">Observe · Control · Learn</p>
            <h1 className="text-2xl font-semibold">{NAVIGATION.find((item) => item.id === tab)?.label}</h1>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <label className="relative"><span className="sr-only">Project API key</span><KeyRound className="absolute left-3 top-2.5 text-slate-500" size={16} /><input type="password" autoComplete="off" value={apiKey} onChange={(e) => { setApiKey(e.target.value); store("argus_api_key", e.target.value); }} placeholder="Project API key" className={input} /></label>
            <label className="relative"><span className="sr-only">Actor token</span><ShieldCheck className="absolute left-3 top-2.5 text-slate-500" size={16} /><input type="password" autoComplete="off" value={actorToken} onChange={(e) => { setActorToken(e.target.value); store("argus_actor_token", e.target.value); }} placeholder="Actor token (demo)" className={input} /></label>
            <label className="relative"><span className="sr-only">Reviewer token</span><UserCheck className="absolute left-3 top-2.5 text-slate-500" size={16} /><input type="password" autoComplete="off" value={reviewerToken} onChange={(e) => setReviewerToken(e.target.value)} placeholder="Reviewer token (not saved)" className={input} /></label>
            <button aria-label="Refresh data" onClick={() => setRefresh((value) => value + 1)} className="rounded-lg border border-[var(--line)] bg-[var(--panel)] p-2.5 text-[var(--muted)] hover:text-white"><RefreshCw size={16} /></button>
          </div>
        </header>

        {!apiKey && <Notice>Enter the project API key from your <span className="mono">.env</span> to load data. The actor token is needed only for the Live Demo; a reviewer token only for reviewing, promoting or rolling back.</Notice>}

        {apiKey && tab === "overview" && <OverviewSection creds={creds} refresh={refresh} onOpenTrace={(trace) => { setOpenTrace(trace); setTab("traces"); }} />}
        {apiKey && tab === "agents" && <AgentsSection creds={creds} refresh={refresh} />}
        {apiKey && tab === "traces" && <TracesSection creds={creds} refresh={refresh} initial={openTrace} />}
        {apiKey && tab === "guardrails" && <GuardrailsSection creds={creds} refresh={refresh} />}
        {apiKey && tab === "evaluation" && <EvaluationSection creds={creds} refresh={refresh} />}
        {apiKey && tab === "improvement" && <ImprovementSection creds={creds} refresh={refresh} />}
        {tab === "demo" && <DemoSection creds={creds} onRan={() => setRefresh((value) => value + 1)} />}
      </section>
    </main>
  );
}
