"use client";

import { useCallback, useEffect, useState } from "react";

import type { RateValue } from "./types";

export const API_URL = process.env.NEXT_PUBLIC_ARGUS_API_URL ?? "http://localhost:8000";

export type Credentials = { apiKey: string; actorToken: string; reviewerToken: string };

export class ApiError extends Error {
  constructor(
    public status: number,
    public reasonCode: string | null,
    message: string,
  ) {
    super(message);
  }
}

function describe(status: number, detail: unknown): { reason: string | null; message: string } {
  if (detail && typeof detail === "object" && "reason_code" in detail) {
    const d = detail as { reason_code: string; explanation?: string };
    return { reason: d.reason_code, message: `${d.reason_code}: ${d.explanation ?? ""}`.trim() };
  }
  if (typeof detail === "string") return { reason: null, message: detail };
  if (status === 401) return { reason: null, message: "Authentication failed. Check the project API key." };
  return { reason: null, message: `Request failed with HTTP ${status}` };
}

export async function apiFetch<T>(
  path: string,
  creds: Credentials,
  init: { method?: "GET" | "POST"; body?: unknown; reviewer?: boolean; actor?: boolean } = {},
): Promise<T> {
  const headers: Record<string, string> = { Authorization: `Bearer ${creds.apiKey}` };
  if (init.body !== undefined) headers["Content-Type"] = "application/json";
  if (init.actor) headers["X-Argus-Actor-Token"] = creds.actorToken;
  if (init.reviewer) headers["X-Argus-Reviewer-Token"] = creds.reviewerToken;
  let response: Response;
  try {
    response = await fetch(`${API_URL}${path}`, {
      method: init.method ?? "GET",
      headers,
      body: init.body === undefined ? undefined : JSON.stringify(init.body),
      cache: "no-store",
    });
  } catch {
    throw new ApiError(0, null, `Cannot reach the ARGUS API at ${API_URL}.`);
  }
  if (!response.ok) {
    let detail: unknown = null;
    try {
      detail = (await response.json()).detail;
    } catch {
      /* non-JSON error body */
    }
    const { reason, message } = describe(response.status, detail);
    throw new ApiError(response.status, reason, message);
  }
  return (await response.json()) as T;
}

export type Loadable<T> = {
  data: T | null;
  error: string;
  loading: boolean;
  reload: () => void;
};

/** GET a resource whenever the path or credentials change. Nothing is fetched without a key. */
export function useApi<T>(path: string | null, creds: Credentials, refreshKey = 0): Loadable<T> {
  const [state, setState] = useState<{ data: T | null; error: string; loading: boolean }>({
    data: null,
    error: "",
    loading: false,
  });
  const [tick, setTick] = useState(0);
  const reload = useCallback(() => setTick((value) => value + 1), []);

  useEffect(() => {
    if (!path || !creds.apiKey) return;
    let cancelled = false;
    const timer = window.setTimeout(() => {
      setState((current) => ({ ...current, loading: true, error: "" }));
      apiFetch<T>(path, creds)
        .then((data) => !cancelled && setState({ data, error: "", loading: false }))
        .catch((caught: unknown) => {
          if (cancelled) return;
          setState({
            data: null,
            error: caught instanceof Error ? caught.message : "Unable to load data",
            loading: false,
          });
        });
    }, 0);
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
    // creds is compared by its fields so a new object with the same values does not refetch.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [path, creds.apiKey, tick, refreshKey]);

  return { ...state, reload };
}

export function pct(numerator: number, denominator: number): string {
  return denominator ? `${((numerator / denominator) * 100).toFixed(1)}%` : "Not measured";
}

export function rate(value: number | null | undefined): string {
  return value === null || value === undefined ? "Not measured" : `${(value * 100).toFixed(1)}%`;
}

/** Display a server-computed rate; anything not MEASURED is "Not measured", never a percentage. */
export function rateValue(r: RateValue | null | undefined): string {
  return r && r.status === "MEASURED" && r.value !== null ? `${(r.value * 100).toFixed(1)}%` : "Not measured";
}

export function rateHint(r: RateValue | null | undefined, unit: string, minimum: number): string {
  if (!r) return "Not rated: provenance unknown";
  if (r.status === "NOT_MEASURED") return `No ${unit} in this population`;
  const base = `${r.numerator} of ${r.denominator} ${unit}`;
  return r.status === "MEASURED" ? base : `${base} (needs ≥ ${minimum} to report a rate)`;
}

export function when(value: string | null | undefined): string {
  if (!value) return "—";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
}
