// MCP between your agent (stdio, one JSON message per line) and the Studio's
// endpoint (/api/mcp, streamable HTTP) with your token. The tools are defined
// on the Studio and pass through unchanged; this program adds one of its own,
// connect_model_key, while it has no key.

const CONNECT_TOOL = "connect_model_key";

export const connectTool = () => ({
  name: CONNECT_TOOL,
  title: "Connect a model key",
  description:
    "Connect the user's own model key on this computer, so model calls Ambient makes for them (agent steps in jobs, video questions) run on their key. " +
    "Opens OpenRouter's sign-in page in the user's browser and waits up to about two minutes for them to approve; the key is saved on this computer and is never sent to Ambient. " +
    "Call it when a tool answer says a model key is needed or a run is waiting for the user's relay, or when the user asks to connect a key. " +
    "Tell the user a browser page is opening before you call it.",
  inputSchema: { type: "object", properties: {}, additionalProperties: false },
  annotations: { openWorldHint: true },
});

export class Forwarder {
  // `local` handles this program's own tools: { has(name), list(), call(name, args) }.
  constructor(config, { fetchImpl = fetch, write, local }) {
    this.config = config;
    this.fetch = fetchImpl;
    this.write = write;
    this.local = local;
    this.sessionId = null;
    this.protocolVersion = null;
  }

  send(message) {
    this.write(`${JSON.stringify(message)}\n`);
  }

  error(id, code, message) {
    if (id !== undefined && id !== null) {
      this.send({ jsonrpc: "2.0", id, error: { code, message } });
    }
  }

  // One line from the agent.
  async handleLine(line) {
    const text = line.trim();
    if (!text) {
      return;
    }
    let message;
    try {
      message = JSON.parse(text);
    } catch {
      this.send({ jsonrpc: "2.0", id: null, error: { code: -32700, message: "Parse error" } });
      return;
    }
    if (Array.isArray(message)) {
      await Promise.all(message.map((m) => this.handle(m)));
      return;
    }
    await this.handle(message);
  }

  async handle(message) {
    if (!message || typeof message !== "object") {
      return;
    }
    // Answers to requests from the server: the Studio sends none.
    if (!("method" in message)) {
      return;
    }
    const { id, method, params } = message;
    if (method === "tools/call" && this.local.has(params?.name)) {
      try {
        const result = await this.local.call(params.name, params.arguments ?? {});
        this.send({ jsonrpc: "2.0", id, result });
      } catch (error) {
        this.send({
          jsonrpc: "2.0",
          id,
          result: { content: [{ type: "text", text: String(error.message ?? error) }], isError: true },
        });
      }
      return;
    }
    try {
      await this.post(message, (answer) => this.deliver(method, answer));
    } catch (error) {
      this.error(id, -32603, `Could not reach Ambient at ${this.config.url}: ${error.message}`);
    }
  }

  // Adds this program's tools to the Studio's list.
  deliver(method, answer) {
    if (method === "tools/list" && Array.isArray(answer?.result?.tools)) {
      const own = this.local.list();
      if (own.length) {
        answer = { ...answer, result: { ...answer.result, tools: [...answer.result.tools, ...own] } };
      }
    }
    if (method === "initialize" && answer?.result?.protocolVersion) {
      this.protocolVersion = answer.result.protocolVersion;
    }
    this.send(answer);
  }

  async post(message, onAnswer) {
    const headers = {
      authorization: `Bearer ${this.config.token}`,
      "content-type": "application/json",
      accept: "application/json, text/event-stream",
    };
    if (this.sessionId) {
      headers["mcp-session-id"] = this.sessionId;
    }
    if (this.protocolVersion) {
      headers["mcp-protocol-version"] = this.protocolVersion;
    }
    const res = await this.fetch(`${this.config.url}/api/mcp`, {
      method: "POST",
      headers,
      body: JSON.stringify(message),
    });
    const session = res.headers.get("mcp-session-id");
    if (session) {
      this.sessionId = session;
    }
    if (res.status === 202 || res.status === 204) {
      await res.body?.cancel?.();
      return;
    }
    const type = res.headers.get("content-type") ?? "";
    if (type.includes("text/event-stream")) {
      for await (const data of sseData(res.body)) {
        try {
          const m = JSON.parse(data);
          if ("id" in m && !("method" in m)) {
            onAnswer(m);
          } else {
            this.send(m); // progress and other notifications
          }
        } catch {
          // not a JSON message
        }
      }
      return;
    }
    const text = await res.text();
    let answer;
    try {
      answer = JSON.parse(text);
    } catch {
      throw new Error(`HTTP ${res.status}: ${text.slice(0, 200)}`);
    }
    if ("id" in message && message.id !== undefined) {
      onAnswer(answer);
    }
  }
}

// The `data` of each event in a server-sent event stream.
export async function* sseData(body) {
  const decoder = new TextDecoder();
  let buffer = "";
  let data = [];
  for await (const chunk of body) {
    buffer += decoder.decode(chunk, { stream: true });
    let nl = buffer.indexOf("\n");
    while (nl >= 0) {
      const line = buffer.slice(0, nl).replace(/\r$/, "");
      buffer = buffer.slice(nl + 1);
      if (line === "") {
        if (data.length) {
          yield data.join("\n");
          data = [];
        }
      } else if (line.startsWith("data:")) {
        data.push(line.slice(5).replace(/^ /, ""));
      }
      nl = buffer.indexOf("\n");
    }
  }
  if (data.length) {
    yield data.join("\n");
  }
}
