"use client";

// Browser-side calls for the jobs page, through the Studio's /api/jobs route
// (admins only). The SWR keys are these paths, so a story can answer them
// from fixtures with its own fetcher.

import type { RunAction } from "./types";

const BASE = `${process.env.NEXT_PUBLIC_BASE_PATH ?? ""}/api/jobs`;

export const jobsPath = (path: string, query: object = {}) => {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries(query)) {
    if (v !== undefined && v !== null && v !== "") {
      q.set(k, String(v));
    }
  }
  const s = q.toString();
  return `${BASE}/${path}${s ? `?${s}` : ""}`;
};

export class JobsApiError extends Error {
  status: number;
  constructor(message: string, status: number) {
    super(message);
    this.status = status;
  }
}

async function read(res: Response) {
  const text = await res.text();
  let body: any = null;
  try {
    body = text ? JSON.parse(text) : null;
  } catch {
    body = null;
  }
  if (!res.ok) {
    throw new JobsApiError(
      body?.error ?? `${res.status} ${res.statusText}`,
      res.status
    );
  }
  return body;
}

export const jobsFetcher = (url: string) =>
  fetch(url, { cache: "no-store" }).then(read);

export function runAction(
  runId: string,
  action: RunAction,
  budgetUsd?: number
): Promise<any> {
  return fetch(jobsPath(`runs/${runId}/${action}`), {
    body: JSON.stringify(
      budgetUsd === undefined ? {} : { budget_usd: budgetUsd }
    ),
    headers: { "content-type": "application/json" },
    method: "POST",
  }).then(read);
}
