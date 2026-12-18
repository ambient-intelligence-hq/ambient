import { randomUUID } from "node:crypto";
import { jobsAllowed } from "@/lib/access";
import { handleMessage, rpcError, streamAnswer } from "@/lib/mcp/protocol";
import {
  authenticate,
  callTool,
  logRefusedCall,
  takeCall,
} from "@/lib/mcp/server";
import { isSlowTool } from "@/lib/mcp/tools";
import { originFor } from "@/lib/site";

// POST /api/mcp: the Model Context Protocol endpoint (streamable HTTP) for AI
// agents. Tools over the video index, read-only apart from saving a page of
// results; see lib/mcp/tools.ts.
//
//   Authorization: Bearer amb_…     a personal access token (made on /connect)
//
// Every request is one JSON-RPC message in and one answer out: JSON, or for
// the tools that run a model an event stream that ends with the answer. The session
// id handed out at `initialize` only groups a client's calls in the usage log.

export const maxDuration = 800;

const json = (body: unknown, status = 200, headers: HeadersInit = {}) =>
  new Response(JSON.stringify(body), {
    headers: { "content-type": "application/json", ...headers },
    status,
  });

const UNAUTHORIZED = () =>
  json(
    rpcError(
      null,
      -32_001,
      "Unauthorized: send a personal access token as 'Authorization: Bearer amb_…'. Make one on the Studio's Connect page."
    ),
    401,
    { "www-authenticate": 'Bearer realm="ambient"' }
  );

const SESSION_ID = /^[A-Za-z0-9_.-]{1,80}$/;

export async function POST(request: Request) {
  const caller = await authenticate(request.headers);
  if (!caller) {
    return UNAUTHORIZED();
  }
  let message: unknown;
  try {
    message = await request.json();
  } catch {
    return json(rpcError(null, -32_700, "The body is not JSON."), 400);
  }
  if (Array.isArray(message)) {
    return json(
      rpcError(null, -32_600, "Send one message per request, not a batch."),
      400
    );
  }
  const m = (message ?? {}) as {
    method?: unknown;
    params?: { _meta?: { progressToken?: unknown }; name?: unknown };
  };
  const given = request.headers.get("mcp-session-id") ?? "";
  let sessionId: string | null = SESSION_ID.test(given) ? given : null;
  const headers: Record<string, string> = {};
  if (m.method === "initialize") {
    sessionId = `mcp_${randomUUID().replaceAll("-", "")}`;
    headers["mcp-session-id"] = sessionId;
  }

  // The per-token limits count tool calls, and refuse before anything runs.
  // The refusal is a tool error, not an HTTP 429: MCP clients drop the whole
  // connection on a 429, and the agent would never read when to come back.
  if (m.method === "tools/call") {
    const refused = await takeCall(caller.tokenId);
    if (refused) {
      logRefusedCall(caller, sessionId, String(m.params?.name ?? "unknown"));
      const id = (message as { id?: string | number }).id ?? null;
      return json(
        {
          id,
          jsonrpc: "2.0",
          result: {
            content: [{ text: refused.message, type: "text" }],
            isError: true,
          },
        },
        200,
        { ...headers, "retry-after": String(refused.retryAfter) }
      );
    }
  }

  const work = handleMessage(message, {
    // Job tools and their guide: only where jobs are allowed (lib/access.ts).
    admin: jobsAllowed(caller.role),
    callTool: (name, args) =>
      callTool(caller, sessionId, name, args, originFor(request.headers)),
  });
  // A tool that runs a model answers as an event stream when the client takes
  // one (every MCP client over HTTP must), so the wait is not silent.
  if (
    m.method === "tools/call" &&
    isSlowTool(m.params?.name) &&
    (request.headers.get("accept") ?? "").includes("text/event-stream")
  ) {
    const token = m.params?._meta?.progressToken;
    return new Response(
      streamAnswer(work, {
        progressToken:
          typeof token === "string" || typeof token === "number"
            ? token
            : undefined,
      }),
      {
        headers: {
          ...headers,
          "cache-control": "no-cache, no-transform",
          "content-type": "text/event-stream",
          "x-accel-buffering": "no",
        },
      }
    );
  }
  const answer = await work;
  if (answer === null) {
    return new Response(null, { headers, status: 202 });
  }
  return json(answer, 200, headers);
}

// No server-to-client stream is offered, and there is no session to end.
export function GET() {
  return new Response(null, { headers: { allow: "POST" }, status: 405 });
}

export function DELETE() {
  return new Response(null, { headers: { allow: "POST" }, status: 405 });
}
