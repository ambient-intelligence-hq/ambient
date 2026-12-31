# Jobs

A job runs one **recipe** (a prompt, a mode and an output schema) over many
videos, a few at a time, with a spend limit. Use it to try a prompt on a fixed
sample, compare two versions of it, and then run the one you keep over a whole
collection.

- **Recipe**: a versioned spec. Saving a changed spec makes the next version;
  a version never changes.
- **Sample**: a named, fixed list of video ids, so two recipe versions are
  compared on the same videos.
- **Run**: one recipe version over a list of videos, with `concurrency` and
  `budget_usd`.

All routes need the full API key and are closed to the public scope.

## Routes

| Method | Path | Does |
|---|---|---|
| `POST` | `/v1/jobs/recipes` | Save a recipe: `{"name", "spec"}`. Returns its `version`. |
| `GET` | `/v1/jobs/recipes/{name}?version=` | One version (the latest by default). |
| `POST` | `/v1/jobs/samples` | Save a sample: `{"name"}` with `items`, or `collection_id` and optional `count`, `seed`. |
| `GET` | `/v1/jobs/samples/{name}` | The sample's videos. |
| `POST` | `/v1/jobs/runs` | Start a run (below). |
| `GET` | `/v1/jobs/runs?status=` | Recent runs. |
| `GET` | `/v1/jobs/runs/{id}` | Progress, spend, cost and time per item, failures by kind. |
| `GET` | `/v1/jobs/runs/{id}/items?state=&after=&limit=` | Each item's output, cost, attempts and error. |
| `GET` | `/v1/jobs/runs/{id}/recipe` | The recipe version the run used, from its owner's space (for an admin looking at a member's run). |
| `POST` | `/v1/jobs/runs/{id}/pause` | Stop taking new items; items in flight finish. |
| `POST` | `/v1/jobs/runs/{id}/resume` | Carry on. `{"budget_usd"}` raises the budget first. |
| `POST` | `/v1/jobs/runs/{id}/cancel` | End the run. |
| `GET` | `/v1/jobs/runs/{id}/compare/{other}` | Videos both runs finished whose outputs differ. |
| `POST` | `/v1/jobs/runs/{id}/retry` | A new run over this run's failed videos (same recipe version and kind). Takes `budget_usd`, `concurrency`. |
| `GET` | `/v1/jobs/runs/{id}/steps` | Manifest runs: each step with its rows on the run's videos by state, and their cost. |
| `GET` | `/v1/jobs/runs/{id}/rows?step=&state=&video_id=&offset=&limit=` | Manifest runs: one step's rows, each with its output or error, its moment id and the model calls behind it in short. |
| `GET` | `/v1/jobs/calls/{call_id}` | One model call as it happened: what was sent, what came back, which checks it passed. |
| `POST` | `/v1/jobs/manifests/probe` | One step of a manifest on one video, without a run: what it would send, or with `call` what comes back. Records nothing. |
| `GET` | `/v1/jobs/docs`, `/v1/jobs/docs/{topic}` | The manifest reference as text, by topic (`manifest`, `sources`, `model_steps`, `agent_steps`, `code_steps`, `runs`, `examples`). |
| `GET` | `/v1/jobs/models?model=` | Price, request limits and measured facts for models (default: the ones the LLM endpoint lists). |

### Recipe spec

```json
{
  "mode": "fast",
  "system": "You label short robot clips. Answer only from what is visible.",
  "prompt": "Did one arm hand the cube to the other?",
  "output_schema": {"type": "object", "required": ["transferred"],
                    "properties": {"transferred": {"type": "boolean"}}},
  "timeout_seconds": 180
}
```

`mode` is `fast` (one vision call per video, the default) or `agent` (the tool
loop). `model` is optional. `"executor": "fake"` makes no model call and is for
trying the queue.

### Starting a run

```json
{"recipe": "cube-transfer", "sample": "aloha20", "kind": "trial",
 "concurrency": 4, "budget_usd": 2.0}
```

Pass one of `sample`, `collection_id` (with optional `count`, `seed`) or
`items`. `version` picks a recipe version (latest by default). The list of
videos is fixed when the run starts.

## How a run behaves

- **Concurrency**: at most `concurrency` items at once, across every engine
  process. A rate-limit answer halves that for a while. With
  `MAX_CONCURRENT_RUNS` set, jobs leave `JOBS_RESERVED_RUN_SLOTS` free.
