import "server-only";

import { randomBytes } from "node:crypto";
import {
  accessMode,
  isGithubLoginAllowed,
  jobsAllowed,
  type Role,
  roleFor,
} from "@/lib/access";
import {
  createSession,
  EngineError,
  type EngineScope,
  engineFetch,
  logToolCall,
  openEventStream,
  parseSSE,
  sendUserMessage,
} from "@/lib/ambient/engine";
import { isMember } from "@/lib/ambient/engine-auth";
import {
  addQuotaUse,
  countResultPages,
  createResultPage,
  findAccessToken,
  getResultPage,
  listResultFeedback,
  removeQuotaUse,
  replaceResultPage,
  touchAccessToken,
} from "@/lib/db/queries";
import { type Bucket, isLimited, quotaSubject } from "@/lib/quota";
import { takeQuota } from "@/lib/quota-server";
import { NEW_PAGE_VISIBILITY } from "@/lib/results/visibility";
import {
  type JobEngine,
  type JobRelay,
  type JobTool,
  jobToolNamed,
} from "./jobs";
import {
  framesAllowed,
  mcpLimit,
  mcpWindow,
  type Refusal,
  refusal,
} from "./limits";
import type { ToolResult } from "./protocol";
import { connectedRelay } from "./relay";
import { bearerToken, hashToken } from "./token";
import { type AskScope, type ToolEnv, toolNamed } from "./tools";

// Who a request to /api/mcp is from: the member a token belongs to.
export type McpCaller = {
  role: Role;
  scope: EngineScope;
  tokenId: string;
  userId: string;
};

// The caller for a request's access token, or null when there is no working
// token. A token stops working when it is revoked, and when its owner may no
// longer sign in (GitHub installs with an allow-list).
export async function authenticate(
  headers: Headers
): Promise<McpCaller | null> {
  const token = bearerToken(headers);
  if (!token) {
    return null;
  }
  const row = await findAccessToken(hashToken(token));
  if (!row) {
    return null;
  }
  if (
    accessMode() === "github" &&
    !(row.githubLogin && isGithubLoginAllowed(row.githubLogin))
  ) {
    return null;
  }
  const role = roleFor(row.githubLogin);
  // Note the use now and then, not on every call.
  if (!row.lastUsedAt || Date.now() - row.lastUsedAt.getTime() > 60_000) {
    touchAccessToken(row.id).catch(() => undefined);
  }
  return {
    role,
    // The token's owner, with their member key: public collections only, an
    // admin's token included (a token sits in config files and gets pasted
    // around), and their sessions are theirs. MCP_ADMIN_SEES_PRIVATE=1 lets an
    // admin's token see what the admin sees.
    scope:
      role === "admin" && process.env.MCP_ADMIN_SEES_PRIVATE === "1"
        ? undefined
        : { member: row.userId },
    tokenId: row.id,
    userId: row.userId,
  };
}

// Count one tool call against the token's per-minute and per-day limits.
export async function takeCall(tokenId: string): Promise<Refusal | null> {
  const now = new Date();
  const subject = `token:${tokenId}`;
  for (const [period, name, what] of [
    ["minute", "callsPerMinute", "calls this minute"],
    ["day", "callsPerDay", "calls today"],
  ] as const) {
    const limit = mcpLimit(name);
    if (limit === 0) {
      continue;
    }
    const window = mcpWindow(period, now);
    // biome-ignore lint/performance/noAwaitInLoops: the day is counted only if the minute allowed it
    const used = await addQuotaUse({
      bucket: `mcp_${period}`,
      expiresAt: window.resetsAt,
      subject,
      window: window.name,
    });
    if (used > limit) {
      return refusal(what, limit, window.resetsAt, now);
    }
  }
  return null;
}

const ASK_TIMEOUT_MS =
  Math.max(30, Number(process.env.MCP_ASK_TIMEOUT_SECONDS) || 600) * 1000;
const MAX_FRAME_BYTES = 2_000_000;

const textOf = (content: unknown): string =>
  Array.isArray(content)
    ? content.map((b) => (typeof b?.text === "string" ? b.text : "")).join("")
    : "";

