// Server-side client for the Ambient engine (Anthropic Managed Agents protocol).
// Used by the Ambient AI-SDK provider (lib/ai/ambient-provider.ts) to drive the
// engine as if it were a model, and by API routes for files/sessions.
//
// Config comes from env (server-only): ENGINE_URL + ENGINE_API_KEY.

import type { EngineStatus } from "@/lib/engine-status";
import { type EngineScope, engineAuthHeaders } from "./engine-auth";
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
  SessionScope,
  TranscriptResponse,
} from "./index-types";

export type { EngineScope, MemberScope } from "./engine-auth";

const ENGINE_URL = (process.env.ENGINE_URL || "http://127.0.0.1:8080").replace(/\/$/, "");

// The key and identity headers for `scope` (lib/ambient/engine-auth.ts, the
// only code that reads the engine's keys), plus the call's own headers. Pass
// the scope engineScopeFor (lib/auth-guard.ts) gives on every call made for a
// member or visitor; leave it out only for an admin's own calls.
function headers(scope: EngineScope, extra: Record<string, string> = {}): Record<string, string> {
  return { ...extra, ...engineAuthHeaders(scope) };
}

// The engine's HTTP status travels on the error, so a route can tell a 404
// (not there, or not visible in this scope) from the engine being down.
export class EngineError extends Error {
  status: number;
  // The engine's own error code and sentence, when the body carried them
  // ({"detail":{"error":{"code","message"}}}), e.g. "paused".
  code?: string;
  // The engine's error details, e.g. a manifest's problems.
  details?: Record<string, unknown>;
  engineMessage?: string;
  constructor(status: number, message: string, body?: string) {
    super(message);
    this.status = status;
    try {
      const err = JSON.parse(body ?? "")?.detail?.error;
      if (typeof err?.code === "string") {
        this.code = err.code;
      }
      if (typeof err?.message === "string") {
        this.engineMessage = err.message;
      }
      if (err?.details && typeof err.details === "object") {
        this.details = err.details;
      }
    } catch {
      // Not JSON: the status and the raw text are all there is.
    }
  }
}

async function json(
  method: string,
  path: string,
  body?: unknown,
  scope?: EngineScope
) {
  const res = await fetch(`${ENGINE_URL}/v1${path}`, {
    method,
    headers: headers(scope, body ? { "content-type": "application/json" } : {}),
    body: body ? JSON.stringify(body) : undefined,
    cache: "no-store",
  });
  if (!res.ok) {
    const text = await res.text();
    throw new EngineError(
      res.status,
      `engine ${method} ${path} -> ${res.status}: ${text.slice(0, 300)}`,
      text
    );
  }
  return res.status === 204 ? null : res.json();
}

// Paid work: whether questions and imports may start, and today's spend.
// Full key only, so these never carry a scope.
export const getEngineStatus = (): Promise<EngineStatus> =>
  json("GET", "/admin/status");
export const pauseEngine = (reason?: string): Promise<EngineStatus> =>
  json("POST", "/admin/pause", { reason: reason ?? null });
export const resumeEngine = (): Promise<EngineStatus> =>
  json("POST", "/admin/resume");

export interface EngineFile {
  id: string;
  filename: string;
  mime_type: string;
  size_bytes: number;
  created_at: string;
  description_status?: string | null;
  description?: string;
  source_type?: string | null;
  source_status?: string | null;
  source_error?: string | null;
  // Video index (engine with INDEX_ENABLED).
  collection_id?: string | null;
  metadata?: Record<string, unknown>;
  duration?: number | null;
  index_status?: string | null;
  index_stages?: Record<string, string>;
  index_error?: string | null;
  index_warnings?: string[];
  segments_count?: number | null;
}
export interface EngineSession {
  id: string;
  status: string;
  metadata?: Record<string, unknown>;
  created_at: string;
  updated_at: string;
}

// ---- files -----------------------------------------------------------------
export const listFiles = (scope?: EngineScope): Promise<{ data: EngineFile[] }> =>
  json("GET", "/files", undefined, scope);
