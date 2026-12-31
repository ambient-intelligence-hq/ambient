# Video index: end-user API (agreed 2026-12-06)

Companion to `video-index-plan.md` and `video-index-interfaces.md`. Two
surfaces, one set of concepts: the REST API under `/v1`, and the MCP tools,
which are the same operations whether the MCP runs against the server (B) or
fully locally (C).

## Conventions (unchanged from today's `/v1`)

- Bearer auth via `require_api_key`.
- Lists return `{"data": [...], "has_more": bool}`; add `?limit=` and `?after=<id>`.
- Errors are `{"error": {"code", "message", "details"}}` (`errors.py`).
- Ids: `col_…` collections, `imp_…` imports. A file id is still the
  content-addressed `video_id`.
- Times are float seconds. A moment id is `"{video_id}@{start}-{end}"`; because
  it contains `@`, it is passed as a query or body value, never as a path
  segment.

## Resources

### Collection

```json
{
  "type": "collection",
  "id": "col_01J…",
  "name": "kitchen-robots",
  "visibility": "private",           // private | public
  "description": "",
  "licence": "",
  "attribution": "",
  "source_url": "",
  "sample_questions": [],            // up to 10
  "index": {
    "segmenter": "fixed",              // fixed | shots | vlm
    "segment_instruction": null,       // null = server default
    "segment_thinking": false,
    "transcribe": true,
    "embedding_provider": "local",
    "embedding_model": "google/embeddinggemma-2",
    "embedding_dimensions": null,
    "rerank_provider": null,
    "rerank_model": null
  },
  "counts": {"files": 132, "indexed": 130, "failed": 2, "duration_s": 41234.5},
  "created_at": "…", "updated_at": "…"
}
```

| Method | Path | Notes |
|---|---|---|
| `POST` | `/v1/collections` | Body: `name`, optional `index` (omitted fields take server defaults), optional `credentials` (write-only, never returned), optional visibility and details (below). |
| `GET` | `/v1/collections` | `?visibility=public` or `private` filters the list. |
| `GET` | `/v1/collections/{id}` | |
| `PATCH` | `/v1/collections/{id}` | `name`, `index`, visibility and details. Changing the segmenter or embedding model returns `409` unless `"reindex": true`, which starts a background re-index. |
| `DELETE` | `/v1/collections/{id}` | Deletes the collection. Its videos move to `default` and stay searchable: their index entries move with them, unless `default` embeds with a different model, in which case they are indexed again (`reindexed: true`). `?delete_files=true` deletes the videos too, as `DELETE /v1/files/{id}` does. |
| `POST` | `/v1/collections/{id}/reindex` | Body: optional `stages` (for example `["embed"]`), optional `file_ids`. Returns an import-style job. |

A `default` collection always exists.

**Visibility and details.** A collection is `private` until its `visibility` is
set to `public`. `description`, `licence`, `attribution` and `source_url` are
free text shown to people browsing the collection; `sample_questions` is a list
of up to 10 questions to try.

**Public scope.** A request with the header `X-Ambient-Scope: public` reads only
public collections and their videos, and can't change the library:

- Collections, files, segments, transcripts, moments and file content outside a
  public collection return `404`, the same as if they didn't exist.
- `POST /v1/search` and `POST /v1/sessions` need a public collection, or videos
  that are all in public collections.
- Every other write, and the import, agent and session lists, return `403`.

- A session is reachable by id only while the videos it covers are public.
- A question asked in the public scope is held to the `PUBLIC_MAX_*_PER_RUN`
  ceiling (by default 30 turns, 25 tool calls, 1.5M input tokens and 5 minutes).
  Session `metadata` can lower those caps, not raise them. At a cap the agent
  answers from what it has gathered, and `run.completed` carries the cap as
  `stop_reason`.

On the full key (`API_KEY`) the header narrows one request and is not a
credential: whoever holds that key can leave it out. Set `API_KEY_READ` to get
the credential form: every request made with that key is in the public scope,
with or without the header. The Studio uses it for signed-out visitors when
`ENGINE_API_KEY_READ` is set. For signed-in members it uses member keys when
`MEMBER_KEY_SECRET` is set: see `docs/jobs.md` ("Users' jobs").