async function engineJson(
  caller: McpCaller,
  method: "GET" | "POST",
  path: string,
  body?: unknown,
  scope: EngineScope = caller.scope
) {
  const res = await engineFetch(
    method,
    path,
    body === undefined ? undefined : JSON.stringify(body),
    scope,
    caller.userId,
    "mcp"
  );
  const raw = await res.text();
  if (!res.ok) {
    throw new EngineError(res.status, `engine ${method} ${path}`, raw);
  }
  return raw ? JSON.parse(raw) : null;
}

// How long a question waits its turn when the engine is answering another one
// for this person, or is at its limit.
const QUEUE_MS = Math.min(ASK_TIMEOUT_MS, 300_000);

// Send the question, waiting while the engine says it is busy. Agents send
// several questions at once; the engine answers one per person at a time.
async function sendWhenFree(sessionId: string, question: string, scope: EngineScope) {
  const giveUpAt = Date.now() + QUEUE_MS;
  for (;;) {
    try {
      // biome-ignore lint/performance/noAwaitInLoops: one try after another until the engine is free
      return await sendUserMessage(sessionId, question, scope);
    } catch (error) {
      const busy =
        error instanceof EngineError &&
        error.status === 429 &&
        (error.code === "run_in_progress" || error.code === "busy");
      if (!busy || Date.now() + 4000 > giveUpAt) {
        throw error;
      }
      await new Promise((r) => setTimeout(r, 4000));
    }
  }
}

// The session for one question. When the caller's relay is connected (the
// local MCP program on their machine), the session's model calls go through it
// on their own key, on the first model the relay allows if it names any. If the
// engine cannot run the session on a relay (that model takes no images or
// video, say), it runs on the server's key as it would without one.
async function createAskSession(
  caller: McpCaller,
  scope: AskScope,
  mode: "agent" | "fast"
) {
  const create = (relay?: { id: string; model?: string }) =>
    createSession(
      scope,
      mode,
      undefined,
      caller.scope,
      // Admins may have several answers in progress; everyone else one.
      caller.role === "admin" ? undefined : caller.userId,
      caller.userId,
      "mcp",
      relay
    );
  // Only a member key reaches the caller's own relay.
  const relay = isMember(caller.scope)
    ? await connectedRelay(caller.userId)
    : null;
  if (relay) {
    try {
      return await create({ id: caller.userId, model: relay.models[0] });
    } catch (error) {
      if (!(error instanceof EngineError && error.status === 400)) {
        throw error;
      }
    }
  }
  return create();
}

// Ask the Ambient agent and wait for the whole answer.
async function ask(
  caller: McpCaller,
  scope: AskScope,
  mode: "agent" | "fast",
  question: string
): Promise<{ answer: string; sessionId: string }> {
  const session = await createAskSession(caller, scope, mode);
  const { seq } = await sendWhenFree(session.id, question, caller.scope);
  const abort = AbortSignal.timeout(ASK_TIMEOUT_MS);
  let answer = "";
  let deltas = "";
  let failure = "";
  let done = false;
  let lastEventId: string | undefined;
  for (let attempt = 0; attempt < 10 && !done; attempt += 1) {
    // biome-ignore lint/performance/noAwaitInLoops: reconnects to one stream, one after another
    const resp = await openEventStream(
      session.id,
      abort,
      lastEventId,
      Math.max(0, seq - 1),
      caller.scope
    );
    if (!resp.body) {
      break;
    }
    for await (const { event, data, id } of parseSSE(resp.body)) {
      if (id) {
        lastEventId = id;
      }
      if (event === "agent.message.delta") {
        deltas += textOf(data.content);
      } else if (event === "agent.message") {
        answer = textOf(data.content) || answer;
      } else if (event === "session.error") {
        failure = String(data.error?.message ?? "the run failed");
      } else if (event === "session.status_idle") {
        done = true;
        break;
      }
    }
  }
  const text = answer || deltas;
  if (!text && failure) {
    throw new EngineError(
      400,
      failure,
      JSON.stringify({ detail: { error: { message: failure } } })
    );
  }
  return { answer: text, sessionId: session.id };
}

