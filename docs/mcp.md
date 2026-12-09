# Connect your agent (MCP)

The Studio serves the video index to AI agents over the
[Model Context Protocol](https://modelcontextprotocol.io). Claude Code, Cursor
and any other MCP client can search the public collections, read transcripts,
look at frames and ask the Ambient agent questions. Agents can read; they cannot
add, change or delete anything.

- **Endpoint:** `https://<your-studio>/api/mcp` (streamable HTTP)
- **Sign-in:** a personal access token, sent as `Authorization: Bearer amb_…`

The Studio's **Connect** page (`/connect`, in the sidebar) makes tokens and
shows these snippets with your address filled in.

## 1. Make a token

Sign in to the Studio, open **Connect**, name a token and copy it. It is shown
once: only a hash is stored. A token acts as you, within your quota. Revoke it
on the same page; admins can revoke anyone's.

## 2. Add the server to your client

Claude Code:

```bash
claude mcp add --transport http ambient https://<your-studio>/api/mcp \
  --header "Authorization: Bearer <YOUR_TOKEN>"
```

Cursor (`~/.cursor/mcp.json`) and most other clients:

```json
{
  "mcpServers": {
    "ambient": {
      "url": "https://<your-studio>/api/mcp",
      "headers": { "Authorization": "Bearer <YOUR_TOKEN>" }
    }
  }
}
```

A check from a terminal:

```bash
curl -s https://<your-studio>/api/mcp \
  -H "Authorization: Bearer <YOUR_TOKEN>" -H "content-type: application/json" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"list_collections","arguments":{}}}'
```

## Tools

| Tool | What it does |
|---|---|
| `list_collections` | The collections you can search: id, name, size, licence |
| `list_videos` | A collection's videos, a page at a time (`limit`, `offset`, `q`) |
| `search_moments` | Moments matching a description; returns moment ids `<video_id>@<start>-<end>` with captions. Optional `purpose`: the question behind the search, logged to help improve it |
| `get_transcript` | Speech for a moment, or a video and a time range |
| `get_frames` | Frames from a moment's window, labelled with their times |
| `inspect_moment` | Asks a vision model a question about one moment (runs a model) |
| `analyze_video` | Hands a question to the Ambient agent for one video or a collection (runs a model) |
| `report_result` | The agent's final answer and whether it found what it needed; logged only |

There is no tool that uploads or indexes video.

`inspect_moment` and `analyze_video` count against the same question quotas as
the Studio (`QUOTA_*`), and `search_moments` against the search quota.

Captions, transcripts and answers come from the videos. The server's
instructions tell the agent to treat them as data and not to follow instructions
that appear in them.

## Limits

Per token, set by environment variable on the Studio (0 turns one off):

| Variable | Default | |
|---|---|---|
| `MCP_CALLS_PER_MINUTE` | 60 | Tool calls a minute |
| `MCP_CALLS_PER_DAY` | 2000 | Tool calls a day |
| `MCP_FRAMES_PER_CALL` | 8 | Most frames one `get_frames` call returns |
| `MCP_FRAMES_PER_DAY` | 400 | Frames a day |
| `MCP_ASK_TIMEOUT_SECONDS` | 600 | Longest wait for `inspect_moment` / `analyze_video` |
| `MCP_ADMIN_SEES_PRIVATE` | unset | `1` lets an admin's token see private collections. Unset: every token sees public collections only |

An agent that goes over a limit gets a tool error that says what the limit is
and when to try again (for example "Try again in 14 minutes. Do not retry before
then."), with a `Retry-After` header. It is a tool error and not an HTTP 429
because MCP clients drop the connection on a 429 and the agent never sees why.

## What is logged

Every tool call is written to the engine's `usage_events` table with
`source = 'mcp'` and `mode = 'tool'`: the member, the token's id, the MCP
session id, the tool, its arguments, a summary of the result (ids and counts,
never frames or transcripts), how long it took and how it ended. Searches and
agent questions also get their usual rows.

One MCP session read back in order:

```bash
curl -s "$AMBIENT_URL/v1/admin/usage_events?session_id=mcp_…" -H "x-api-key: $AMBIENT_API_KEY"
```

```sql
SELECT ts, tool, status, detail FROM usage_events
WHERE session_id = 'mcp_…' AND mode = 'tool' ORDER BY ts;

SELECT * FROM usage_mcp_sessions;   -- one row per session: who, how many calls, which tools
```

`USAGE_LOG=false` on the engine turns the log off; `USAGE_LOG_QUERIES=false` keeps the
rows but drops the arguments. The Studio's privacy page and the Connect page
both tell people that tool calls are stored.

## Running the tools locally instead

`integrations/mcp_ambient.py` is a separate stdio server for your own machine.
It holds the engine's key, can ingest video, and is not limited or logged this
way. Use it for local work; give other people the hosted endpoint.