### File (extended)

`POST /v1/files` (multipart) and `POST /v1/files/import` (single video) keep
working. Both accept three new optional fields:

- `collection_id` (default: the `default` collection)
- `index`: per-ingest overrides, any subset of the collection's `index` object
  except the embedding model, which is pinned per collection
- `metadata`: a flat object of strings and numbers, copied to every segment
  and filterable in search

`POST /v1/files/import` also accepts `uri` for any connector scheme, as a
synonym for today's `url` + `source_type`.

The file object gains:

```json
{
  "collection_id": "col_01J…",
  "metadata": {"camera": "wrist"},
  "index_status": "ready",             // pending | processing | ready | failed | skipped
  "index_stages": {"segment": "ready", "caption": "ready", "transcribe": "ready",
                   "rollup": "ready", "embed": "ready"},
  "index_error": null,
  "segments_count": 58,
  "summary": "…"                       // only with ?include=summary; replaces description
}
```

`description_status` stays on the object as an alias of the `rollup` stage for
one release, so existing clients and Studio keep working.

`GET /v1/files` gains `?collection_id=` and `?index_status=`.

### Import (bulk)

| Method | Path | Notes |
|---|---|---|
| `POST` | `/v1/imports` | Start, or estimate with `"dry_run": true`. |
| `GET` | `/v1/imports/{id}` | Progress. |
| `GET` | `/v1/imports` | |
| `POST` | `/v1/imports/{id}/cancel` | Stops queueing; videos already indexing finish. |

Request:

```json
{
  "uri": "hf://datasets/org/name",     // s3:// gs:// r2:// hf:// mcap:// file:// https://
  "collection_id": "col_01J…",
  "glob": "**/*.mp4",
  "limit": 500,
  "index": {"segment_instruction": "Split at each manipulation step."},
  "metadata": {"batch": "2026-12"},
  "max_cost_usd": 25.0,                // refuse to start if the estimate is higher
  "dry_run": false
}
```

Response:

```json
{
  "type": "import",
  "id": "imp_01J…",
  "status": "running",                 // estimated | running | completed | failed | cancelled
  "uri": "hf://datasets/org/name",
  "collection_id": "col_01J…",
  "counts": {"listed": 500, "skipped_duplicate": 12, "queued": 300, "indexed": 180, "failed": 8},
  "estimate": {
    "duration_s": 182340.0,
    "cost_usd": 14.20,
    "breakdown": {"segment": 2.0, "caption": 9.1, "transcribe": 0.0, "embed": 3.1},
    "assumptions": "duration known for 462 of 500 files; the rest use the median"
  },
  "errors": [{"uri": "…", "message": "…"}]     // first 20
}
```

With `dry_run: true` the status is `estimated` and nothing is queued. The
estimate uses the per-minute rates of the configured providers; local models
are costed at zero.

An import survives a restart: its record is the state, and whichever engine
worker next looks (within about two minutes) lists the source again and
queues what is left. Files the import had already queued are counted, not
queued again. Starting a second import over the same source leaves files that
are still being indexed alone (`counts.skipped_in_flight`) and skips finished
ones whose content has not changed (`counts.skipped_duplicate`).

#### Import mappings

A dataset is video files, tables, and links between them. A **mapping** states the
links, so a dataset's own fields and tables come in with its videos:

```json
{"preset": "inferred",
 "videos": {"levels": ["split", "group"]},
 "tables": [{"name": "videomme", "files": ["videomme/test-00000-of-00001.parquet"],
             "format": "parquet", "key": "videoID",
             "promote": {"domain": "domain", "duration": "duration"}}]}
```

