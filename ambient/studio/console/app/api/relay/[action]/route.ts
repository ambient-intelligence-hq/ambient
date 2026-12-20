import {
  isRelayAction,
  MAX_RELAY_BODY,
  type RelayAction,
  relayAvailable,
  relayFetch,
} from "@/lib/mcp/relay";
import { authenticate } from "@/lib/mcp/server";

// The relay channel for the local MCP program (packages/mcp), with the same
// personal access token as /api/mcp:
//
//   POST /api/relay/hello    what the relay says about itself (never a key)
//   POST /api/relay/next     wait up to 25 s for a model request; 204 if none
//   POST /api/relay/answer   the provider's answer to one request
//   GET  /api/relay/status   whether the relay is connected, and what it said
//
// Each goes to the engine's /v1/relay/<user id> routes with the token owner's
// member key, so a token reaches only its owner's relay. Answers come back as
// the engine gave them.

export const maxDuration = 60;

const json = (body: unknown, status: number, headers: HeadersInit = {}) =>
  new Response(JSON.stringify(body), {
    headers: { "content-type": "application/json", ...headers },
    status,
  });

async function forward(
  request: Request,
  params: Promise<{ action: string }>,
  method: "GET" | "POST"
): Promise<Response> {
  const caller = await authenticate(request.headers);
  if (!caller) {
    return json(
      {
        error: {
          message:
            "Send a personal access token as 'Authorization: Bearer amb_…'. Make one on the Studio's Connect page.",
          type: "unauthorized",
        },
      },
      401,
      { "www-authenticate": 'Bearer realm="ambient"' }
    );
  }
  const { action } = await params;
  if (!isRelayAction(action) || (action === "status") !== (method === "GET")) {
    return json(
      { error: { message: "No such relay route.", type: "not_found" } },
      404
    );
  }
  if (!relayAvailable()) {
    return json(
      {
        error: {
          message:
            "This Studio has no member keys (MEMBER_KEY_SECRET), so it cannot keep users' relays apart and offers none.",
          type: "relay_unavailable",
        },
      },
      501
    );
  }
  let body: string | undefined;
  if (method === "POST") {
    body = await request.text();
    if (body.length > MAX_RELAY_BODY) {
      return json(
        {
          error: {
            message: `The body is over ${MAX_RELAY_BODY} bytes.`,
            type: "too_large",
          },
        },
        413
      );
    }
    body ||= "{}";
  }
  const began = Date.now();
  let res: Response;
  try {
    res = await relayFetch(caller.userId, action as RelayAction, body);
  } catch (error) {
    console.warn(
      `[relay trace] ${action}: engine unreachable after ${Date.now() - began} ms (${(error as Error)?.message})`
    );
    return json(
      { error: { message: "The engine is unreachable.", type: "unavailable" } },
      503
    );
  }
  if (res.status === 204) {
    return new Response(null, { status: 204 });
  }
  const text = await res.text();
  if (action === "next" && res.ok) {
    // The engine has taken this request off the queue for the program: if the
    // program already hung up, nobody will answer it.
    const id = /"id"\s*:\s*"(rreq_[0-9a-f]+)"/.exec(text)?.[1];
    const instance = /"instance"\s*:\s*"([^"]{1,80})"/.exec(body ?? "")?.[1];
    const what = `${id ?? "a request"} to program ${instance ?? "unknown"} after ${Date.now() - began} ms`;
    if (request.signal.aborted) {
      console.warn(`[relay trace] LOST ${what}: the program hung up first`);
    } else {
      console.info(`[relay trace] handing ${what}`);
    }
  }
  return new Response(text, {
    headers: {
      "content-type": res.headers.get("content-type") ?? "application/json",
    },
    status: res.status,
  });
}

export function GET(
  request: Request,
  { params }: { params: Promise<{ action: string }> }
) {
  return forward(request, params, "GET");
}

export function POST(
  request: Request,
  { params }: { params: Promise<{ action: string }> }
) {
  return forward(request, params, "POST");
}