export const getFile = (id: string): Promise<EngineFile> => json("GET", `/files/${id}`);
export const deleteFile = (id: string) => json("DELETE", `/files/${id}`);

// Ranged content URL, proxied through the Studio (keeps the engine key server-side).
export const contentPath = (id: string) => `/api/ambient/files/${id}/content`;

// Forwards the browser's multipart body to the engine as a stream — never
// parsed or held in memory here, so video size isn't bounded by the Studio.
// `contentType` must be the original header (it carries the multipart boundary).
export async function uploadFileStream(
  body: ReadableStream<Uint8Array>,
  contentType: string,
  signal?: AbortSignal
): Promise<EngineFile> {
  const res = await fetch(`${ENGINE_URL}/v1/files`, {
    method: "POST",
    headers: headers(undefined, { "content-type": contentType }),
    body,
    // Required by Node's fetch for a streamed request body.
    duplex: "half",
    signal,
  } as RequestInit & { duplex: "half" });
  if (!res.ok) {
    const text = await res.text();
    throw new EngineError(
      res.status,
      `upload -> ${res.status}: ${text.slice(0, 200)}`,
      text
    );
  }
  return res.json();
}

// Import a video from a YouTube URL (the engine downloads + prepares it). Returns
// the file metadata (content-addressed, so re-importing the same URL is a no-op).
// `collectionId` files a new import into that collection (default: "default").
export const importYouTube = (
  url: string,
  collectionId?: string
): Promise<EngineFile> =>
  json("POST", "/files/import", {
    source_type: "youtube",
    url,
    ...(collectionId ? { collection_id: collectionId } : {}),
  });

// ---- video index -------------------------------------------------------------
// Collections, imports, search and moments (docs/video-index-api.md).

const qs = (params: object = {}) => {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) {
    if (v !== undefined && v !== null && v !== "") {
      q.set(k, String(v));
    }
  }
  const s = q.toString();
  return s ? `?${s}` : "";
};
const seg = encodeURIComponent;

export const getIndexCapabilities = (): Promise<IndexCapabilities> =>
  json("GET", "/index/capabilities");

export const listCollections = (): Promise<{ data: Collection[] }> =>
  json("GET", "/collections");
export const getCollection = (id: string): Promise<Collection> =>
  json("GET", `/collections/${seg(id)}`);
// The same two, as someone who is not signed in sees them: public collections
// only (a private one is a 404). For page titles, share images and the sitemap.
export const listPublicCollections = (): Promise<{ data: Collection[] }> =>
  json("GET", "/collections", undefined, "public");
export const getPublicCollection = (id: string): Promise<Collection> =>
  json("GET", `/collections/${seg(id)}`, undefined, "public");
export const createCollection = (
  body: { name: string; index?: IndexRecipe } & CollectionDetails
): Promise<Collection> => json("POST", "/collections", body);
// Changing a pinned recipe key (segmenter, embedding model, …) on a collection
// with videos needs `reindex: true`; the engine answers 409 otherwise.
export const updateCollection = (
  id: string,
  body: {
    name?: string;
    index?: IndexRecipe;
    reindex?: boolean;
  } & CollectionDetails
): Promise<Collection> => json("PATCH", `/collections/${seg(id)}`, body);
export const reindexCollection = (
  id: string,
  fileIds?: string[]
): Promise<{ queued: number }> =>
  json("POST", `/collections/${seg(id)}/reindex`, fileIds ? { file_ids: fileIds } : {});
export const listCollectionVideos = (
  id: string,
  query: CollectionVideosQuery = {}
): Promise<CollectionVideosPage> =>
  json("GET", `/collections/${seg(id)}/videos${qs(query)}`);

export const listImports = (): Promise<{ data: ImportRecord[] }> =>
  json("GET", "/imports");
export const getImport = (id: string): Promise<ImportRecord> =>
  json("GET", `/imports/${seg(id)}`);
export const createImport = (body: ImportRequest): Promise<ImportRecord> =>
  json("POST", "/imports", body);
