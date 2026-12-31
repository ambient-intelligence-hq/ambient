"""The manifest reference, by topic, as text an agent can read over the API.

`docs/jobs.md` is the same material for people reading the repository. Here
every default comes from the constants and the schema the loader itself uses,
and every example is a manifest the tests load, so what this says and what the
engine does cannot drift apart.

Nothing here touches a database, a video or a model.
"""
from __future__ import annotations

import json
from typing import Any, Callable

from ambient.jobs.manifest import apis as A
from ambient.jobs.manifest import spec as S

# The limits of an agent session's trace (the same numbers the engine's services use).
MAX_TRACE_LEN = 300
MAX_TRACE_TEXT = 600

# --- examples ----------------------------------------------------------------
# Complete manifests, as their files. `MODEL_ID` is a placeholder.

_RECORD_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["setting", "people", "actions", "objects", "on_screen_text"],
    "properties": {
        "setting": {"type": "string"},
        "people": {"type": "integer", "minimum": 0},
        "actions": {"type": "array", "items": {"type": "string"}},
        "objects": {"type": "array", "items": {"type": "string"}},
        "on_screen_text": {"type": "array", "items": {"type": "string"}},
    },
}

EXAMPLES: dict[str, dict[str, Any]] = {
    "video-record": {
        "about": "One structured record per video. No annotation layer is needed.",
        "files": {
            "manifest.yaml": """\
format: ambient.manifest/v1
name: video-record
description: One structured record for each video.
source:
  video: true
steps:
  record:
    uses: model
    model: MODEL_ID
    rows: source
    read: [source.filename, source.duration]
    frames: {fps: 0.5, max: 48, max_side: 512}
    prompt: prompts/record.md
    output: schemas/record.json
    max_tokens: 6000
    publish: records/video
""",
            "prompts/record.md": """\
These frames are spread over the whole video ({source.filename}, {source.duration} seconds).
Fill in the record from what the frames show. Leave a list empty when nothing fits.
""",
            "schemas/record.json": json.dumps({**_RECORD_SCHEMA, "required": [*_RECORD_SCHEMA["required"], "summary"],
                                               "properties": {**_RECORD_SCHEMA["properties"],
                                                              "summary": {"type": "string"}}}, indent=2) + "\n",
        },
    },
    "window-records": {
        "about": "One record per 30 seconds of video, then a code step that keeps the ones with something in them.",
        "files": {
            "manifest.yaml": """\
format: ambient.manifest/v1
name: window-records
description: A structured record for every 30 seconds, empty ones dropped.
source:
  windows: 30
defaults:
  model: MODEL_ID
  frames: {fps: 1, max: 30, max_side: 512}
steps:
  describe:
    uses: model
    rows: source
    prompt: prompts/describe.md
    output: schemas/record.json
  keep:
    uses: code
    rows: describe
    read: [describe.setting, describe.people, describe.actions, describe.objects, describe.on_screen_text]
    entry: steps/keep.py:keep
    output: schemas/kept.json
    publish: records/windows
""",
            "prompts/describe.md": """\
These frames are one span of a longer video. Fill in the record for this span only,
from what the frames show. Leave a list empty when nothing fits.
""",
            "schemas/record.json": json.dumps(_RECORD_SCHEMA, indent=2) + "\n",
            "schemas/kept.json": json.dumps({
                "type": "object", "required": ["text", "record"],
                "properties": {"text": {"type": "string"}, "record": {"type": "object"}}}, indent=2) + "\n",
            "steps/keep.py": """\
def keep(rows: list[dict]) -> list[dict]:
    out = []
    for row in rows:
        actions = row.get("describe.actions") or []
        objects = row.get("describe.objects") or []
        if not actions and not objects:
            continue                      # a row left out is dropped
        record = {k.split(".", 1)[1]: v for k, v in row.items() if k.startswith("describe.")}
        text = f"{row.get('describe.setting', '')}: {', '.join(actions)}".strip(": ")
        out.append({"row_id": row["row_id"], "text": text, "record": record})
    return out
""",
        },
    },
    "agent-record": {
        "about": "One record per video, made by the agent: it searches and looks at the video with its own "
                 "tools over several turns, where a model step gets one set of frames and one call.",
        "files": {
            "manifest.yaml": """\
format: ambient.manifest/v1
name: agent-record
description: One structured record for each video, made by the agent.
source:
  video: true
steps:
  record:
    uses: agent
    rows: source
    read: [source.filename, source.duration]
    prompt: prompts/record.md
    output: schemas/record.json
    max_turns: 20
    timeout: 300
    publish: records/agent
""",
            "prompts/record.md": """\
Make a record of the whole video ({source.filename}, {source.duration} seconds).
Look at several parts of it before you answer. Leave a list empty when nothing fits.
""",
            "schemas/record.json": json.dumps({**_RECORD_SCHEMA, "required": [*_RECORD_SCHEMA["required"], "summary"],
                                               "properties": {**_RECORD_SCHEMA["properties"],
                                                              "summary": {"type": "string"}}}, indent=2) + "\n",
        },
    },
    "caption-certainty": {
        "about": "A decision model says how sure it is of each caption: one number from 0 to 1 per question "
                 "(`api: decisions`), and a code step turns the numbers into a verdict.",
        "files": {
            "manifest.yaml": """\
format: ambient.manifest/v1
name: caption-certainty
description: How sure is a decision model that each caption names the right object and action?
source:
  layer: captions        # a layer the dataset has
steps:
  certainty:
    uses: model
    model: google/gemini-decision-2
    api: decisions
    rows: source
    read: [source.text]
    frames: {fps: 2, before: 1s, after: 1s, max: 16}
    prompt: prompts/state.md
    questions: questions/caption.json
    output: schemas/certainty.json
  verdict:
    uses: code
    rows: certainty
    read: [certainty.object, certainty.action]
    entry: steps/verdict.py:verdict
    output:
      type: object
      required: [verdict]
      properties:
        verdict: {enum: [accepted, check, wrong]}
""",
            "prompts/state.md": """\
You check the caption given to a short span of a video against its frames.
Caption to check: "{source.text}"
""",
            "questions/caption.json": '{\n  "object": {\n    "type": "noul",\n    "instructions": "The object in the caption is the kind of thing the frames show.",\n    "criteria": {\n      "true": "The frames show that kind of object.",\n      "false": "The frames show another kind of object, or none."\n    }\n  },\n  "action": {\n    "type": "noul",\n    "instructions": "The action in the caption is what happens in the frames.",\n    "criteria": {\n      "true": "That action happens.",\n      "false": "Something else happens."\n    }\n  }\n}\n',
            "schemas/certainty.json": '{\n  "type": "object",\n  "additionalProperties": false,\n  "required": [\n    "object",\n    "action"\n  ],\n  "properties": {\n    "object": {\n      "type": "number"\n    },\n    "action": {\n      "type": "number"\n    }\n  }\n}\n',
            "steps/verdict.py": """\
def verdict(rows: list[dict]) -> list[dict]:
    out = []
    for row in rows:
        low = min(row["certainty.object"], row["certainty.action"])
        out.append({"row_id": row["row_id"],
                    "verdict": "accepted" if low >= 0.8 else "wrong" if low <= 0.2 else "check"})
    return out
""",
        },
    },
    "layer-check": {
        "about": "Rows from an annotation layer the dataset already has: check each caption against the frames.",
        "files": {
            "manifest.yaml": """\
format: ambient.manifest/v1
name: layer-check
description: Does each caption match what the frames show?
source:
  layer: captions        # a layer the dataset has
steps:
  check:
    uses: model
    model: MODEL_ID
    rows: source
    read: [source.text]
    frames: {fps: 2, before: 2s, after: 2s}
    prompt: prompts/check.md
    output:
      type: object
      required: [matches, reason]
      properties:
        matches: {type: boolean}
        reason: {type: string}
  wrong:
    uses: code
    rows: check where matches == false
    read: [source.text, check.reason]
    entry: steps/wrong.py:wrong
    output:
      type: object
      required: [text]
      properties: {text: {type: string}}
    publish: checks/wrong-captions
""",
            "prompts/check.md": """\
The caption for this moment is: {source.text}
Does it match what the frames show? Give the reason in one sentence.
""",
            "steps/wrong.py": """\
def wrong(rows: list[dict]) -> list[dict]:
    return [{"row_id": r["row_id"], "text": f"{r['source.text']} ({r['check.reason']})"} for r in rows]
""",
        },
    },
}


