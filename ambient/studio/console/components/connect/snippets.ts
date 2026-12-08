// Copy-paste configuration for the common MCP clients. `token` is the real
// token right after one is made, otherwise a placeholder.
export const TOKEN_PLACEHOLDER = "<YOUR_TOKEN>";

export type Snippet = { code: string; id: string; label: string; note: string };

export function snippets(endpoint: string, token: string): Snippet[] {
  const config = (extra: Record<string, unknown> = {}) =>
    JSON.stringify(
      {
        mcpServers: {
          ambient: {
            ...extra,
            headers: { Authorization: `Bearer ${token}` },
            url: endpoint,
          },
        },
      },
      null,
      2
    );
  return [
    {
      code: `claude mcp add --transport http ambient ${endpoint} \\\n  --header "Authorization: Bearer ${token}"`,
      id: "claude-code",
      label: "Claude Code",
      note: "Run in a terminal, then start Claude Code and ask it to list the Ambient collections.",
    },
    {
      code: config(),
      id: "cursor",
      label: "Cursor",
      note: "Put this in ~/.cursor/mcp.json (or .cursor/mcp.json in a project).",
    },
    {
      code: config({ type: "http" }),
      id: "other",
      label: "Other clients",
      note: "Any client that speaks MCP over streamable HTTP: give it the URL and the Authorization header.",
    },
    {
      code: `curl -s ${endpoint} \\\n  -H "Authorization: Bearer ${token}" \\\n  -H "content-type: application/json" \\\n  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"list_collections","arguments":{}}}'`,
      id: "curl",
      label: "curl",
      note: "A quick check from a terminal that the token works.",
    },
  ];
}