export const cancelImport = (id: string): Promise<ImportRecord> =>
  json("POST", `/imports/${seg(id)}/cancel`);
// What an import would list and cost; saves nothing.
export const estimateImport = (
  body: EstimateRequest
): Promise<ImportPreview> => json("POST", "/imports/estimate", body);

export const searchMoments = (body: SearchRequest): Promise<SearchResponse> =>
  json("POST", "/search", body);
export const getMoment = (id: string): Promise<MomentDetail> =>
  json("GET", `/moments${qs({ id })}`);
export const getFileSegments = (
  fileId: string,
  query: { level?: number; start?: number; end?: number } = {}
): Promise<{ data: IndexedSegment[] }> =>
  json("GET", `/files/${seg(fileId)}/segments${qs(query)}`);
export const getFileTranscript = (
  fileId: string,
  query: { start?: number; end?: number } = {}
): Promise<TranscriptResponse> =>
  json("GET", `/files/${seg(fileId)}/transcript${qs(query)}`);

// Raw passthrough for the Studio's /api/ambient/index proxy: the engine's status
// and JSON body go back to the browser unchanged (409s carry details the UI shows).
export function engineFetch(
  method: string,
  pathAndQuery: string,
  body?: string,
  scope?: EngineScope,
  // Who is asking, for the engine's usage log (signed-out visitors: leave out).
  actorId?: string,
  // Which front end the call came through, for the same log.
  source: "studio" | "mcp" = "studio"
): Promise<Response> {
  return fetch(`${ENGINE_URL}/v1${pathAndQuery}`, {
    method,
    headers: headers(scope, {
      ...(body ? { "content-type": "application/json" } : {}),
      "x-ambient-source": source,
      ...(actorId ? { "x-ambient-user": actorId } : {}),
    }),
    body,
    cache: "no-store",
  });
}

// ---- sessions --------------------------------------------------------------
export const listSessions = (): Promise<{ data: EngineSession[] }> => json("GET", "/sessions");
export const getSession = (id: string): Promise<EngineSession> => json("GET", `/sessions/${id}`);

// The video an engine session is bound to (set at session creation).
export async function getSessionVideoId(sessionId: string): Promise<string | null> {
  const s = await getSession(sessionId);
  const videoId = s.metadata?.video_id;
  return typeof videoId === "string" && videoId ? videoId : null;
}

// Create an engine agent from a Studio agent definition (model + system +
// toolset track). Lets the Studio drive the engine like the demo UI did instead
// of falling back to the default seeded agent. The LLM endpoint stays engine-
// global (runner reads settings.llm_base_url), so only model/system/tools vary.
const MODE_TOOLS: Record<"agent" | "fast", { type: string }[]> = {
  agent: [{ type: "video_agent_20260825" }],
  fast: [{ type: "video_fast_20260825" }],
};

// Stable ids of the engine's built-in default agents (one per mode). The Vanilla
// Studio definition binds to these instead of creating a custom agent.
export const DEFAULT_AGENT_IDS: Record<"agent" | "fast", string> = {
  agent: "ambient_v1",
  fast: "ambient_fast",
};

export function createAgent(cfg: {
  model: string;
  system?: string;
  baseUrl?: string;
  apiKey?: string;
  mode: "agent" | "fast";
  name?: string;
}): Promise<{ id: string }> {
  return json("POST", "/agents", {
    name: cfg.name || `Studio Agent (${cfg.mode})`,
    model: cfg.model,
    system: cfg.system || undefined,
    // Per-agent LLM endpoint override; engine falls back to global when unset.
    base_url: cfg.baseUrl || undefined,
    api_key: cfg.apiKey || undefined,
    tools: MODE_TOOLS[cfg.mode],
  });
}