def _files_text(files: dict[str, str]) -> str:
    parts = []
    for path, text in files.items():
        lang = "yaml" if path.endswith(".yaml") else "json" if path.endswith(".json") else \
            "python" if path.endswith(".py") else "markdown"
        parts.append(f"`{path}`\n```{lang}\n{text.rstrip()}\n```")
    return "\n\n".join(parts)


def _table(rows: list[tuple[str, str]], head: tuple[str, str] = ("Field", "")) -> str:
    lines = [f"| {head[0]} | {head[1]} |", "|---|---|"]
    lines += [f"| `{k}` | {v} |" for k, v in rows]
    return "\n".join(lines)


def _call_rows() -> list[tuple[str, str]]:
    return [(key, prop["description"]) for key, prop in S._CALL.items()]


# --- topics ------------------------------------------------------------------

def _manifest() -> str:
    return f"""\
# The manifest format

A manifest says how to annotate videos in steps. Each step takes rows (from the
source, or from an earlier step), runs one model call, one session of the
agent or one Python function per row, and writes its own rows. It is a set of text files:

```
manifest.yaml       the steps
prompts/*.md        prompts for model steps
schemas/*.json      JSON Schemas for step outputs (a schema can also be written inline)
steps/*.py          functions for code steps
```

At most {S.MAX_FILES} files, {S.MAX_FILE_BYTES // 1024} KB each, {S.MAX_STEPS} steps.
Everything is checked when the manifest is saved, and every problem is listed
with where it is (`steps.check.read[1]`).

## `manifest.yaml`

{_table([
    ("format", f"`{S.FORMAT}` (required)"),
    ("name", "Lower case letters, digits and `-`, starting with a letter (required)"),
    ("version, description", "For people. They change no results"),
    ("source", "Where the rows come from: exactly one of `layer: <name>`, `video: true`, `windows: <seconds>`, `table: <SELECT>` (required; topic `sources`)"),
    ("defaults", "`model`, `frames` and the call settings, used by every model step that does not set its own"),
    ("environment", f"What code steps run in: `{S.DEFAULT_ENVIRONMENT}` (the default)"),
    ("steps", "Step id → step (required; ids are lower case letters, digits and `_`; `source` is taken)"),
])}

## A step

{_table([
    ("uses", "`model` (one model call per row), `agent` (one session of the agent per row) or `code` (required)"),
    ("rows", "Where its rows come from: `source` or a step id, with an optional filter: `check where matches == false` (required)"),
    ("read", "Fields it gets, joined by row id, as `<source or step>.<field>`: `source.text`, `check.reason`. A prompt can only use fields listed here"),
    ("output", "A JSON Schema file, or an inline schema. Every answer is checked against it (required)"),
    ("publish", "A layer name. On a full run this step's rows become annotations people see and search. Rows of other steps stay internal"),
    ("model, prompt, frames, group, max_rows", "Model steps (topic `model_steps`)"),
    ("api, " + ", ".join(A.EXTRA_KEYS), "Model steps whose model takes another request than a chat completion "
                                        "(topic `model_steps`)"),
    *[(k, "Model steps (topic `model_steps`)") for k in [", ".join(S._CALL)]],
    ("max_turns, timeout, at_once", "Agent steps (topic `agent_steps`)"),
    ("entry, rows_per_call, limits", "Code steps (topic `code_steps`)"),
])}

Steps run in the order their reads require, otherwise in the order listed. A
step may not read itself, and steps may not read each other in a loop.

## Filters

`rows: <source or step> where <filter>`. A filter compares a field with a value
or a list: `==`, `!=`, `<`, `<=`, `>`, `>=`, `in [a, b]`, `not in [a, b]`,
joined with `and` / `or` (`and` binds tighter) and parentheses. A value is a
bare word, a quoted string, a number, `true`, `false` or `null`. A bare field
is a field of the rows the step takes; `step.field` reads another step. A field
from a step that did not run on a row is absent: `==` and `in` are then false,
`!=` and `not in` true.

## Step hashes

Each step has a hash made of what it is (kind, source, rows and filter, read,
output schema, frames, and for model steps the model, the prompt's contents
and every call setting with its default filled in; for code steps the code)
and the hashes of the steps it reads. Results are kept under that hash, so a
changed manifest reruns only the steps whose hash changed and the steps after
them. Renaming a file, or changing `name`, `version` or `description`, reruns
nothing.
"""


