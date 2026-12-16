// The Model Context Protocol over HTTP ("streamable HTTP"), as much of it as a
// server with tools and nothing else needs: every request is one POST and gets
// one JSON answer. No server-sent stream, no state between requests.
//
// This file is the message handling only; who is calling, limits and logging
// are in lib/mcp/server.ts.

import { JOB_MANUAL, JOB_TOOLS } from "./jobs";
import { MANUAL, TOOLS } from "./tools";

export const PROTOCOL_VERSIONS = ["2025-06-18", "2025-03-26", "2024-11-05"];
export const SERVER_INFO = { name: "ambient", version: "1.0.0" };

export type Content =
  | { text: string; type: "text" }
  | { data: string; mimeType: string; type: "image" };

export type ToolResult = { content: Content[]; isError?: boolean };

type Id = string | number | null;
export type RpcResponse =
  | { id: Id; jsonrpc: "2.0"; result: unknown }
  | {
      error: { code: number; data?: unknown; message: string };
      id: Id;
      jsonrpc: "2.0";
    };

export const rpcError = (
  id: Id,
  code: number,
  message: string,
  data?: unknown
): RpcResponse => ({
  error: { code, message, ...(data === undefined ? {} : { data }) },
  id,
  jsonrpc: "2.0",
});

export type Handlers = {
  callTool: (
    name: string,
    args: Record<string, unknown>
  ) => Promise<ToolResult>;
  // Admins also get the job tools, which spend money on the server's account.
  admin?: boolean;
};

const READ_ONLY = { openWorldHint: false, readOnlyHint: true };
// Job tools start and stop work and write annotation layers.
const WRITES = {
  destructiveHint: false,
  openWorldHint: false,
  readOnlyHint: false,
};

function listed(admin: boolean) {
  return [
    ...TOOLS.map((t) => ({
      annotations: READ_ONLY,
      description: t.description,
      inputSchema: t.inputSchema,
      name: t.name,
    })),
    ...(admin
      ? JOB_TOOLS.map((t) => ({
          annotations: t.readOnly ? READ_ONLY : WRITES,
          description: t.description,
          inputSchema: t.inputSchema,
          name: t.name,
        }))
      : []),
  ];
}

const isObject = (v: unknown): v is Record<string, unknown> =>
  typeof v === "object" && v !== null && !Array.isArray(v);

// Answer one JSON-RPC message. Returns null for a notification or a response,
// which get no answer.
export async function handleMessage(
  message: unknown,
  handlers: Handlers
): Promise<RpcResponse | null> {
  if (!isObject(message) || message.jsonrpc !== "2.0") {
    return rpcError(null, -32_600, "Not a JSON-RPC 2.0 message.");
  }
  const { method, params } = message;
  const hasId =
    typeof message.id === "string" || typeof message.id === "number";
  if (typeof method !== "string") {
    // A response to something we never asked: nothing to say.
    return hasId || message.id === undefined
      ? null
      : rpcError(null, -32_600, "A request needs a method.");
  }
  if (!hasId) {
    return null; // a notification, e.g. notifications/initialized
  }
  const id = message.id as string | number;
  const ok = (result: unknown): RpcResponse => ({ id, jsonrpc: "2.0", result });

  switch (method) {
    case "initialize": {
      const asked = isObject(params) ? params.protocolVersion : undefined;
      return ok({
        capabilities: { tools: { listChanged: false } },
        instructions: handlers.admin ? `${MANUAL}\n\n${JOB_MANUAL}` : MANUAL,
        protocolVersion:
          typeof asked === "string" && PROTOCOL_VERSIONS.includes(asked)
            ? asked
            : PROTOCOL_VERSIONS[0],
        serverInfo: SERVER_INFO,
      });
    }
    case "ping":
      return ok({});
    case "tools/list":
      return ok({ tools: listed(Boolean(handlers.admin)) });
    case "tools/call": {
      const name = isObject(params) ? params.name : undefined;
      const args = isObject(params) ? params.arguments : undefined;
      if (
        typeof name !== "string" ||
        !listed(Boolean(handlers.admin)).some((t) => t.name === name)
      ) {
        return rpcError(id, -32_602, `Unknown tool: ${String(name)}`);
      }
      if (args !== undefined && !isObject(args)) {
        return rpcError(id, -32_602, "arguments must be an object.");
      }
      try {
        return ok(await handlers.callTool(name, args ?? {}));
      } catch {
        return ok({
          content: [
            { text: "The tool failed unexpectedly. Try again.", type: "text" },
          ],
          isError: true,
        });
      }
    }
    // Asked for by some clients even though the capability isn't declared.
    case "resources/list":
      return ok({ resources: [] });
    case "resources/templates/list":
      return ok({ resourceTemplates: [] });
    case "prompts/list":
      return ok({ prompts: [] });
    default:
      return rpcError(id, -32_601, `Method not found: ${method}`);
  }
}

// An answer that takes minutes, sent as an event stream: something goes down
// the wire at once and then every `beatMs`, and the answer is the last event.
// Clients give up on a request that stays silent (Claude Code after a minute),
// while the model behind the tool is still working. With a `progressToken`
// from the request the beats are progress notifications, which also restart a
// client's own per-request clock; without one they are comments.
export function streamAnswer(
  work: Promise<RpcResponse | null>,
  opts: { beatMs?: number; progressToken?: number | string } = {}
): ReadableStream<Uint8Array> {
  const enc = new TextEncoder();
  let beat: ReturnType<typeof setInterval> | undefined;
  let ticks = 0;
  return new ReadableStream({
    cancel() {
      clearInterval(beat);
    },
    start(controller) {
      const send = (text: string) => {
        try {
          controller.enqueue(enc.encode(text));
        } catch {
          // The client went away: there is no one to tell.
        }
      };
      const tick = () => {
        ticks += 1;
        send(
          opts.progressToken === undefined
            ? ": working\n\n"
            : `event: message\ndata: ${JSON.stringify({
                jsonrpc: "2.0",
                method: "notifications/progress",
                params: {
                  message: "Still working",
                  progress: ticks,
                  progressToken: opts.progressToken,
                },
              })}\n\n`
        );
      };
      send(": working\n\n");
      beat = setInterval(tick, opts.beatMs ?? 15_000);
      work
        .then(
          (answer) => answer,
          () => null
        )
        .then((answer) => {
          clearInterval(beat);
          if (answer) {
            send(`event: message\ndata: ${JSON.stringify(answer)}\n\n`);
          }
          try {
            controller.close();
          } catch {
            // Already closed by the client.
          }
        });
    },
  });
}