- **Budget**: required for runs that call a model. At the budget the run pauses
  (`pause_reason: "budget"`); it can overshoot by the items in flight.
- **Retries**: rate limits, timeouts and server errors are tried again with
  backoff, up to `max_attempts` (3). A missing video, or an answer that does
  not match the schema, fails that item and the run goes on.
- **Restarts**: an item whose worker stopped is taken again when its lease
  runs out. Results are stored once per run and video.
- **Reuse**: a video this recipe version already finished in an earlier run is
  copied at no cost. `"reuse": false` runs everything again.
- **Engine limits**: each item is an ordinary session, so the per-run caps, the
  daily spend cap and the pause switch apply. When the engine refuses runs the
  job pauses (`spend_cap` or `engine_paused`) and starts again by itself.
- **Prices**: a model the price list lacks is costed at $0. Starting a run on
  one is refused unless `MODEL_PRICES` or the recipe's `price`
  (`{"input_per_mtok", "output_per_mtok"}`) gives it a price.

Results stay in the job tables. Each output carries `_session` (the session
that produced it) and `_tokens`.

### Users' jobs (owners)

A request made with a **member key** acts for one user. It names the user in
`X-Ambient-Owner: <user id>` and its API key is
`HMAC-SHA256(MEMBER_KEY_SECRET, <user id>)` in hex, which Studio computes for
the signed-in user. The engine checks the key against the named user:

| Key | `X-Ambient-Owner` | The request |
|---|---|---|
| `API_KEY` | absent | an admin's, in the shared space, as before |
| `API_KEY` or `API_KEY_READ` | present | refused (403): the server's keys never act for a user |
| a member key | absent, or another user | refused (401) |
| a member key | the user it was made for | that user's, in the public scope |

So a member request can never run as an admin's: leaving the header out
fails, it does not fall back to the shared space. A leaked member key reaches
only that user's jobs and sessions. Rotating `MEMBER_KEY_SECRET` ends every
member key at once; with it unset there are no member requests at all.

- **Everything is the owner's.** Recipes, samples, runs, step rows and call
  records carry `owner` (`''` for the shared space). Names are unique per
  owner, so two users' recipes of the same name do not collide. A user sees,
  pauses, retries and compares only their own runs and reads only their own
  rows and calls; any other id answers 404. Admins see every run, each with
  its `owner`.
- **Rows are reused only within an owner.** A step reuses the rows an
  identical step already made for the same owner, never another's. Step
  hashes stay the same for everyone; the owner is part of the row's key. So a
  row a user's relay made up never reaches another user's run or an admin's,
  and a user's run pays for its own rows.
- **Public videos only.** Every video, collection and sample a user names
  (runs, samples, tries) must be in a public collection, else 404. Agent
  steps open their sessions in the public scope.
- **Their own relay.** A user's run and tries go through the relay whose id
  is the user's id (`relay_id` defaults to it; any other is refused), never
  the server's key.
- **No code steps** (403 `code_steps_not_allowed`): they run Python on the
  server, which suits the operator's own manifests only, until code steps run
  in a sandbox. Filters (`rows: <step> where ...`) are not code and work.
  Only manifests can be saved for a user.
- **No publishing.** A user's run, trial or full, writes no annotation layer;
  its rows stay with the run.