def _sources() -> str:
    return f"""\
# Sources: where a manifest's rows come from

`source` takes exactly one of four forms. A manifest has one source; every
step's rows are that source's rows or a filtered part of them.

## `source: {{layer: <name>}}`

One row per annotation of that layer on the video. Use it to build on
annotations the dataset already has, or on a layer another manifest published.
A video with no annotations in the layer has no rows, and its steps do nothing.

Fields: `source.text`, `source.start`, `source.end`, and every key of the
annotation's data as `source.<key>`. What a layer holds differs per dataset;
the dataset's details list each layer with its fields and a sample row.

### The index's own layers

What the index made of each video reads as layers too, so a manifest can
review, compare or build on it. They are read-only (no step can publish
under `index/...`) and always current: they are read from the index when the
run starts, so a re-indexed video gives new rows, and new row ids.

| Layer | Rows | `source.text` | Other fields |
|---|---|---|---|
| `index/segments` | the segmenter's segments | the caption | `label`, the segmenter's own fields (for example `on_screen_text`), `transcript` when there is speech |
| `index/spans` | groups of segments | the group's summary | as above |
| `index/summary` | one, the whole video | the video's summary | as above |

For example, a review of the index's segments and captions is a layer source
and one model step that sees each segment's frames:

```
source: {{layer: index/segments}}
steps:
  review:
    uses: model
    rows: source
    read: [source.label, source.text]
    prompt: prompts/review.md      # "Does this caption describe these frames? ..."
    output: schemas/review.json    # e.g. boundary_ok, caption_ok, corrected_caption
    publish: review/segments
```

The same shape reviews any layer: a dataset's labels, or another manifest's
published results.

## `source: {{video: true}}`

One row per video, from 0 to the video's length. Needs no layer. Frames for
the row are spread evenly over the whole video.

Fields: {", ".join(f"`source.{f}`" for f in S.VIDEO_SOURCE_FIELDS)}.

## `source: {{windows: <seconds>}}`

One row per span of that many seconds, from the start of the video; the last
row ends where the video does. `30` and `30s` mean the same. Between
{S.MIN_WINDOW_SECONDS:g} and {S.MAX_WINDOW_SECONDS:g} seconds. Needs no layer.

Fields: {", ".join(f"`source.{f}`" for f in S.WINDOW_SOURCE_FIELDS)} (`index` counts from 0).

A video whose length is not known fails with `no_duration` for these two
sources.

## `source: {{table: <SELECT>}}`

One row per row of a query over the collection's tables: the dataset's own
fields (a LeRobot dataset's `episodes` and `frames`, a metadata file's
columns) and `videos`. `describe_dataset` lists the tables and their columns.
Use it when the rows you want are in the dataset and not in a layer: its
subtasks, its labelled events, its per-episode fields.

```yaml
source:
  table: |
    SELECT v.video_id, s.start_s AS start, s.end_s AS "end", s.subtask AS text, s.skill
    FROM subtasks s JOIN videos v USING (episode_index)
```

- The query is one `SELECT` (it may start with `WITH`), at most
  {S.MAX_TABLE_QUERY_CHARS} characters, with no `;` inside.
- It must return `video_id`. `start` and `end` (seconds into the video) place
  the row, and `text` is its text; a row with no `start` is about the whole
  video, one with a `start` and no `end` is a moment.
- Every other column is a field: `source.skill` above. Read them like any
  field. `source.text`, `source.start` and `source.end` are always there.
- It runs once for each video, keeping that video's rows only, so write it for
  the whole collection: the join to `videos` is what says which rows are whose.
  For that reason the query itself takes no `LIMIT` or `OFFSET` (a subquery
  may have one): to run on fewer rows, filter with `WHERE`, or run on fewer
  videos.
- At most 20,000 rows a video, and a few seconds a query.
- It sees the collection's tables only: no files, no network, no annotation
  layers (read those with a layer source).
- `table: {{query: <SELECT>, fill_end: true}}` ends a row that has a `start`
  and no `end` where the video does.

Starting a run checks the query on the run's first video, and `try_step` runs
it on the video you name, so a query that cannot run is refused before any
model is called. The videos must be in a collection that has tables.

## The video's metadata: `video.<key>`

Every row, whatever the source, carries its video's metadata as
`video.<key>`: the fields its dataset gave it, an import mapping's, or a
metadata file uploaded with it (`describe_dataset` lists the keys). Read them
like any field, in `read` and in prompts, and filter on them:

```
read: [source.text, video.task, video.factory_id]
rows: source where video.worker_id == worker_002
```

A key a video does not have reads as `(none)` in a prompt, and a filter on it
does not match that video's rows. `video` is reserved: no step can be named it.

## What follows from one source per manifest

- A step answers once per row it takes, so rows never multiply or merge inside
  a manifest. Per-window records and one summary per video are two manifests:
  one with `windows`, one with `video`. The `video` one works from the frames:
  a step cannot yet turn many rows of another manifest into one row.
- Row ids are made from the video, the source and the row's times, so the same
  row has the same id in every run.
- Changing the source changes every step's hash.
"""