// A session covers one video (a string, the original form), a collection, or a
// set of videos. Multi-video scopes go as Managed Agents `resources`.
export function createSession(
  scope: string | SessionScope,
  mode: "agent" | "fast" = "agent",
  agentId?: string,
  engineScope?: EngineScope,
  // Whose session this is. The engine answers one question at a time for a
  // user it is told about (MAX_RUNS_PER_USER); leave it out for no such limit.
  userId?: string,
  // Who is asking, for the engine's usage log. Unlike userId it limits nothing.
  actorId?: string,
  source: "studio" | "mcp" = "studio",
  // The user's relay (its id is their user id), so the session's model calls
  // run on their own key through it (lib/mcp/relay.ts), on `model` if given
  // (else the engine's default). Leave out for the server's key.
  relay?: { id: string; model?: string }
): Promise<EngineSession> {
  const s: SessionScope =
    typeof scope === "string" ? { kind: "video", videoId: scope } : scope;
  const body: Record<string, unknown> =
    s.kind === "video"
      ? { metadata: { video_id: s.videoId, mode } }
      : s.kind === "collection"
        ? {
            metadata: { collection_id: s.collectionId, mode },
            resources: [{ type: "collection", collection_id: s.collectionId }],
          }
        : {
            metadata: { mode },
            resources: s.videoIds.map((id) => ({ type: "file", file_id: id })),
          };
  // Engine defaults the agent + environment when omitted; pass `agent` only for
  // a custom Studio definition.
  if (agentId) body.agent = agentId;
  body.metadata = {
    ...(body.metadata as object),
    source,
    ...(userId ? { user_id: userId } : {}),
    ...(actorId ? { actor_id: actorId } : {}),
    ...(relay ? { relay_id: relay.id } : {}),
    ...(relay?.model ? { model: relay.model } : {}),
  };
  return json("POST", "/sessions", body, engineScope);
}

// `seq` is the persisted user.message event's position in the session log — the
// start of the run that answers it. Opening a stream at `after_seq = seq - 1`
// replays exactly that run.
export function sendUserMessage(
  sessionId: string,
  text: string,
  scope?: EngineScope
): Promise<{ event_id: string; seq: number; accepted_at: string }> {
  return json(
    "POST",
    `/sessions/${sessionId}/events`,
    { events: [{ type: "user.message", content: text }] },
    scope
  );
}

// Mapped Managed-Agents events for a session, paged by `after_seq`. Used to
// rehydrate past-session history (the live path streams via openEventStream).
// Each event carries its raw `seq`.
export function listEvents(
  sessionId: string,
  afterSeq = 0,
  scope?: EngineScope
): Promise<{ data: any[]; last_seq?: number; has_more?: boolean }> {
  return json("GET", `/sessions/${sessionId}/events?after_seq=${afterSeq}`, undefined, scope);
}

// Raw SSE stream for one run. Returns the fetch Response so the caller can read
// `response.body` as an event stream.
//   afterSeq    — replay from just after this seq (pass the run's user.message
//                 seq - 1 to get exactly that run). Without it the engine picks
//                 its *latest* run, which can be a different one than intended.
//   lastEventId — resume after a dropped connection: the engine replays events
//                 after that seq and keeps tailing, so a broken engine↔server
//                 connection is stitched back together mid-run.
// The engine closes the stream at the run's run.completed.
export async function openEventStream(
  sessionId: string,
  signal?: AbortSignal,
  lastEventId?: string,
  afterSeq?: number,
  scope?: EngineScope
): Promise<Response> {
  const query = afterSeq && afterSeq > 0 ? `?after_seq=${afterSeq}` : "";
  const res = await fetch(`${ENGINE_URL}/v1/sessions/${sessionId}/events/stream${query}`, {
    headers: headers(scope, {
      accept: "text/event-stream",
      ...(lastEventId ? { "last-event-id": lastEventId } : {}),
    }),
    signal,
    cache: "no-store",
  });
  if (!res.ok || !res.body) {
    throw new Error(`engine stream -> ${res.status}`);
  }
  return res;
}

// Where the browser can fetch a video's bytes itself: an object-storage URL
// (public, or signed and expiring). url is null when the engine only has the
// video on its own disk; proxyContent serves those.
export type MediaUrl = {
  url: string | null;
  kind: "public" | "signed" | "content";
  expires_at: string | null;
};
export const getFileUrl = (id: string, scope?: EngineScope): Promise<MediaUrl> =>
  json("GET", `/files/${seg(id)}/url`, undefined, scope);

