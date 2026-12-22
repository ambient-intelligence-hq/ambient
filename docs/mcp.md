# Connect your agent (MCP)

The Studio serves the video index to AI agents over the
[Model Context Protocol](https://modelcontextprotocol.io). Claude Code, Cursor
and any other MCP client can search the public collections, read transcripts,
look at frames and ask the Ambient agent questions. Agents can read, and save a page of
the moments they found for a person to open; they cannot add, change or delete
videos or collections.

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

## Or: the plugin, for Claude Code and Codex

The same program is also a plugin. It adds two skills that load when a task
needs them: **explore-videos** (find, check and cite moments) and
**annotate-dataset** (the manifest workflow). In Claude Code it also installs
the tools and asks before a full annotation run or a large budget:

```bash
/plugin install ambient --marketplace ambient-intelligence-hq/ambient
```

Codex installs the skills (`codex plugin marketplace add ambient-intelligence-hq/ambient`,
then `codex plugin add ambient@ambient`); add the tools in its `config.toml`
as [packages/mcp/README.md](../packages/mcp/README.md) shows.

The server's own instructions are kept short so no client cuts them off; the
full annotation guide is `read_docs("workflow")`.

## Or: the local program, with model calls on your own key

`@ambientintelligence/mcp` (in `packages/mcp`) is a small program your agent starts
instead of calling the URL. It forwards the same tools, and it also runs a
**relay**: model calls Ambient makes for you (video questions, agent steps in
jobs) come to it, and it makes them with your own model key and sends the
answers back. The key stays on your computer and goes only to your provider.

```bash
claude mcp add ambient -- npx -y @ambientintelligence/mcp \
  --url https://<your-studio> --token <YOUR_TOKEN>
```

With no key, the tools work as with the URL. To connect one, run
`npx @ambientintelligence/mcp login` (OpenRouter sign-in in your browser), set
`AMBIENT_PROVIDER_KEY`, or let your agent call the `connect_model_key` tool.
While the program runs with a key:

- `analyze_video` and `inspect_moment` run on your key, on the first model in
  `--models` if you give that setting (it must take images or video), else on
  the engine's default model. If the engine cannot run the question on a relay
  (that model takes no images or video, say), it runs as it would without one.
- Job tools (admins only) that call models, `try_step` and `run_manifest`,
  run on your key when the program is connected as you call them, and say so
  in their answer; name models as your provider does (`list_models` says
  which provider). If the program stops after that, `try_step` fails and a run
  waits (paused, `needs_relay`) until it is back: neither falls back to the
  server's key. With the program not running, they run on the server's key.

It refuses any call that is not a chat completion, a model outside `--models`,
calls once `--spend-cap` is reached (today's spend on this computer), and calls
on a key the provider has refused, until a new one is saved (it reads the saved
key before each call). A run whose relay refuses a call pauses (`relay_refused`)
until you resume it. Only one program per computer runs the relay; the others
forward tools and take over when it exits. It logs every call to
`~/.config/ambient-mcp/calls.jsonl`. All settings: `npx @ambientintelligence/mcp --help`
and [packages/mcp/README.md](../packages/mcp/README.md).

The relay needs member keys on the Studio and the engine (`MEMBER_KEY_SECRET`,
see [self-hosting](self-hosting.md)): each token reaches only its owner's relay,
through `/api/relay/{hello,next,answer,status}`.

## Tools

| Tool | What it does |
|---|---|
| `list_collections` | The collections you can search: id, name, size, licence |
| `describe_dataset` | Everything known about a collection or one video: size, how it was indexed, video lengths, metadata keys with their common values, and each annotation layer with its row count, fields, who wrote it and a sample row |
| `list_videos` | A collection's videos, a page at a time (`limit`, `offset`, `q`) |
| `search_moments` | Moments matching a description; returns moment ids `<video_id>@<start>-<end>` with captions. Optional `purpose`: the question behind the search, logged to help improve it |
| `get_transcript` | Speech for a moment, or a video and a time range |
| `get_frames` | Frames from a moment's window, labelled with their times |
| `inspect_moment` | Asks a vision model a question about one moment (runs a model) |
| `analyze_video` | Hands a question to the Ambient agent for one video or a collection (runs a model) |
| `share_results` | Saves the moments the agent picked, under groups it names, as a page in the Studio and returns its link. See [Results pages](#results-pages) |
| `read_feedback` | What people said on a page the agent made: counts for each item and comments, without names |
| `report_result` | The agent's final answer and whether it found what it needed; logged only |

There is no tool that uploads or indexes video. For everyone but admins,
`share_results` is the only tool that saves anything, and what it saves is a
list of moments.

### Annotation jobs (admins only)

An admin's token also gets tools to annotate a dataset with a manifest (a
folder that describes the annotation step by step). An agent reads the format
with `read_docs`; people can read the same in `docs/jobs.md`. Jobs spend real money (on the server's account, or on
your own key through the relay above), so these tools are
listed and callable only when the token belongs to an admin
(`STUDIO_ADMIN_GITHUB_LOGINS`). They reach the engine's `/v1/jobs` routes with
the Studio's full engine key.

| Tool | What it does |
|---|---|
| `read_docs` | The manifest reference by topic: `manifest`, `sources`, `model_steps`, `agent_steps`, `code_steps`, `runs`, `examples`. Served by the engine, with defaults taken from the code that checks manifests |
| `save_manifest` | Saves a manifest folder's files as the next version of its recipe. Problems come back with where they are, and nothing is saved. The answer lists each model step's call settings with the defaults filled in |
| `run_manifest` | Starts a run on video ids, or on a collection (optionally a random `count`), with a `budget_usd`. `kind` `trial` (default) keeps rows for review; `full` also writes the published layer. `max_attempts` is how many times it tries a video |
| `job_status` | A run's progress and spend, and each step's rows by state and cost |
| `read_job_rows` | One step's rows: `row_id`, moment id, output or error, and the model calls behind each row in short (finish reason, tokens against `max_tokens`, frames taken and sent, the checks run) |
| `read_job_call` | One model call in full, or for an agent step one session: how it ended, its usage and cost, and what the agent thought, called and got back, in order. For a model call, as it happened: the system prompt, the prompt as sent, the settings, the frame times, the answer and the thinking, the token usage, and the checks the engine ran |
| `preview_step` | What one step would send for one row of a video, without calling a model. Records nothing |
| `try_step` | Makes that one call (or runs the code step) from files that need not be saved, and returns the full record. Costs one call; records nothing |
| `list_models` | Price, per-request limits and measured facts for the models a step can use |
| `retry_job` | A new run of the same version over a run's failed videos; every failed or missing row runs once more |
| `control_job` | Pause, resume (optionally with a higher budget) or cancel a run |

A manifest step can be one model call per row, one Python function, or one
session of the video agent per row (`uses: agent`). Agent rows are read with
the same tools: `read_job_rows` gives each row's answer with its session in
short, and `read_job_call` the session in full. A run needs a price for every
model it uses; prices are set on the engine by its operator (`MODEL_PRICES`),
and a run on an unpriced model is refused with that said.

Where an agent needs something to do its work, the instructions and the tool
descriptions name the tool that has it, never a file: the server's
instructions give the order of work, `save_manifest` says to call `read_docs`
first, and each manifest problem names the `read_docs` topic that covers it.

The tools report what happened and leave the reading to the agent: a failed
row comes with the facts of its call, not with a cause. The settings an agent
can change in response (`max_tokens`, `thinking`, `temperature`, `params`,
`system`, `repair`, `frames`, `max_rows`, the model) are per step in the
manifest. `try_step` is a model call outside any run's budget; the engine's
daily spend cap still counts it.

`MCP_JOB_MAX_BUDGET_USD` (default 5) is the most one run may be given. Each
run also stops at its own budget, and the engine's daily spend cap applies to
every model call. Saving a manifest logs the file names, not the files.

To review rows with a person, show them on a results page whose items call
`ambient.feedback(row_id, ...)`: `read_feedback` then reports the rows by
`row_id`. The server's instructions for an admin's token say what each tool
returns and what the engine does by itself (reuse of rows, which failures a
run tries again, frame thinning).

`inspect_moment` and `analyze_video` count against the same question quotas as
the Studio (`QUOTA_*`), and `search_moments` against the search quota.

`inspect_moment`, `analyze_video` and `try_step` can take minutes. Their answer comes back
as an event stream (`text/event-stream`) that sends a keep-alive every 15
seconds, or a progress notification when the request carried a
`progressToken`, and ends with the answer; clients that drop a silent request
after a minute stay connected. The engine answers one question per person at a
time, so a second call made meanwhile waits its turn (up to five minutes)
instead of failing.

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
| `MCP_RESULT_PAGES_PER_USER` | 100 | Results pages one person's agents may keep |
| `MCP_JOB_MAX_BUDGET_USD` | 5 | Most one job run started over MCP may spend (admins only) |
| `MCP_ADMIN_SEES_PRIVATE` | unset | `1` lets an admin's token see private collections. Unset: every token sees public collections only |

An agent that goes over a limit gets a tool error that says what the limit is
and when to try again (for example "Try again in 14 minutes. Do not retry before
then."), with a `Retry-After` header. It is a tool error and not an HTTP 429
because MCP clients drop the connection on a 429 and the agent never sees why.

## Results pages

`share_results` lets an agent show a person what it found. The agent sends a
title, an optional summary, and groups it names itself; each group holds moment
ids, each with an optional note:

```json
{
  "title": "Gripper failures in the kitchen set",
  "summary": "Two kinds stand out; drops are more common than misses.",
  "groups": [
    { "name": "Dropped object", "note": "The gripper opens early.",
      "moments": [{ "moment_id": "vid_a@42-58", "note": "Lets go mid-lift." }] },
    { "name": "Missed grasp", "moments": ["vid_a@75-87"] }
  ]
}
```

The answer is a link, `<studio>/r/<id>`, and a `page_id`. The page shows each
group with its moments as still images that play in place on click, the
agent's notes, the index's caption for each moment, and the licence and credit
of the collections they come from. Calling the tool again with `page_id`
replaces that page, so the link stays the same while the agent refines it.

- A page holds at most 20 groups and 200 moments.
- Only moments in public collections can be saved, whatever the token may see;
  if one is not, nothing is saved and the agent is told which.
- The person whose agent saved a page chooses who can open it, on the page
  itself, from a menu at the top right: only them, signed-in people who have the link, or anyone who has the
  link. A new page starts as only them. The agent cannot change this, and
  replacing a page keeps its setting. Pages saved before this setting existed
  stay open to anyone with the link.
- The link stays the same whatever the setting. The id is random, and the
  page is not listed anywhere or offered to search engines. Opening a page
  without signing in also needs `STUDIO_PUBLIC_BROWSE=1`. The videos are
  served under the usual rules, so a moment stops playing if its collection
  is made private.
- Everything the agent wrote is shown as plain text, unless it sends its own
  page (below).

### Pages the agent lays out itself

An agent can also send `html` (its own HTML, CSS and inline JavaScript, up to
200,000 characters) and `data` (any JSON, up to 100,000 characters) with
`share_results`. The Studio then shows the agent's page in place of its own
layout, inside a frame, under the Studio's header and the note that an agent
wrote it. This is for layouts the Studio has no view for: a chart that filters
the moments, a queue to label one clip at a time, two answers side by side.

The page runs with nothing but what the Studio hands it:

- It has no address of its own on the site: no cookies, no storage, and no way
  to read the Studio page around it.
- It loads nothing from the network except still images and video of the
  page's moments. External scripts, styles, fonts, `fetch`, forms and pop-ups
  do not work, and the frame cannot be sent to another site.
- What it needs, it asks the Studio for:

| In the page | Gives |
|---|---|
| `await ambient.moments()` | The page's moments: `id`, `group`, `note`, `label`, `caption`, `start`, `end`, `thumb`, `video` |
| `await ambient.pageData()` | The `data` the agent sent |
| `await ambient.feedback(itemId, verdict, comment)` | Saves what the viewer says about an item. `verdict` is a short word the page picks (`agree`, `fail`); the viewer must be signed in |
| `await ambient.feedbackCounts()` | `{ [itemId]: { [verdict]: n } }`: how many people gave each verdict on each item |
| `await ambient.myFeedback()` | `{ [itemId]: verdict }`: what the signed-in viewer said; empty when signed out. Read both on load so saved feedback shows on a later visit |
| `<ambient-clip moment="<moment id>">` | A still of the moment that plays it as a loop on click |

The Studio's colours are there as CSS variables that follow light and dark:
`--ambient-bg`, `--ambient-text`, `--ambient-text-secondary`, `--ambient-line`,
`--ambient-panel`, `--ambient-brand`, `--ambient-good`, `--ambient-bad`.

A page shows what was saved with it. It cannot search the index while someone
is viewing it; to change what it shows, the agent calls `share_results` again
with the `page_id`. One person's feedback on an item replaces what they said
before, and deleting a page deletes its feedback. `read_feedback(page_id)`
returns the counts and comments for the agent's own pages.
- A person sees and deletes their pages on the Connect page; an admin can
  delete anyone's. Deleting a page ends its link.
- Links use `STUDIO_PUBLIC_URL` when it is set, otherwise the address the
  agent's request was sent to.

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