def _model_steps() -> str:
    return f"""\
# Model steps

A model step makes one call per row: the prompt, the row's frames, and the
output schema the answer must match.

{_table([
    ("model", "The model's id, here or in `defaults` (required)"),
    ("prompt", "A prompt file (required). `{step.field}` is filled in from the row; the field must be in `read`"),
    ("frames", "Which frames the call gets, below (required, here or in `defaults`: every model step gets frames)"),
    ("group", "`video`: one call gets a video's rows together, and answers every one"),
    ("max_rows", f"With `group: video`: the most rows in one call (default {S.DEFAULT_MAX_ROWS}); more rows make more calls"),
])}

## What is sent

1. The system prompt (`system`, or the engine's default, below).
2. The prompt file with its `{{step.field}}` places filled in.
3. A line with the row's time span.
4. Fields in `read` the prompt did not use, as JSON.
5. The frames, and the output schema as the required answer format.

With `group: video` the prompt is followed by the listing of the call's rows
(`row_id`, times, the `read` fields), and the answer must be
`{{"rows": [...]}}` with one entry per `row_id`.

The engine's default system prompt:

> {S.DEFAULT_SYSTEM}

## Frames

{_table([
    ("fps", "Frames a second of the row's window (required, here or in `defaults`; at most 8)"),
    ("before, after", "Seconds added before the row's start and after its end: `8` or `8s` (default 0)"),
    ("max_side", "The longer side of each frame in pixels (default: the frame's own size)"),
    ("max", S._FRAMES["properties"]["max"]["description"]),
])}

The window is the row's span plus `before` and `after`. The number taken is
the window's seconds times `fps`, and at most `max`, spread evenly. A model
that accepts fewer images or bytes in one request gets fewer, thinned evenly,
and the prompt then says so. A call's record shows the times taken and the
times sent.

## Call settings

Per step, or in `defaults`. All are part of the step's hash.

{_table(_call_rows(), ("Setting", ""))}

`params` may not set `model`, `messages`, `max_tokens`, `stream`, `tools` or
`response_format`. Saving a manifest returns, for each model step, the values
its calls will use with defaults filled in.

## Models that take another request (`api`)

Most models take a chat completion, and that is what a model step makes. A
model that takes another request is called with `api`:

{_table([(f"`{name}`" + (" (default)" if name == A.CHAT else ""), api.what[0].upper() + api.what[1:])
         for name, api in A.APIS.items()], ("api", ""))}

The step is written the same way: `model`, `rows`, `read`, `frames`, `prompt`
and `output` mean what they mean above, and `params` still go to the provider
as they are.

### `api: decisions`

For a decision model, which answers yes/no questions with a number from 0 to 1.

```yaml
gemini:
  uses: model
  model: google/gemini-decision-2
  api: decisions
  rows: look
  read: [source.text, look.report]
  frames: {{fps: 2, before: 1, after: 1, max: 16}}
  prompt: prompts/state.md
  questions: questions/rubric.json
  output: schemas/gemini.json
```

- **What is sent.** `state`: the prompt (filled in as above, with the row's
  time span and unused `read` fields), then each frame as a line
  `Frame at <seconds> s:` and the image. `questions`: the questions file as
  it is.
- **`questions`** (required): a JSON file, a name for each question and the
  question as the provider takes it, for example
  `{{"object": {{"type": "noul", "instructions": "...", "criteria": {{"true": "...", "false": "..."}}}}}}`.
- **`output`**: one number per question, under the question's name:
  `{{"object": 0.02, "action": 0.9}}`. The schema's properties must be the
  questions' names, each of type `number`. Saving the manifest checks this.
- **Not taken:** {", ".join(f"`{k}`" for k in A.APIS[A.DECISIONS].refuses)}. The call has no text
  answer to cap, repair or think about, and one call is one row. Values of
  these in `defaults` are for the manifest's chat steps and are left out here.
- **Checks:** `decisions` (a number came back for every question), then
  `schema`.
- **Through a relay:** the relay must be one that makes this call. An older
  one refuses it and the run pauses, saying so: update `ambient-mcp`.

## The answer

The first JSON object in the answer counts; it may sit inside a code fence or
after a `<think>` block. It is checked against `output`. Checks are recorded
per call: `json`, `schema`, and for a group call `row_present` and
`row_schema` per row. An answer that fails a check fails its row (kind
`bad_answer`); with `repair: true` the model is asked once more first.

A request the provider refuses for what it is (HTTP 400, 404, 413 or 422: a
shape it does not take, a body too large, an image its filter blocks) fails
its row with kind `rejected`. The same request would be refused again, so it
is not tried again in the run.
"""