async function fetchImage(
  url: string
): Promise<{ data: string; mimeType: string } | null> {
  try {
    if (!/^https?:\/\//i.test(url)) {
      return null;
    }
    const res = await fetch(url, { signal: AbortSignal.timeout(15_000) });
    const mimeType = res.headers.get("content-type")?.split(";")[0] ?? "";
    if (!(res.ok && mimeType.startsWith("image/"))) {
      return null;
    }
    const bytes = Buffer.from(await res.arrayBuffer());
    return bytes.length > MAX_FRAME_BYTES
      ? null
      : { data: bytes.toString("base64"), mimeType };
  } catch {
    return null;
  }
}

// How many results pages one person may keep.
const pagesAllowed = () =>
  Math.max(1, Number(process.env.MCP_RESULT_PAGES_PER_USER) || 100);

function envFor(caller: McpCaller, origin: string): ToolEnv {
  const limited = isLimited(caller.role);
  const subject = quotaSubject(caller.userId, null);
  const free = { ok: true as const, refund: async () => undefined };
  const take = async (bucket: Bucket) => {
    if (!limited) {
      return free;
    }
    const taken = await takeQuota(bucket, subject);
    return taken.ok
      ? { ok: true as const, refund: taken.refund }
      : { message: taken.message, ok: false as const };
  };
  return {
    ask: (scope, mode, question) => ask(caller, scope, mode, question),
    engine: {
      get: (path) => engineJson(caller, "GET", path),
      post: (path, body) => engineJson(caller, "POST", path, body),
    },
    fetchImage,
    framesAllowed,
    publicGet: (path) => engineJson(caller, "GET", path, undefined, "public"),
    readFeedback: async (pageId) => {
      const page = await getResultPage(pageId);
      return page && page.userId === caller.userId
        ? await listResultFeedback(pageId)
        : null;
    },
    saveResults: async (title, content, replaceId) => {
      if (replaceId) {
        return (await replaceResultPage(replaceId, caller.userId, {
          content,
          title,
        }))
          ? { id: replaceId, ok: true, url: `${origin}/r/${replaceId}` }
          : {
              message:
                "You have no page with that page_id. Leave page_id out to make a new page.",
              ok: false,
            };
      }
      const limit = pagesAllowed();
      if ((await countResultPages(caller.userId)) >= limit) {
        return {
          message: `You already have ${limit} pages, the most one person can keep. Pass the page_id of one to replace it, or ask the person to delete some on the Studio's Connect page.`,
          ok: false,
        };
      }
      const id = randomBytes(16).toString("base64url");
      await createResultPage({
        content,
        id,
        title,
        tokenId: caller.tokenId,
        userId: caller.userId,
        visibility: NEW_PAGE_VISIBILITY,
      });
      return { id, ok: true, url: `${origin}/r/${id}` };
    },
    takeFrames: async (n) => {
      const limit = mcpLimit("framesPerDay");
      if (limit === 0) {
        return free;
      }
      const now = new Date();
      const window = mcpWindow("day", now);
      const key = {
        amount: n,
        bucket: "mcp_frames",
        subject: `token:${caller.tokenId}`,
        window: window.name,
      };
      const used = await addQuotaUse({ ...key, expiresAt: window.resetsAt });
      if (used > limit) {
        await removeQuotaUse(key);
        return {
          message: refusal("frames today", limit, window.resetsAt, now).message,
          ok: false as const,
        };
      }
      return { ok: true as const, refund: () => removeQuotaUse(key) };
    },
    takeQuestion: take,
    takeSearch: () => take("search"),
  };
}