| Part | Meaning |
|---|---|
| `videos.levels` | A field name (or `*`) per folder level, from the top: `["split", "group", "variant"]`. A video gets as many as it has folders for, and a folder with no siblings names nothing. Proposals use `split` for train/val/test folders, `group` for the folder that sorts videos into kinds, and `variant` for its sub-folders. |
| `videos.pattern` | The strict form, instead of `levels`: one part per folder level, `{name}` or `*`, applied only to videos at exactly that depth. |
| `tables[].files` | Table files inside the source (`csv`, `jsonl` or `parquet`); several files are one table. |
| `tables[].folder_column` | The same table kept in several folders (a `metadata.jsonl` per folder) read as one: rows get a `folder` column, and `key` values are read relative to it. |
| `tables[].key` | The column that names each row's video: a path, a file name, or a file name without its extension. `null` loads the table without a link to videos. |
| `tables[].promote` | Columns copied onto each video as fields (search filters), as `column: field`. |

`POST /v1/imports/estimate` returns a mapping for folder and Hub sources:

- `mapping`: the one sent, or a proposal. `mapping_source` is `given` or `proposed`.
- `mapping_notes`: what was and was not understood.
- `mapping_report`: videos found and, per table, its columns and how many rows
  point at a video (`rows_matched`, `rows_unmatched`, `unmatched_sample`,
  `videos_matched`, `videos_without_rows`).
  It also describes the whole source, whatever `limit` and `options` say:
  `videos_labelled`, `fields` (each field a video would get, with its values and
  how many videos carry it), `splits`, and `groups` (each folder with its video
  count, sub-folders, labelled videos, rows naming missing videos, and a few
  rows of its table).
- `mapping_needs_confirmation`: true when a proposal would add fields or tables.
- `metadata` and `sample` show what that mapping would put on the videos.

Proposals come from presets and inference:

| `preset` | When | What it proposes |
|---|---|---|
| `lerobot` | `meta/info.json` is present | Nothing to confirm: read by the LeRobot reader as before. |
| `video_folder` | A `metadata.csv` / `metadata.jsonl` with a `file_name` column (the Hub's convention) | That table, linked on `file_name`. |
| `inferred` | A table has a text column whose values name at least half of the video files | That table, linked on that column. |
| `folders` | No table links to videos and folders sort the videos | `videos.levels`. Folder levels are proposed next to a linked table too. |
| `files` | Nothing else applies | Plain videos. |

A column is proposed for `promote` when it has one value across all of a video's
rows and is shared by several videos. Ids, file paths, captions and other long
or per-video text stay in the table only.

`options.groups: ["Real_ASMR"]` imports only those folders, as `options.splits`
does for splits.

**A proposal is never applied on its own.** `POST /v1/imports` applies a mapping
only when the request carries `mapping`; without it the videos are imported
plain, as before. To accept a proposal, send it back (edited or not).

With a mapping:

- Every video file in the source is imported, with the fields the mapping gives
  it. `limit` takes videos spread evenly over the source, not the first few.
- Each table is loaded whole into the collection's tables, with `video_id` added
  for rows whose video is in the collection.
- Videos already indexed from the same source keep their index; their fields are
  updated in place (no re-indexing cost).

##### Splits

A dataset's split reaches each video as a `split` field, from wherever the
dataset states it:

| Where the split is | How it is read |
|---|---|
| Folders of videos (`train/…`, `val/…`) | `split` in `videos.levels`. Proposed alongside a linked table too. |
| A `split` column in a table | Promoted like any other column. |
| Table files named after splits (`train-00000-of-00002.parquet`, `test.csv`) | `tables[].split_from_files`: rows get a `split` column from their file's name. Proposed when the table has no `split` column of its own. |
| LeRobot `splits` in `meta/info.json` | Each episode's range gives `split` on its videos and in the `episodes` table. |

A video whose rows sit in more than one split keeps the split in the table only.

The preview's `splits` gives every split in the source with its size (videos, or
episodes for LeRobot). `options.splits: ["test"]` on `/imports` and
`/imports/estimate` imports only those. For folder and table splits this needs
the mapping to be sent, since the split comes from it.

Not read yet: videos stored inside table rows, videos inside archives, sources
that only link to videos elsewhere, and bucket sources.

### Search

`POST /v1/search`

