// Server side of the jobs page: the engine's /v1/jobs routes with the full key.
// Only the API route under app/api/jobs calls this, after checking the caller
// is an admin. When runs get owners, the owner filter goes here (listRuns), so
// the page and its route do not change shape.

import "server-only";
import { EngineError, engineFetch } from "@/lib/ambient/engine";
import { mergeRunLists, needsDetailRead } from "./shape";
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

// The recipe version a run used, read through the run so it comes from the
// run owner's space (GET /v1/jobs/runs/{id}/recipe). An engine without that
// route answers a bare 404 (no error code): then the shared recipes route.
export async function getRunRecipe(
  run: Pick<JobRun, "id" | "recipe_name" | "recipe_version"> | string,
  actorId: string
): Promise<JobRecipe> {
  const id = typeof run === "string" ? run : run.id;
  try {
    return await jobsJson("GET", `/runs/${id}/recipe`, actorId);
  } catch (error) {
    if (
      !(error instanceof EngineError && error.status === 404 && !error.code)
    ) {
      throw error;
    }
  }
  const named =
    typeof run === "string"
      ? ((await jobsJson("GET", `/runs/${id}`, actorId)) as JobRun)
      : run;
  return jobsJson(
    "GET",
    `/recipes/${encodeURIComponent(named.recipe_name)}?version=${named.recipe_version}`,
    actorId
  );
}

// Whether a run's recipe is a manifest, per run: a run's recipe version never
// changes, and with owners the same name and version can be two recipes.
const isManifest = new Map<string, boolean>();
const MAX_CACHED = 2000;

function remember<V>(cache: Map<string, V>, key: string, value: V) {
  if (cache.size >= MAX_CACHED) {
    const oldest = cache.keys().next().value;
    if (oldest !== undefined) {
      cache.delete(oldest);
    }
  }
  cache.set(key, value);
}

// Unknown (the read failed) counts as a manifest and is not kept: the page is
// for manifest runs, and a recipe run then only shows a Rows tab whose read
// answers that it is not a manifest. Saying false would hide a manifest run's
// rows over one failed read.
// A failed read is tried again after a minute, not on every poll.
const RECIPE_RETRY_MS = 60_000;
const recipeFailedAt = new Map<string, number>();

async function manifestFlag(run: JobRun, actorId: string): Promise<boolean> {
  const known = isManifest.get(run.id);
  if (known !== undefined) {
    return known;
  }
  const failed = recipeFailedAt.get(run.id);
  if (failed !== undefined && Date.now() - failed < RECIPE_RETRY_MS) {
    return true;
  }
  try {
    const rec = await getRunRecipe(run, actorId);
    const flag = rec.spec?.executor === "manifest";
    remember(isManifest, run.id, flag);
    recipeFailedAt.delete(run.id);
    return flag;
  } catch {
    remember(recipeFailedAt, run.id, Date.now());
    return true;
  }
}

// Collection names change rarely: read them at most once a minute.
const NAMES_TTL_MS = 60_000;
let names: { at: number; map: Promise<Map<string, string>> } | null = null;

function collectionNames(actorId: string): Promise<Map<string, string>> {
  if (names && Date.now() - names.at < NAMES_TTL_MS) {
    return names.map;
  }
  const map = (async () => {
    try {
      const res = await engineFetch(
        "GET",
        "/collections",
        undefined,
        undefined,
        actorId
      );
      if (!res.ok) {
        throw new Error(String(res.status));
      }
      const body = (await res.json()) as {
        data: { id: string; name: string }[];
      };
      return new Map(body.data.map((c) => [c.id, c.name]));
    } catch {
      // Not kept: the next read tries again.
      names = null;
      return new Map<string, string>();
    }
  })();
  names = { at: Date.now(), map };
  return map;
}

// Each run's last detail read, with the list row's updated_at it was read
// under. A finished run is read again only when that changes (see
// needsDetailRead in shape.ts); the cache is shared by every open page.
const details = new Map<
  string,
  { at: number; detail: JobRunDetail; updatedAt: string }