Sessions work the same way. A session created with a member key is that
user's (`owner` on the session): it covers public videos only, and its
runs are held to the per-run ceilings members have. Whose key it runs on
depends on `MEMBER_SESSIONS_NEED_RELAY`: off (the default, until members can
run a relay), on the server's key under the daily cap, unless it asks for the
user's relay (`metadata.relay_id` set to their id, as agent steps of their
jobs do); on, always on the user's own relay. Any other relay is refused. Only its owner reaches it (another user gets 404); a user's
`GET /v1/sessions` lists only their own; admins, who send no owner, see
every session. A member key is always in the public scope: it reads public
collections and their videos, searches them, runs sessions over them and
reaches that user's own `/v1/jobs` and `/v1/relay/{their id}`; nothing else
(not the admin routes, not other users' relays).

A long list of videos is checked a batch of 5000 at a time, in one query
each, not one video at a time.

### Runs on a user's own key (relay)

`"relay_id": "<id>"` on a manifest run sends its model calls through a relay
the user runs, which adds their key and calls their provider. The engine puts
each request on that relay's queue in Redis and waits for the answer; it
never sees the key. The routes, full key only and closed to the public scope:

| Route | |
|---|---|
| `POST /v1/relay/{relay_id}/hello` | What the relay calls: `provider_base_url`, `models`, `spend_cap_usd`, `spent_usd`, `client`, `version`. Other fields are dropped. |
| `POST /v1/relay/{relay_id}/next` | Waits up to `wait` seconds (25 at most) for a request: `{id, path, body}`, or 204. |
| `POST /v1/relay/{relay_id}/answer` | `{id, status, body}` as the provider answered, `{id, refused}`, or `{id, error}`. |
| `GET /v1/relay/{relay_id}` | Connected or not, last seen, requests waiting, what it reported. |

How such a run differs:

- **No relay, no run.** With none connected the run pauses
  (`pause_reason: "needs_relay"`) and starts again by itself when one
  connects. A relay counts as gone 40 s after it last asked for work or said
  hello; a call waiting on a relay that went away ends at once and its video
  waits with the run.
- **Requests are shaped for the relay's provider** (`provider_base_url`), and
  frames are fitted to that provider's limits. Answers come back whole, not
  streamed.
- **Money**: the daily spend cap does not apply and the cost is not added to
  today's spend. The run's budget counts the cost the provider reports with
  each answer, else the price list, else $0; a model the price list lacks is
  a warning, not a refusal. The pause switch still applies.
- **Refusals**: a relay may refuse a call (its own spend cap, a model it does
  not allow). The row fails as `relay_refused` with the relay's reason and is
  not tried again in that run.
- **Agent steps** open their sessions on the same relay (below). Each agent
  step's model is checked when the run starts.
- **Not yet**: runs other than manifests.

Sessions take the relay the same way: `metadata.relay_id` on
`POST /v1/sessions`, and optionally `metadata.model` for the model the user
chose (else the agent's; `metadata.model` is refused without a relay). Every
model call of the session goes through the relay: the agent loop, the final
answer and fast mode. No video description is made for it. The agent's own
`base_url` and key are not used. The model must be one the engine knows
(models file or the OpenRouter catalog) that takes images or video, so the
agent views clips itself and no tool calls a model of its own; and clips must
go as links (`INLINE_CLIPS` off). Otherwise the session is refused. Sending a
message while no relay is connected answers 503 `needs_relay`. A turn whose
relay went away ends with a `session.error` of code `needs_relay` (or
`relay_refused`). As for runs, the daily cap does not apply and the cost is
not added to today's spend; run slots and per-run caps still do.

Every session's tools and prompt now follow its own model
(`ambient.tools.tools_for`), not only `AGENT_MODEL`'s, and only the tools it
was offered run: a tool call naming any other is refused. A model the engine
knows nothing about keeps `AGENT_MODEL`'s set, as before.

`integrations/key_relay.py` is a minimal relay for development: the key from
`RELAY_PROVIDER_API_KEY`, a spend cap, an allowed-model list and a local log
of every call. It talks to these routes with the engine's key; the relay
people install talks to Studio with their own token instead.

## Settings

| Setting | Default | |
|---|---|---|
| `JOBS_WORKER` | `true` | `false` keeps the routes but runs nothing in this process. |
| `JOBS_MAX_CONCURRENCY` | 16 | Ceiling for a run's `concurrency`. |
| `JOBS_RESERVED_RUN_SLOTS` | 1 | Run slots left for people when `MAX_CONCURRENT_RUNS` is set. |
| `MODEL_PRICES` | unset | JSON prices for models the price list lacks. |

## Command line

`python -m ambient.jobs` works on the same tables directly: `recipe save`,
`sample save`, `run start`, `work`, `status`, `pause`, `resume`, `cancel`,
`compare`. A run started there is picked up by a running engine.

## Manifests

A recipe runs one prompt per video. A **manifest** describes an annotation in
several steps: each step reads rows (from the source, or
from an earlier step), runs one model call or one Python function per row, and
writes its own rows. It is a folder, meant to live in git:

```
ego-coach/
  manifest.yaml       the steps
  prompts/*.md        prompts for model steps
  schemas/*.json      JSON Schemas for each step's output
  steps/*.py          functions for code steps
```

`tests/fixtures/manifests/ego-coach` is a complete example. Three smaller ones
(a record per video, records per window, a check over an existing layer) are
in `ambient/jobs/manifest/docs.py`, which also holds this reference by topic
for agents: `GET /v1/jobs/docs/{topic}`. Its defaults come from the loader's
own constants, and the tests load and run its examples. A manifest problem
names the topic that covers it (`details.problems[].docs`).

```bash
python -m ambient.jobs manifest check path/to/manifest-folder   # no database needed
python -m ambient.jobs manifest save path/to/manifest-folder    # the next version of a recipe
python -m ambient.jobs manifest schema                          # the JSON Schema of manifest.yaml
```

`check` lists every problem with where it is (`steps.recover.read[2]: …`), or
prints the steps in the order they run, with each step's hash. Over HTTP, save
it as a recipe with `{"name": ..., "spec": {"executor": "manifest", "manifest":
{path: text, ...}}}`; a manifest with problems is refused with a 400 listing
them (`details.problems`). Then start a run as for any recipe. A run whose
manifest has model steps needs `budget_usd`, and a price for every model.

### How a manifest run works

- **A video at a time.** Each item of the run is a video. The engine takes it
  through every step in order, running up to `calls_per_video` rows of a step
  at once (8; set it in the recipe spec).
- **Rows.** The source rows are the video's annotations in `source.layer`, or
  with `source.video` one row for the whole video, or with `source.windows`
  one row per span of that many seconds. Each row keeps an id made from the
  video, the source and its times, so later steps and later runs find the
  same row.
- **Model steps** get the row's frames (from the source video on this host,
  whatever `SANDBOX_BACKEND` says) and the prompt with `{layer.field}` filled
  in; fields in `read` the prompt does not use are added after it. Frames are
  thinned evenly to what the model takes in one request (its measured image
  and size limits), and the prompt says so when they are. An answer may wrap
  its JSON in a code fence or a `<think>` block; the first JSON object counts. The answer
  must match the output schema. These are
  direct calls, not sessions: they take no run slot, but every call counts
  toward the daily spend cap and stops when the engine is paused.
- **Every call is recorded** (`job_calls`), and each row lists the calls
  behind it. A record holds what was sent (system prompt, the prompt with its
  fields filled in, the settings, the output schema, the times of the frames
  taken and of the ones sent) and what came back as it came (the provider's
  finish reason and token usage, the answer text, the thinking, the seconds
  it took), then the checks the engine ran on the answer (`json`, `schema`,
  and per row of a group call `row_present`, `row_schema`) with the checker's
  message. The engine adds no reading of its own to these. Prompts are kept
  to 60,000 characters, answers and thinking to 20,000 (`cut` and `chars` say
  when and how long). Records are deleted after `JOB_CALL_RETENTION_DAYS`
  (30; 0 keeps them); the rows and their answers stay.
- **What the engine does by itself is small, and written here.** It thins
  frames a model would refuse. It tries a video again, up to the run's
  `max_attempts` (3), only for rows that got no answer: a rate limit, a
  timeout, a server error, frames that could not be read, code that ran out
  of time. A row whose answer came and failed a check, or whose code raised,
  is recorded and left; the video then ends as `rows_rejected`. Asking a
  model again after an answer that breaks the schema happens only on steps
  with `repair: true`, and both calls are recorded. A later run, or a retry,
  runs every failed row once more whatever its kind.
- **Results** are kept per step and row (`job_step_rows`), under the step's
  hash. A later run, of this version or a new one, skips every row a step with
  the same hash already answered.
- **Failures stay with their rows.** A row whose call or code failed holds
  that row in every later step that takes rows from that step, reads it or
  depends on it, and in the steps after those: they record nothing for it
  rather than an answer made without it (a step with `group: video` holds the
  whole video). A video that still has failed rows ends as failed
  (`rows_failed` when some row got no answer after every attempt,
  `rows_rejected` when the failures are all answers or code that did not pass
  a check) and is not reused. A rate limit, the spend
  cap or a paused engine ends the video early instead, and it carries on later.
- **Trial and full runs.** A `trial` run (the default; use it on a sample)
  keeps its rows in the job tables: read them with `/runs/{id}/rows`. Only a
  `full` run publishes. A full run after a trial reuses every row the trial
  made, so it only pays for videos the trial did not cover. Manifest runs
  never reuse whole videos from earlier runs; they reuse rows.
- **Publishing.** When a video of a full run is done, the rows of a step with `publish`
  replace that video's rows in the named annotation layer, which search then
  uses. The text of each annotation is the output's `text`, `line`, `label` or
  `caption` field; the whole output is its data. Steps without `publish` are
  never searched. While any of a publishing step's rows is held by a failed
  row, the video's published layer is left as it was.

### `manifest.yaml`

| Field | |
|---|---|
| `format` | `ambient.manifest/v1` |
| `name` | Lower case, digits and `-` |
| `version`, `description` | For people; they change no results |
| `source` | Where the rows come from, exactly one of: `layer: <name>` (one row per annotation of that layer), `video: true` (one row per video), `windows: <seconds>` (one row per span of that length, 1 to 3600), `table: <SELECT>` (one row per row of a query over the collection's tables) |
| `defaults` | `frames`, `model` and the call settings below, used by every step that does not set its own |
| `environment` | What code steps run in; `ambient/python@1` (the default) |
| `steps` | Step id → step, below |

A step:

| Field | |
|---|---|
| `uses` | `model` (one model call per row), `agent` (one session of the video agent per row) or `code` |
| `rows` | Where its rows come from: `source` or a step id, with an optional filter: `check where status == not_followed` |
| `read` | Fields it gets from other layers, joined by row id: `see.line`, `source.plan` |
| `frames` | `fps`, `before` and `after` the row's time (`8s`), `max_side`, and `max`: the most frames taken from the window (64). Model steps only; code steps cannot take frames yet |
| `model`, `prompt` | Model steps: the model, and a prompt file. `{see.line}` in a prompt is filled in from `read` |
| `max_tokens` | Model steps: the most tokens the model may write, thinking included (4000) |
| `thinking` | Model steps: ask the model to think first (`true`) |
| `temperature`, `params` | Model steps: the sampling temperature, and any other request parameters, passed to the provider as they are (the provider's defaults) |
| `system` | Model steps: a file with the system prompt (the engine's default is in `ambient/jobs/manifest/spec.py`, `DEFAULT_SYSTEM`, and in every call record) |
| `repair` | Model steps: ask once more when an answer breaks the schema (`false`) |
| `max_turns`, `timeout`, `at_once` | Agent steps: the most turns of the tool loop for a row (40), the seconds a row's session may take (600), and how many rows of the step run at once per video (2) |
| `entry` | Code steps: `steps/logic.py:status` |
| `output` | A JSON Schema file (or an inline schema) every answer is checked against |
| `group`, `max_rows` | `group: video` hands a video's rows to one call, at most `max_rows` (80) at a time |
| `rows_per_call`, `limits` | Code steps: rows per call (500), `seconds` (30) and `memory_mb` (1024) per call |
| `publish` | A layer name: this step's rows become annotations people see and search. Other steps' rows stay internal |

Steps run in the order their reads require, otherwise in the order listed.

A layer row has `source.text`, `source.start`, `source.end` and every key of
the annotation's data. A `video` row has `source.start`, `source.end`,
`source.duration` and `source.filename`; a `windows` row also has
`source.index`. Reading a field these two do not have is a problem at save
time. A video whose length is not known fails with `no_duration`. A manifest
has one source and a step answers once per row, so per-window records and one
record per video are two manifests.

A `table` source takes its rows from the dataset's own fields: one `SELECT`
over the collection's tables (the ones the Tables tab and `describe_dataset`
list). It must return `video_id`; `start`, `end` and `text` place and describe
the row, and every other column is the field `source.<column>`. The engine
runs it once per video in the tables worker (read-only, no files, no network,
a few seconds, at most 20,000 rows), keeping that video's rows. Starting a run
checks it on the first video. `table: {query: ..., fill_end: true}` ends a row
that has a start and no end where the video does. Annotation layers are not
tables: read those with a `layer` source.

To see which layers a dataset has before choosing a source, `GET
/v1/collections/{id}/details` (and `/v1/files/{id}/details` for one video)
lists each layer with its row count, how its rows are placed in time, the
fields of their data and a sample row, next to the collection's description,
index settings, video lengths and metadata values.

**Filters** compare a field with a value or a list: `==`, `!=`, `<`, `<=`,
`>`, `>=`, `in [a, b]`, `not in [a, b]`, joined with `and` / `or` and
parentheses. A bare field is a field of the rows the step takes; `layer.field`
reads another layer. A field from a step that did not run on a row is absent:
`== x` and `in [...]` are then false, `!=` and `not in` true.

Saving a manifest returns, for each model step, the settings its calls will
use with the defaults filled in (`spec.steps[].call`).

### Trying a step without a run

`POST /v1/jobs/manifests/probe` takes `manifest` (the files, saved or not) or
`recipe` (+ `version`), a `video_id`, a `step`, and optionally `row_id` and
`call`. It reads the rows earlier steps have recorded for the video
(`earlier_steps` counts them; a step with nothing upstream selects nothing,
so run a trial on the video first) and answers:

- with `call` false: `request`, exactly what the step would send for the row
  (for a `group: video` step, for the rows of one call), or for a code step
  `input`, the rows it would be given. No model is called.
- with `call` true: `rows` (state, output or error) and `calls` (the full
  records). The call costs what a call costs and counts toward the daily
  spend cap.

Nothing is recorded either way, so a prompt or a setting can be tried on one
row before a run is spent on it.

### Agent steps

A step with `uses: agent` runs one session of the engine's video agent per
row: the tool loop, on the row's video, with the prompt (fields filled in as
for a model step) and the output schema. It takes `prompt`, optional `model`
(the engine's agent model otherwise; `defaults.model` is not used), optional
`system` (a file, added to the agent's own instructions), `max_turns`,
`timeout` and `at_once`. It takes no `frames`, `group` or model call
settings.

- A row costs every model request of its session, so a run needs a budget and
  a price for the agent's model. Prices are the operator's to set
  (`MODEL_PRICES`).
- Sessions go through the engine's own session routes: each takes a run slot,
  and the per-run caps, the daily spend cap and the pause switch apply. With
  no slot free the video stops with `rate_limit` and is taken again later.
- The row's call record has `request.kind: "agent"` and in `response` the
  `session_id`, how the session ended (`finish_reason`), its `usage`, the
  `model`, `model_requests`, `tool_calls`, the `answer`, and `trace`: what the
  agent did in order (thinking, each tool call with its input, each tool
  result), texts kept to 600 characters and the list to 300 entries.
- A row fails as `bad_answer` (the answer is not JSON or breaks the schema),
  `no_answer` (the session ended without one), or `server` / `timeout`, which
  are tried again within the run.
- The hash covers the prompt, `model`, `system` and `max_turns`; `timeout`
  and `at_once` change how rows are run, not what is asked.

### Code steps

```python
def status(rows: list[dict]) -> list[dict]:
    # each row: {"row_id": ..., "check.status": ..., ...} (the fields in `read`)
    # return one dict per row to keep: {"row_id": ..., <output fields>}
    # a row left out is dropped
```

The function runs in a separate Python process with no environment from the
engine (no keys, no database address) and a time limit. That suits the
operator's own manifests; code from other people will run in the E2B sandbox
instead, behind the same contract.

### Step hashes

Each step has a hash made of what it is (kind, model, prompt contents, call
settings with their defaults filled in, system prompt, output schema, frames,
filter, code) and the hashes of the steps it reads. A step's
results are kept under its hash, so a new version of a manifest reruns only the
steps whose hash changed and the steps after them. Editing `reword`'s prompt
reruns `reword` and `coach`; renaming a prompt file, or changing `version` or
`description`, reruns nothing.

## Exporting a run's rows

`POST /v1/jobs/runs/{run_id}/export` (MCP: `export_job_rows`) writes a manifest
run's rows as one Parquet file in the bucket and returns a link to it that
works for `RUN_EXPORT_LINK_TTL_S` (an hour), the file's columns, and a dataset
card to save beside it as `README.md`. Body: `steps`, the step ids to include
(default: every step).

One row per step row: `run_id`, `manifest`, `manifest_version`, `step`,
`row_id`, `video_id`, `filename`, `start_s`, `end_s`, `state`, `output` (JSON
text), `error_kind`, `error`, `cost_usd`, and where the video came from:
`source_repo`, `source_revision` (the commit indexed), `source_path`,
`source_start_s`, `source_end_s`. The videos are not in the file.

The engine sends the file nowhere. The caller downloads it and pushes it to
storage of their own, for example a Hugging Face dataset. A run's owner and an
admin can export it; each call replaces the file the last one made, and a file
holds at most `RUN_EXPORT_MAX_ROWS` rows (500,000). It needs object storage.

A collection's index is exported the same way from its details' `tables` block
(`describe_dataset`): `videos.parquet`, `segments.parquet`,
`annotations.parquet` and their card.