```json
{
  "query": "robot drops the cup",
  "collection_id": "col_01J…",         // or video_ids; at least one is required
  "video_ids": null,
  "time_range": null,                  // [start, end], only with a single video
  "filter": {"camera": "wrist"},       // exact match on segment metadata
  "k": 10,
  "level": 0,                          // 0 events, 1 ~5 min spans, 2 whole videos
  "rerank": null,                      // null = default (on for REST when a reranker is configured)
  "include": ["transcript"]            // optional extras: transcript, thumbnail_url
}
```

```json
{
  "data": [
    {
      "type": "moment",
      "moment_id": "vid_ab12@312.0-357.0",
      "video_id": "vid_ab12",
      "start": 312.0, "end": 357.0,
      "score": 0.0325,
      "label": "Cup slips from gripper",
      "caption": "The left arm lifts a red cup, which slips and falls onto the counter.",
      "transcript_snippet": null,
      "metadata": {"camera": "wrist", "episode": 41},
      "why": {"bm25_rank": 4, "joint_rank": 1, "rerank_score": null}
    }
  ],
  "has_more": false,
  "usage": {"embedding_tokens": 9, "rerank_units": 0, "cost_usd": 0.0}
}
```

Errors worth naming: `400 mixed_embedding_models` when `video_ids` span
collections with different embedding models; `409 index_not_ready` when a
single named video has not finished indexing (a collection search simply
skips unfinished videos and reports `"pending_files": n`).

### Moment

| Method | Path | Returns |
|---|---|---|
| `GET` | `/v1/moments?id=<moment_id>` | The moment with full caption and transcript, the segments it covers, and its neighbours (`prev_moment_id`, `next_moment_id`). |
| `GET` | `/v1/moments/frames?id=<moment_id>&n=8&max_dim=768` | `{"frames": [{"t": 314.2, "url": "…"}]}`; `url` is presigned, or a data URL when `inline_clips` is on. |
| `GET` | `/v1/files/{id}/segments?level=0&start=&end=` | The stored segments of one video, for browsing and debugging. |
| `GET` | `/v1/files/{id}/transcript?start=&end=` | Transcript text for a range. |

There is deliberately no REST "inspect" endpoint that runs a VLM over a
moment. Asking a question about pixels is what a session is for (below); the
MCP `inspect_moment` tool wraps a one-turn session in server mode.

### Annotations

Text and data attached to a video, kept in named **layers**. A layer is one
set of annotations from one origin: what a dataset ships with (`dataset`), a
labelling pass by a model, a person's review. An annotation is attached to:

- the whole video: no `start`
- a point in time: `start` only
- a time span: `start` and `end`

Each has `text`, `data` (a JSON object), or both. Annotations are kept when a
video is indexed again, and removed when the video is deleted.

| Method | Path | Does |
|---|---|---|
| `PUT` | `/v1/files/{id}/annotations/{layer}` | Replace that layer of that video. Body: `{"annotations": [...], "source": {...}}`. An empty list clears it. At most 5000 per call. |
| `GET` | `/v1/files/{id}/annotations?layer=&start=&end=&limit=` | The video's annotations, and its layers with counts. A time window returns spans that overlap it, points inside it, and whole-video annotations. |
| `DELETE` | `/v1/files/{id}/annotations/{layer}` | Remove that layer of that video. |
| `GET` | `/v1/collections/{id}/annotation_layers` | Layers in a collection: `{"layer", "annotations", "videos"}`. |

```json
{
  "annotations": [
    {"start": 14.2, "text": "C whisks the eggs"},
    {"start": 30.0, "end": 41.5, "text": "pours the batter", "data": {"step": 3}},
    {"data": {"success": true}}
  ],
  "source": {"origin": "dataset"}
}
```

`source` is free-form and is stored on every annotation of the call: use it to
say who or what wrote them (a model and prompt version, a person, a dataset).

**In search.** Annotation text is a ranked signal beside captions and vectors:
an annotation that matches the query lifts the segments it falls in (`why`
gains `annotations_rank`). Every returned moment lists the annotations inside
it under `annotations`. Pass `"annotation_layers": ["narration"]` to
`POST /v1/search` to use and return only those layers.