def _agent_steps() -> str:
    return f"""\
# Agent steps

An agent step runs one session of the engine's video agent per row: the tool
loop that searches the video, pulls clips and frames, and answers after
several turns. A model step, by comparison, is one call with one set of frames.

{_table([
    ("prompt", "A prompt file (required). `{step.field}` is filled in from the row; the field must be in `read`"),
    ("model", "The agent's model. Without it, the engine's agent model. `defaults.model` is not used here"),
    ("system", "A file with instructions for the task, added to the agent's own (default: none)"),
    *[(key, prop["description"]) for key, prop in S._AGENT.items()],
])}

An agent step takes no `frames`, `group`, `max_tokens`, `thinking`,
`temperature`, `params` or `repair`: the agent chooses what to look at.

## What is sent

The session is opened on the row's video. Its one message is the prompt file
with its places filled in, a line with the row's time span, the `read` fields
the prompt did not use, and the output schema as the required answer format.
The agent can look anywhere in the video; the time span is told to it, not
enforced.

## Reading the video's layers

The agent has a `read_layer` tool for its video: without a layer it lists the
layers (the index's own `index/segments`, `index/spans` and `index/summary`,
the dataset's layers and any a manifest published), and with one it reads that
layer's rows as moments with their text and fields, optionally in a time range.
A prompt can point the agent at a layer, for example: "Read index/segments.
Check each segment against the video with focus_clip, and list the segments
whose boundaries or captions are wrong." The rows are data from models and
datasets: the agent is told to check them against the video, not to trust them.

## What it costs and what limits it

- A row costs every model request of its session. One row can cost many times
  a model step's row. Try one row (`call: true` on the probe) before a run.
- `max_turns` and `timeout` end a session; the engine's own caps per run
  (tool calls, input tokens, seconds) apply too, whichever comes first.
- Each session takes a run slot on the engine, like a person's session. When
  none is free the video stops with `rate_limit` and is taken again later.
- A run needs a budget and a price for the model. Prices are set on the
  server by the operator, never in a manifest.

## The record of a row

The row's call record has `request.kind: "agent"` and, in `response`:
`session_id`, `finish_reason` (how the session ended: `end_turn`,
`max_turns`, a cap, `error`), `usage` (the session's tokens and cost),
`model`, `model_requests`, `tool_calls`, `answer`, `seconds`, and `trace`:
what the agent did in order (`thinking`, `tool_use` with its input,
`tool_result`, `error`), each text kept to {MAX_TRACE_TEXT} characters and
the list to {MAX_TRACE_LEN} entries (`trace_cut` says when it was longer).

## How a row fails

- `bad_answer`: an answer came and is not JSON or breaks `output`.
- `no_answer`: the session ended without an answer; `finish_reason` says how.
- `server`, `timeout`: the session ended with an error, or did not end in
  time. These are tried again within the run, as for model steps.

## The hash

The prompt's contents, `model`, `system` and `max_turns` are in the step's
hash. `timeout` and `at_once` are not: they change how rows are run, not what
is asked. A step without `model` keeps its hash when the engine's agent model
changes; the record of each row says which model answered.
"""