>();

async function runDetail(run: JobRun, actorId: string): Promise<JobRunDetail> {
  const cached = details.get(run.id);
  if (cached && !needsDetailRead(run, cached, Date.now())) {
    return cached.detail;
  }
  const detail: JobRunDetail = await jobsJson(
    "GET",
    `/runs/${run.id}`,
    actorId
  );
  remember(details, run.id, {
    at: Date.now(),
    detail,
    updatedAt: run.updated_at,
  });
  return detail;
}

export type RunsQuery = {
  status?: string;
  limit?: number;
};

// The most running, and the most paused, runs read besides the recent ones.
const OPEN_LIMIT = 50;

const datasetOf = (run: JobRun, map: Map<string, string>) => {
  const col = /^collection:(.+)$/.exec(run.source ?? "");
  return col ? (map.get(col[1]) ?? null) : null;
};

// The recent runs, and the running or paused runs however old (they still
// spend, or wait on someone), each with its progress (the list route has
// none), the name of the collection it ran on, and whether it is a manifest
// run. A run whose detail cannot be read stays in the list with a mark; only
// a run the engine no longer has (404) is left out.
export async function listRuns(
  query: RunsQuery,
  actorId: string
): Promise<RunsPage> {
  const params = new URLSearchParams({ limit: String(query.limit ?? 50) });
  if (query.status) {
    params.set("status", query.status);
  }
  const read = (q: URLSearchParams) =>
    jobsJson("GET", `/runs?${q}`, actorId) as Promise<{ data: JobRun[] }>;
  const open = query.status
    ? []
    : ["running", "paused"].map((status) =>
        read(new URLSearchParams({ limit: String(OPEN_LIMIT), status }))
      );
  const [recent, map, ...opened] = await Promise.all([
    read(params),
    collectionNames(actorId),
    ...open,
  ]);
  const runs = mergeRunLists(recent.data, ...opened.map((o) => o.data));
  const data = await Promise.all(
    runs.map(async (run): Promise<RunSummary | null> => {
      const [detail, manifest] = await Promise.allSettled([
        runDetail(run, actorId),
        manifestFlag(run, actorId),
      ]);
      const base = {
        dataset: datasetOf(run, map),
        manifest: manifest.status === "fulfilled" ? manifest.value : true,
      };
      if (detail.status === "fulfilled") {
        return { ...detail.value, ...run, ...base };
      }
      const error = detail.reason;
      if (error instanceof EngineError && error.status === 404) {
        return null;
      }
      // Keep the row: the last detail read, or none, marked as not read now.
      const last = details.get(run.id)?.detail;
      return {
        ...unreadProgress,
        ...last,
        ...run,
        ...base,
        details_error:
          error instanceof EngineError
            ? (error.engineMessage ?? `engine answered ${error.status}`)
            : "the engine could not be reached",
      };
    })
  );
  return {
    data: data.filter((r): r is RunSummary => r !== null),
    read_at: new Date().toISOString(),
  };
}

// Progress for a run whose detail has never been read.
const unreadProgress = {
  cost_per_item: null,
  done: 0,
  failed: 0,
  failed_by_kind: {},
  pending: 0,
  projected_remaining_usd: null,
  reused: 0,
  running: 0,
  seconds_per_item: null,
  spent: 0,
  total: 0,
} satisfies Omit<JobRunDetail, keyof JobRun>;

export async function getRun(id: string, actorId: string): Promise<RunSummary> {
  const run: JobRunDetail = await jobsJson("GET", `/runs/${id}`, actorId);
  remember(details, run.id, {
    at: Date.now(),
    detail: run,
    updatedAt: run.updated_at,
  });
  const [manifest, map] = await Promise.all([
    manifestFlag(run, actorId),
    /^collection:/.test(run.source ?? "")
      ? collectionNames(actorId)
      : Promise.resolve(new Map<string, string>()),
  ]);
  return { ...run, dataset: datasetOf(run, map), manifest };
}