**On import.** A LeRobot episode's task text is stored as a whole-video
annotation in the `dataset` layer.

Layer names are 1-64 characters: letters, digits, `_`, `.`, `-`.

### Tables

Each collection has a set of **tables** you can query with SQL: its videos'
metadata, and the tables its datasets ship with. They are built when an import
finishes and are read-only.

| Table | Rows | From |
|---|---|---|
| `videos` | One per video: `video_id`, `filename`, `duration_s`, and a column per metadata key. | Every collection. |
| `episodes` | One per episode, as the dataset describes it, plus `dataset`. | LeRobot datasets. |
| `frames` | One per recorded frame: the dataset's columns (state, action, reward, ...) plus `dataset` and `t`, seconds from the start of the episode's videos. | LeRobot datasets, when the per-frame files are under `TABLES_MAX_FRAMES_MB`. |

Column names are the dataset's own with anything but letters, digits and `_`
replaced by `_` (`next.reward` becomes `next_reward`). Join `episodes` and
`frames` to `videos` on `(dataset, episode_index)`.

| Method | Path | Does |
|---|---|---|
| `GET` | `/v1/collections/{id}/tables` | The tables: columns, types, row counts, a note and two sample rows each. Read this before writing SQL. |
| `POST` | `/v1/collections/{id}/tables/query` | Body `{"sql": "...", "max_rows": 100}`. Returns `{"columns", "rows", "truncated"}`. |
| `POST` | `/v1/collections/{id}/tables/rebuild` | Build the tables again from the collection's videos and datasets. |
| `GET` | `/v1/collections/{id}/tables/files` | Each table as a Parquet file: `table`, `file`, `rows`, `size_bytes`, `columns` and a note. `needs_rebuild` is true for tables built before these files were written. |
| `GET` | `/v1/collections/{id}/tables/files/{file}` | One of those files. Answers byte-range requests. |

```json
{"sql": "SELECT v.video_id, round(min(f.t), 1) AS t FROM frames f JOIN videos v USING (dataset, episode_index) WHERE f.next_reward > 0.9 GROUP BY ALL"}
```

Use the returned `video_id`s (and times) with `POST /v1/search` (`video_ids`,
`time_range`) and the moment routes: SQL picks the videos, search ranks what
happens in them.

The SQL dialect is DuckDB's. A query is stopped after `TABLES_QUERY_TIMEOUT_S`
(`408 timeout`), returns at most `TABLES_MAX_ROWS` rows, and cannot read files,
reach the network or change anything. Errors in the SQL come back as
`400 query_failed` with DuckDB's message; `404 no_tables` means the collection
has none yet.

The two `files` routes are for readers that run the SQL themselves: the Studio's
Tables tab loads them into DuckDB in the browser, so its queries never reach the
engine. They follow the collection's visibility, so the public scope can read
them for a public collection. The other three routes are not available to the
public scope.

**Querying from outside** (an agent with DuckDB on its own machine). `GET
/v1/collections/{id}/details` carries a `tables` block for this, open to whoever
can see the collection:

- `files`: our own table files as Parquet, each with `url`, a signed link that
  works for `TABLES_LINK_TTL_S` (a day). Ask again for fresh links.
  - `videos`: one row per video with its `video_id`, its metadata, and where it
    came from: `source_repo`, `source_revision` (the commit indexed),
    `source_path`, and `source_start_s` / `source_end_s` when the video is part
    of a file.
  - `segments`: what the index wrote, one row per segment, span or summary:
    `video_id`, `layer` (`index/segments`, `index/spans`, `index/summary`),
    `start_s`, `end_s`, `label`, `caption`, `transcript`, `on_screen_text`.
  - `annotations`: every annotation layer: `video_id`, `layer`, `start_s`,
    `end_s`, `text`, `data` and `source` (JSON text), `created_at`.
- `card`: a signed link to `README.md`, a dataset card for these files. The
  files and the card together are a Hugging Face dataset when pushed to a repo.