def _code_steps() -> str:
    return f"""\
# Code steps

A code step runs one Python function over rows. It calls no model and costs
nothing.

{_table([
    ("entry", "`<file>.py:<function>`, e.g. `steps/logic.py:status` (required). The function must be defined at the top level of the file"),
    ("rows_per_call", f"Rows handed to one call of the function (default {S.DEFAULT_ROWS_PER_CALL})"),
    ("limits", f"`seconds` (default {S.DEFAULT_CODE_SECONDS}, at most 600) and `memory_mb` (default {S.DEFAULT_CODE_MEMORY_MB}) for one call"),
])}

```python
def status(rows: list[dict]) -> list[dict]:
    # each row: {{"row_id": ..., "check.status": ..., "source.text": ...}}
    #   "row_id" plus the fields in `read`, under their full names.
    #   A field from a step that did not run on that row is absent.
    # return one dict per row to keep: {{"row_id": ..., <output fields>}}
    #   A row left out is dropped. Each returned row is checked against `output`.
```

- The function runs in a separate Python process with the standard library, no
  network keys, no database address, and the time limit.
- It can import other `.py` files from the same top folder of the manifest.
- It cannot take frames, and it cannot add rows: every returned `row_id` must
  be one it was given.
- If it raises, or runs past the time limit, it is called once more. Then every
  row of that call fails with kind `code_error` or `code_timeout`.
- An answer that is not a list of rows fails every row of the call with
  `code_bad_output`. One returned row that breaks `output` fails that row with
  `bad_answer`.
"""