// Run one tool for a caller and log the call. The per-token call limits are
// the route's job (they refuse the request before it gets here).
export async function callTool(
  caller: McpCaller,
  sessionId: string | null,
  name: string,
  args: Record<string, unknown>,
  origin: string
): Promise<ToolResult> {
  // The same rule as the jobs page (lib/access.ts): jobs spend on the server's
  // key, so not for an open install, where every guest is an admin.
  const jobTool = jobsAllowed(caller.role) ? jobToolNamed(name) : undefined;
  if (jobTool) {
    return await callJobTool(caller, sessionId, jobTool, args);
  }
  const tool = toolNamed(name);
  if (!tool) {
    return {
      content: [{ text: `Unknown tool: ${name}`, type: "text" }],
      isError: true,
    };
  }
  const started = Date.now();
  let status = "ok";
  let summary: Record<string, unknown> = {};
  try {
    const out = await tool.run(args, envFor(caller, origin));
    ({ summary } = out);
    status = out.isError ? String(out.summary.error ?? "error") : "ok";
    return { content: out.content, isError: out.isError };
  } catch (error) {
    status = "failed";
    throw error;
  } finally {
    // Not awaited: the answer does not wait for the log.
    logToolCall({
      arguments: args,
      latency_ms: Date.now() - started,
      result: summary,
      session_id: sessionId,
      status,
      token_id: caller.tokenId,
      tool: name,
      user_id: caller.userId,
    }).catch(() => undefined);
  }
}

// The engine with the full key, whatever the caller's scope: job routes are
// closed to the public scope. Only callJobTool uses it, for admins. (Not
// engineJson with scope undefined: an undefined argument takes its default,
// the caller's scope.)
async function jobJson(
  caller: McpCaller,
  method: "GET" | "POST",
  path: string,
  body?: unknown
) {
  const began = Date.now();
  let res: Response;
  try {
    res = await engineFetch(
      method,
      path,
      body === undefined ? undefined : JSON.stringify(body),
      undefined,
      caller.userId,
      "mcp"
    );
  } catch (error) {
    // Studio could not reach the engine at all: say so, with the cause.
    const e = new EngineError(0, `engine ${method} ${path}`);
    e.code = "engine_unreachable";
    const cause = (error as { cause?: { code?: string; message?: string } })
      ?.cause;
    e.engineMessage = `Studio could not reach the engine after ${Math.round((Date.now() - began) / 1000)} s (${cause?.code ?? cause?.message ?? (error as Error)?.message ?? "no answer"}).`;
    throw e;
  }
  const raw = await res.text();
  if (!res.ok) {
    throw new EngineError(res.status, `engine ${method} ${path}`, raw);
  }
  return raw ? JSON.parse(raw) : null;
}

// A job tool, for an admin: the engine's /v1/jobs routes with the full key.
async function callJobTool(
  caller: McpCaller,
  sessionId: string | null,
  tool: JobTool,
  args: Record<string, unknown>
): Promise<ToolResult> {
  // The caller's own relay, looked up once per call and only by the tools
  // that spend: its id is their user id, never one the agent picks.
  let relay: Promise<JobRelay | null> | undefined;
  const jobs: JobEngine = {
    get: (path) => jobJson(caller, "GET", path),
    post: (path, body) => jobJson(caller, "POST", path, body ?? {}),
    relay: () => {
      relay ??= connectedRelay(caller.userId).then((r) =>
        r ? { id: caller.userId, provider: r.provider } : null
      );
      return relay;
    },
  };
  const started = Date.now();
  let status = "ok";
  let summary: Record<string, unknown> = {};
  try {
    const out = await tool.run(args, jobs);
    ({ summary } = out);
    status = out.isError ? String(out.summary.error ?? "error") : "ok";
    return { content: out.content, isError: out.isError };
  } catch (error) {
    status = "failed";
    throw error;
  } finally {
    logToolCall({
      arguments: tool.logArgs ? tool.logArgs(args) : args,
      latency_ms: Date.now() - started,
      result: summary,
      session_id: sessionId,
      status,
      token_id: caller.tokenId,
      tool: tool.name,
      user_id: caller.userId,
    }).catch(() => undefined);
  }
}

// Log a call that was refused by a limit before it ran.
export function logRefusedCall(
  caller: McpCaller,
  sessionId: string | null,
  name: string
): void {
  logToolCall({
    session_id: sessionId,
    status: "rate_limited",
    token_id: caller.tokenId,
    tool: name,
    user_id: caller.userId,
  }).catch(() => undefined);
}
