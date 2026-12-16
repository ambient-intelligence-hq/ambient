// Server side of the jobs page: the engine's /v1/jobs routes with the full key.
// Only the API route under app/api/jobs calls this, after checking the caller
// is an admin. When runs get owners, the owner filter goes here (listRuns), so
// the page and its route do not change shape.

import "server-only";
import { EngineError, engineFetch } from "@/lib/ambient/engine";
import type {
  JobRecipe,
  JobRun,
  JobRunDetail,
  RunSummary,
  RunsPage,
} from "./types";

export async function jobsJson(
  method: "GET" | "POST",
  path: string,
  actorId: string,
  body?: unknown
): Promise<any> {
  const res = await engineFetch(
    method,
    `/jobs${path}`,
    body === undefined ? undefined : JSON.stringify(body),
    undefined,
    actorId
  );
  const text = await res.text();
  if (!res.ok) {
    throw new EngineError(res.status, `engine ${method} /jobs${path}`, text);
  }
  return text ? JSON.parse(text) : null;
}

// A recipe version never changes, so one read is enough for the life of the
// process. Only whether it is a manifest is kept.
const isManifest = new Map<string, boolean>();

async function manifestFlag(run: JobRun, actorId: string): Promise<boolean> {
  const key = `${run.recipe_name}@${run.recipe_version}`;
  const known = isManifest.get(key);
  if (known !== undefined) {
    return known;
  }
  try {
    const rec: JobRecipe = await jobsJson(
      "GET",
      `/recipes/${encodeURIComponent(run.recipe_name)}?version=${run.recipe_version}`,
      actorId
    );
    const flag = rec.spec?.executor === "manifest";
    isManifest.set(key, flag);
    return flag;
  } catch {
    return false;
  }
}

async function collectionNames(actorId: string): Promise<Map<string, string>> {
  try {
    const res = await engineFetch(
      "GET",
      "/collections",
      undefined,
      undefined,
      actorId
    );
    if (!res.ok) {
      return new Map();
    }
    const body = (await res.json()) as { data: { id: string; name: string }[] };
    return new Map(body.data.map((c) => [c.id, c.name]));
  } catch {
    return new Map();
  }
}

export type RunsQuery = {
  status?: string;
  limit?: number;
};

// The recent runs, each with its progress (the list route has none), the name
// of the collection it ran on, and whether it is a manifest run.
export async function listRuns(
  query: RunsQuery,
  actorId: string
): Promise<RunsPage> {
  const params = new URLSearchParams({ limit: String(query.limit ?? 50) });
  if (query.status) {
    params.set("status", query.status);
  }
  const [list, names] = await Promise.all([
    jobsJson("GET", `/runs?${params}`, actorId) as Promise<{ data: JobRun[] }>,
    collectionNames(actorId),
  ]);
  const data = await Promise.all(
    list.data.map(async (run): Promise<RunSummary | null> => {
      try {
        const [detail, manifest] = await Promise.all([
          jobsJson("GET", `/runs/${run.id}`, actorId) as Promise<JobRunDetail>,
          manifestFlag(run, actorId),
        ]);
        const col = /^collection:(.+)$/.exec(run.source ?? "");
        return {
          ...detail,
          dataset: col ? (names.get(col[1]) ?? null) : null,
          manifest,
        };
      } catch {
        // A run removed between the two reads.
        return null;
      }
    })
  );
  return {
    data: data.filter((r): r is RunSummary => r !== null),
    read_at: new Date().toISOString(),
  };
}

export async function getRun(id: string, actorId: string): Promise<RunSummary> {
  const run: JobRunDetail = await jobsJson("GET", `/runs/${id}`, actorId);
  const col = /^collection:(.+)$/.exec(run.source ?? "");
  const [manifest, names] = await Promise.all([
    manifestFlag(run, actorId),
    col ? collectionNames(actorId) : Promise.resolve(new Map<string, string>()),
  ]);
  return {
    ...run,
    dataset: col ? (names.get(col[1]) ?? null) : null,
    manifest,
  };
}