def _runs() -> str:
    return f"""\
# Runs: what happens when a manifest runs

- **A video at a time.** Each item of a run is one video. It goes through
  every step in order.
- **Trial and full.** A `trial` run keeps its rows for reading and publishes
  nothing. A `full` run also writes the layers of steps with `publish`.
- **Reuse.** Results are kept per step hash and row. A later run, of this
  version or another, skips every row a step with the same hash already
  answered, at no cost. A full run after a trial pays only for what the trial
  did not cover.
- **Budget.** A run with model or agent steps needs a budget and a price for every
  model. At the budget it pauses; calls in flight can take it slightly over.
- **Failed rows stay failed rows.** A row whose call or code failed is
  recorded with its kind and message. Every later step that takes rows from
  that step, reads it or depends on it records nothing for that row (it
  waits); a `group: video` step waits for the whole video.
- **What is tried again in the same run.** Only rows that got no answer:
  kinds `rate_limit`, `timeout`, `server`, `error`, `code_timeout`, up to the
  run's `max_attempts` (default 3). A row whose answer came and failed a
  check, or whose request the provider refused (`rejected`), is left as it is.
- **How a video ends.** `done` when no row failed. `rows_failed` when some row
  still has no answer after every attempt. `rows_rejected` when every failure
  is an answer or code that did not pass a check, or a request the provider
  refused. A new run, or a retry of the
  run, runs every failed row once more whatever its kind.
- **Publishing.** When a video of a full run is done, the rows of a step with
  `publish` replace that video's rows in the named layer. The annotation's
  text is the output's `text`, `line`, `label` or `caption` field; the whole
  output is its data. While any of that step's rows waits on a failed row, the
  video's published layer is left as it was.
- **Call records.** Every model call and every agent session is recorded: what was sent, what came
  back as it came (finish reason, token usage, answer, thinking, seconds) and
  the checks run on it. Prompts are kept to 60,000 characters, answers and
  thinking to 20,000.
- **Trying one step.** One step can be run for one row of one video without a
  run, from saved or unsaved files. It uses the rows earlier steps have
  recorded for that video, and records nothing. With a `video` or `windows`
  source the first step needs no earlier rows.
"""