// Server-side proxy for video bytes with Range passthrough (used by the
// /api/ambient/files/[id]/content route so <video> never sees the engine key).
export async function proxyContent(
  id: string,
  range: string | null,
  scope?: EngineScope
): Promise<Response> {
  return fetch(`${ENGINE_URL}/v1/files/${id}/content`, {
    headers: headers(scope, range ? { range } : {}),
    cache: "no-store",
  });
}

// One of a collection's tables as a Parquet file, with Range passthrough (the
// Tables tab reads these from the browser).
export function proxyTableFile(
  collectionId: string,
  file: string,
  range: string | null,
  scope?: EngineScope
): Promise<Response> {
  return fetch(
    `${ENGINE_URL}/v1/collections/${seg(collectionId)}/tables/files/${seg(file)}`,
    {
      headers: headers(scope, range ? { range } : {}),
      cache: "no-store",
    }
  );
}

// A video's still image (its poster, or the frame at `t` seconds). The engine
// answers with the image, or a redirect to object storage that is passed on.
export function proxyThumbnail(
  id: string,
  t: string | null,
  scope?: EngineScope
): Promise<Response> {
  const query = t ? `?t=${encodeURIComponent(t)}` : "";
  return fetch(`${ENGINE_URL}/v1/files/${seg(id)}/thumbnail${query}`, {
    headers: headers(scope),
    cache: "no-store",
    redirect: "manual",
  });
}

// ---- SSE parsing -----------------------------------------------------------
// Yields {event, data, id} frames from a Managed-Agents SSE body. Each frame is
// a named event (`event: <type>`), a JSON `data:`, and an `id:` (the engine seq)
// used to resume via Last-Event-ID after a dropped connection.
export async function* parseSSE(
  body: ReadableStream<Uint8Array>
): AsyncGenerator<{ event: string; data: any; id?: string }> {
  const reader = body.getReader();
  const decoder = new TextDecoder();
  let buf = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buf += decoder.decode(value, { stream: true });
    // sse_starlette delimits frames with CRLF ("\r\n\r\n"); normalize to "\n"
    // so the "\n\n" split below works regardless of the server's separator.
    // (Without this the split never matches and the stream yields 0 events —
    // this was the Studio's "nothing streams" bug. demo/web does the same.)
    buf = buf.replace(/\r\n?/g, "\n");
    let idx: number;
    // SSE frames are separated by a blank line.
    while ((idx = buf.indexOf("\n\n")) !== -1) {
      const raw = buf.slice(0, idx);
      buf = buf.slice(idx + 2);
      let event = "message";
      let id: string | undefined;
      const dataLines: string[] = [];
      for (const line of raw.split("\n")) {
        if (line.startsWith("event:")) event = line.slice(6).trim();
        else if (line.startsWith("id:")) id = line.slice(3).trim();
        else if (line.startsWith("data:")) dataLines.push(line.slice(5).trim());
      }
      if (!dataLines.length) continue;
      const payload = dataLines.join("\n");
      if (payload === "[DONE]") return;
      try {
        yield { event, data: JSON.parse(payload), id };
      } catch {
        /* skip non-JSON keepalives */
      }
    }
  }
}

// One tool call made over MCP, for the engine's usage log (best-effort).
export async function logToolCall(row: {
  arguments?: unknown;
  latency_ms?: number;
  result?: unknown;
  session_id?: string | null;
  status: string;
  token_id?: string;
  tool: string;
  user_id?: string;
}): Promise<void> {
  try {
    await json("POST", "/admin/usage_events", { ...row, source: "mcp" });
  } catch {
    // A lost log row must not fail the call it describes.
  }
}

// The usage log for one MCP session, in the order the calls were made.
export const listToolCalls = (
  sessionId: string
): Promise<{ data: Record<string, unknown>[] }> =>
  json("GET", `/admin/usage_events${qs({ session_id: sessionId, source: "mcp" })}`);