- `newer_data_since`: set when a video was indexed or a layer written after the
  files were. They are written again once the collection's data has not changed
  for `TABLES_REBUILD_QUIET_S` (3 minutes), on the ingest sweep.
- `sources`: a query guide per dataset on the Hugging Face Hub: `repo`,
  `revision`, each table's `path` to read in place (`hf://datasets/<repo>@<commit>/...`),
  the column that joins it to `videos`, and one `example`. A Hub dataset's own
  tables get no link from us: they are read where they live, with the reader's
  own Hugging Face token when the dataset is private or gated.

```sql
SELECT v.video_id, e.*
FROM 'hf://datasets/<repo>@<commit>/meta/episodes/**/*.parquet' e
JOIN read_parquet('<the videos link>') v USING (episode_index)
```

An import records the commit of the Hub dataset it read. A collection imported
before that was recorded gets the commit that was current on its import date,
the next time its tables are rebuilt.

### Sessions (extended)

`POST /v1/sessions` takes `resources`, which today holds one
`{"type": "file", "file_id": …}`. It now also accepts:

- several file resources, or
- `{"type": "collection", "collection_id": …}`

With more than one video in scope the agent gets `search_moments`, and every
pixel tool (`search_clip`, `focus_clip`, `grab_frames`) takes a `video_id`
argument. Citations in answers are moment ids. Single-file sessions behave
exactly as they do today.

## MCP tools

One server, `integrations/mcp_ambient.py`. `--server URL` proxies to the REST
API above; `--local` runs the same functions in-process on a SQLite index.
Tool names, arguments and return shapes are identical in both modes.

| Tool | Arguments | Returns |
|---|---|---|
| `search_moments` | `query`, `collection?`, `video_ids?`, `filter?`, `k=10`, `level=0` | A compact text list: one line per moment with id, label, caption, plus the top transcript snippet. No rerank by default. |
| `inspect_moment` | `moment_id`, `question` | The VLM's answer about that window, with timestamps. Server mode: a one-turn session. Local mode: calls `focus_clip` directly. |
| `get_frames` | `moment_id`, `n=6` | MCP image content, each frame labelled with its timestamp. |
| `get_transcript` | `moment_id` or `video_id` + `start` + `end` | Transcript text with timestamps. |
| `ingest_video` | `uri_or_path`, `collection?`, `segment_instruction?`, `segment_thinking?`, `metadata?`, `dry_run=false` | The file or import id and status. With `dry_run`, the cost estimate. Reports progress through MCP notifications. |
| `get_index_status` | `id` (file or import) | Stage statuses and counts. |
| `list_collections` | | Names, ids, counts. |
| `list_videos` | `collection?` | Ids, filenames, durations, index status. |
| `analyze_video` | `question`, `video_id?`, `video_path?`, `collection?`, `session_id?` | Unchanged one-shot delegate to the Ambient agent; now also accepts a collection. |

Resource `ambient://manual`: a short guide for the calling agent. Search
first, inspect the top candidates before making claims, cite moment ids,
and estimate before ingesting anything large.

`collection` in MCP tools accepts a name or an id, since agents work from
names.

## Agreed decisions

All seven were agreed as written; the alternatives are kept for context.

1. **No REST inspect endpoint;** pixel questions go through sessions (MCP
   `inspect_moment` wraps one). The alternative is a stateless
   `POST /v1/moments/inspect`.
2. **`search` requires a scope** (`collection_id` or `video_ids`). The
   alternative is searching everything when neither is given, which breaks as
   soon as collections use different embedding models.
3. **Embedding model is collection-level only,** not overridable per ingest.
4. **`description_status` kept as an alias for one release,** then removed.
5. **`max_cost_usd` on imports** is a hard refusal at start, based on the
   estimate. It is not a running meter that stops mid-import.
6. **MCP `search_moments` returns compact text,** not JSON, to save the calling
   agent's context. A `format="json"` argument could be added.
7. **Deleting a collection keeps its files** by default.
