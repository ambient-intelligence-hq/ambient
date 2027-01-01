"use client";

// Browser-side calls to the video index, through the Studio's
// /api/ambient/index proxy. Errors carry the engine's message and status, so a
// 409 (e.g. "changing segmenter needs a re-index") can be shown as is.

import type {
  Collection,
  CollectionDetails,
  CollectionVideosPage,
  CollectionVideosQuery,
  EstimateRequest,
  ImportPreview,
  ImportRecord,
  ImportRequest,
  IndexCapabilities,
  IndexedSegment,
  IndexRecipe,
  MomentDetail,
  SearchRequest,
  SearchResponse,
  TranscriptResponse,
} from "./index-types";

const BASE = `${process.env.NEXT_PUBLIC_BASE_PATH ?? ""}/api/ambient/index`;

export class IndexApiError extends Error {
  status: number;
  code?: string;
  details?: unknown;
  constructor(
    message: string,
    status: number,
    code?: string,
    details?: unknown
  ) {
    super(message);
    this.status = status;
    this.code = code;
    this.details = details;
  }
}

export const indexPath = (path: string, query: object = {}) => {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries(query)) {
    if (v !== undefined && v !== null && v !== "") {
      q.set(k, String(v));
    }
  }
  const s = q.toString();
  return `${BASE}/${path}${s ? `?${s}` : ""}`;
};

async function call<T>(
  method: string,
  url: string,
  body?: unknown
): Promise<T> {
  const res = await fetch(url, {
    body: body === undefined ? undefined : JSON.stringify(body),
    headers:
      body === undefined ? undefined : { "content-type": "application/json" },
    method,
  });
  const data = await res.json().catch(() => null);
  if (!res.ok) {
    // Engine errors are {"detail":{"error":{"code","message","details"}}}; the
    // proxy's own are {"error": "..."}.
    const err = data?.detail?.error ?? data?.error;
    const message =
      (typeof err === "string" ? err : err?.message) ??
      (res.status >= 500
        ? `The engine could not answer (HTTP ${res.status}). Its log has the details.`
        : `request failed (${res.status})`);
    throw new IndexApiError(message, res.status, err?.code, err?.details);
  }
  return data as T;
}

// For SWR: `useSWR(indexPath("collections"), indexFetcher)`.
export const indexFetcher = <T>(url: string) => call<T>("GET", url);

const seg = encodeURIComponent;

export const indexApi = {
  cancelImport: (id: string) =>
    call<ImportRecord>("POST", indexPath(`imports/${seg(id)}/cancel`)),
  capabilities: () =>
    call<IndexCapabilities>("GET", indexPath("index/capabilities")),
  collection: (id: string) =>
    call<Collection>("GET", indexPath(`collections/${seg(id)}`)),
  collections: () =>
    call<{ data: Collection[] }>("GET", indexPath("collections")),
  createCollection: (
    body: { name: string; index?: IndexRecipe } & CollectionDetails
  ) =>
    call<Collection>("POST", indexPath("collections"), body),
  createImport: (body: ImportRequest) =>
    call<ImportRecord>("POST", indexPath("imports"), body),
  estimate: (body: EstimateRequest) =>
    call<ImportPreview>("POST", indexPath("imports/estimate"), body),
  getImport: (id: string) =>
    call<ImportRecord>("GET", indexPath(`imports/${seg(id)}`)),
  imports: () => call<{ data: ImportRecord[] }>("GET", indexPath("imports")),
  moment: (id: string) =>
    call<MomentDetail>("GET", indexPath("moments", { id })),
  rebuildTables: (id: string) =>
    call<{ build_id: string }>(
      "POST",
      indexPath(`collections/${seg(id)}/tables/rebuild`)
    ),
  reindex: (id: string, fileIds?: string[]) =>
    call<{ queued: number }>(
      "POST",
      indexPath(`collections/${seg(id)}/reindex`),
      fileIds ? { file_ids: fileIds } : {}
    ),
  search: (body: SearchRequest) =>
    call<SearchResponse>("POST", indexPath("search"), body),
  segments: (
    fileId: string,
    query: { level?: number; start?: number; end?: number } = {}
  ) =>
    call<{ data: IndexedSegment[] }>(
      "GET",
      indexPath(`files/${seg(fileId)}/segments`, query)
    ),
  transcript: (fileId: string, query: { start?: number; end?: number } = {}) =>
    call<TranscriptResponse>(
      "GET",
      indexPath(`files/${seg(fileId)}/transcript`, query)
    ),
  updateCollection: (
    id: string,
    body: {
      name?: string;
      index?: IndexRecipe;
      reindex?: boolean;
    } & CollectionDetails
  ) => call<Collection>("PATCH", indexPath(`collections/${seg(id)}`), body),
  videos: (id: string, query: CollectionVideosQuery = {}) =>
    call<CollectionVideosPage>(
      "GET",
      indexPath(`collections/${seg(id)}/videos`, query)
    ),
};
