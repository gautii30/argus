import type { LucideIcon } from "lucide-react";
import { Loader2 } from "lucide-react";
import type { ReactNode } from "react";

export function Metric({ label, value, icon: Icon, hint }: { label: string; value: string; icon: LucideIcon; hint?: string }) {
  return (
    <div className="rounded-xl border border-[var(--line)] bg-[var(--panel)] p-5 shadow-2xl shadow-black/10">
      <div className="mb-4 flex items-center justify-between text-sm text-[var(--muted)]">
        <span>{label}</span>
        <Icon size={17} className="text-cyan-300" />
      </div>
      <div className={`font-semibold tracking-tight ${value === "Not measured" ? "text-lg text-slate-500" : "text-3xl"}`}>{value}</div>
      {hint && <div className="mt-2 text-xs text-[var(--muted)]">{hint}</div>}
    </div>
  );
}

export function Panel({ title, subtitle, children, actions }: { title: string; subtitle?: string; children: ReactNode; actions?: ReactNode }) {
  return (
    <section className="overflow-hidden rounded-xl border border-[var(--line)] bg-[var(--panel)]">
      <div className="flex items-start justify-between gap-3 border-b border-[var(--line)] px-5 py-4">
        <div>
          <h2 className="font-medium">{title}</h2>
          {subtitle && <p className="mt-1 text-xs text-[var(--muted)]">{subtitle}</p>}
        </div>
        {actions}
      </div>
      <div className="p-5">{children}</div>
    </section>
  );
}

const BADGE: Record<string, string> = {
  BLOCK: "border-red-400/20 bg-red-400/10 text-red-300",
  ALLOW: "border-emerald-400/20 bg-emerald-400/10 text-emerald-300",
  MEASURED: "border-emerald-400/20 bg-emerald-400/10 text-emerald-300",
  MEASURED_OFFICIAL_RUN: "border-emerald-400/20 bg-emerald-400/10 text-emerald-300",
  SIMULATED: "border-amber-400/20 bg-amber-400/10 text-amber-200",
  LIVE: "border-sky-400/20 bg-sky-400/10 text-sky-300",
  UNLABELED: "border-slate-500/20 bg-slate-500/10 text-slate-400",
  HYPOTHESIS: "border-amber-400/20 bg-amber-400/10 text-amber-200",
  VERIFIED: "border-emerald-400/20 bg-emerald-400/10 text-emerald-300",
  REJECTED: "border-slate-500/20 bg-slate-500/10 text-slate-400",
  released: "border-emerald-400/20 bg-emerald-400/10 text-emerald-300",
  candidate: "border-violet-400/20 bg-violet-400/10 text-violet-300",
  superseded: "border-slate-500/20 bg-slate-500/10 text-slate-400",
  VALID: "border-emerald-400/20 bg-emerald-400/10 text-emerald-300",
  NOT_VALID: "border-red-400/20 bg-red-400/10 text-red-300",
  HISTORICAL_EXTERNAL_AGENT_TRAJECTORIES: "border-violet-400/20 bg-violet-400/10 text-violet-300",
};

export function Badge({ value }: { value: string }) {
  const color = BADGE[value] ?? "border-slate-500/20 bg-slate-500/10 text-slate-300";
  return <span className={`inline-flex whitespace-nowrap rounded-full border px-2 py-1 text-[10px] font-semibold tracking-wider ${color}`}>{value}</span>;
}

export function Empty({ children = "No data yet." }: { children?: ReactNode }) {
  return <div className="grid min-h-28 place-items-center px-4 text-center text-sm text-[var(--muted)]">{children}</div>;
}

export function Notice({ children, danger = false }: { children: ReactNode; danger?: boolean }) {
  return (
    <div role={danger ? "alert" : "status"} className={`mb-5 rounded-lg border px-4 py-3 text-sm ${danger ? "border-red-400/20 bg-red-400/5 text-red-300" : "border-cyan-400/20 bg-cyan-400/5 text-cyan-200"}`}>
      {children}
    </div>
  );
}

/** Loading, error and empty states in one place, so every section handles all three. */
export function StateView({ loading, error, empty, emptyText, children }: { loading: boolean; error: string; empty: boolean; emptyText: ReactNode; children: ReactNode }) {
  if (error) return <div role="alert" className="rounded-lg border border-red-400/20 bg-red-400/5 px-4 py-3 text-sm text-red-300">{error}</div>;
  if (loading && empty)
    return (
      <div className="grid min-h-28 place-items-center text-sm text-[var(--muted)]">
        <span className="flex items-center gap-2"><Loader2 size={16} className="animate-spin" />Loading…</span>
      </div>
    );
  if (empty) return <Empty>{emptyText}</Empty>;
  return <>{children}</>;
}

export function Field({ label, children }: { label: string; children: ReactNode }) {
  return (
    <label className="block">
      <span className="mb-2 block text-xs font-medium uppercase tracking-wider text-[var(--muted)]">{label}</span>
      {children}
    </label>
  );
}

export function Table({ head, children }: { head: string[]; children: ReactNode }) {
  return (
    <div className="overflow-x-auto">
      <table className="w-full border-collapse text-left text-sm">
        <thead className="text-xs uppercase tracking-wider text-slate-500">
          <tr>{head.map((h) => <th key={h} className="pb-3 pr-3 font-medium">{h}</th>)}</tr>
        </thead>
        <tbody>{children}</tbody>
      </table>
    </div>
  );
}

export function Cell({ children, className = "" }: { children: ReactNode; className?: string }) {
  return <td className={`border-t border-[var(--line)] py-3 pr-3 align-top ${className}`}>{children}</td>;
}

export function Chip({ active, onClick, children }: { active: boolean; onClick: () => void; children: ReactNode }) {
  return (
    <button type="button" onClick={onClick} aria-pressed={active} className={`rounded-full border px-3 py-1 text-xs transition ${active ? "border-cyan-300/50 bg-cyan-300/10 text-cyan-200" : "border-[var(--line)] text-[var(--muted)] hover:text-white"}`}>
      {children}
    </button>
  );
}

export const inputClass = "w-full rounded-lg border border-[var(--line)] bg-[var(--panel-2)] px-3 py-2 text-sm";
export const buttonClass = "inline-flex items-center justify-center gap-2 rounded-lg bg-cyan-300 px-3 py-2 text-sm font-semibold text-slate-950 transition hover:bg-cyan-200 disabled:cursor-not-allowed disabled:opacity-40";
export const ghostButtonClass = "inline-flex items-center justify-center gap-2 rounded-lg border border-[var(--line)] px-3 py-2 text-sm text-slate-200 transition hover:bg-white/5 disabled:cursor-not-allowed disabled:opacity-40";