def _examples() -> str:
    parts = ["# Example manifests",
             "Each is complete and passes the checks as it is. Before a run, replace `MODEL_ID` with a "
             "real model, and in `layer-check` and `caption-certainty` the layer with one the dataset has."]
    for name, ex in EXAMPLES.items():
        parts.append(f"## {name}\n\n{ex['about']}\n\n{_files_text(ex['files'])}")
    return "\n\n".join(parts) + "\n"


TOPICS: dict[str, tuple[str, str, Callable[[], str]]] = {
    "manifest": ("The manifest format", "The files, every field of manifest.yaml and of a step, filters, hashes.",
                 _manifest),
    "sources": ("Sources", "Where rows come from: a layer (the index's own segments and summaries are layers "
                           "too), each video, or fixed windows. The fields each gives.", _sources),
    "model_steps": ("Model steps", "What a call is made of, frames, every call setting and its default, the checks. Models that "
                    "take another request than a chat completion (`api: decisions`: a number per question).",
                    _model_steps),
    "agent_steps": ("Agent steps", "One session of the video agent per row: settings, cost, limits, the "
                                   "record of what it did, how it fails.", _agent_steps),
    "code_steps": ("Code steps", "The function's contract, its limits, how it fails.", _code_steps),
    "runs": ("Runs", "Trial and full runs, reuse, what is retried, how a video ends, publishing.", _runs),
    "examples": ("Example manifests", "Four complete manifests: one record per video (by a model, and by the "
                                      "agent), records per window, a check over an existing layer.", _examples),
}


def list_topics() -> list[dict[str, str]]:
    return [{"topic": k, "title": title, "about": about} for k, (title, about, _) in TOPICS.items()]


def read_topic(topic: str) -> dict[str, str]:
    title, about, render = TOPICS[topic]
    return {"topic": topic, "title": title, "about": about, "text": render()}


_MODEL_KEYS = {"model", "prompt", "frames", "group", "max_rows", "system", "api", *A.EXTRA_KEYS, *S._CALL}
_CODE_KEYS = {"entry", "rows_per_call", "limits"}
_AGENT_KEYS = set(S._AGENT)


def topic_for(where: str) -> str:
    """The topic that covers the part of a manifest a problem is in."""
    if where.startswith("source"):
        return "sources"
    if where.endswith(".py") or where == "environment":
        return "code_steps"
    key = where.split(".")[2].split("[")[0] if where.startswith("steps.") and where.count(".") >= 2 else ""
    if key in _CODE_KEYS:
        return "code_steps"
    if key in _AGENT_KEYS:
        return "agent_steps"
    if key in _MODEL_KEYS or where.startswith("defaults") or where.endswith(".md"):
        return "model_steps"
    return "manifest"
