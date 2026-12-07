# Studio UI for the video index: implementation plan

*Status: draft for review, 2026-12-07. Branch: `feat/video-index`.*

Mockups: https://claude.ai/artifact/Jfq2n3eUePoiLzXYVe21DN (five screens: Library,
New collection, Collection, Search, Agent session).

The Studio stays a renderer of engine capabilities (see `docs/studio-plan.md`). Every
screen below maps to `/v1` routes; where a route is missing it is listed as an engine
change, not worked around in the Studio.

## What the engine already has, and what is missing

| Mockup element | Engine today | Gap |
|---|---|---|
| Collections list with counts and recipe | `GET /v1/collections` (counts, index config) | none |
| Create collection with a recipe | `POST /v1/collections` | none |
| Edit recipe, re-index | `PATCH /v1/collections/{id}` with `reindex: true` | none |
| Import from HF, LeRobot, S3, R2, folder | `POST /v1/imports` | none |
| Upload and YouTube into a collection | `POST /v1/files`, `POST /v1/files/import` with `collection_id` | YouTube ids are keyed on the URL only, so a video already imported elsewhere is returned as is and does not join the new collection. Needs a collection-scoped id, as uploads have |
| Cost and count before running | `POST /v1/imports` with `dry_run: true` | needs an existing collection, writes an import record, and cannot take an embedding choice. See E1 |
| "LeRobot found, 2 cameras, tasks" preview | dry run returns only `counts.listed` | no summary of metadata values. See E1 |
| Per-video stages, error, retry | `GET /v1/files?collection_id=` has `index_stages`, `index_error`; `POST /collections/{id}/reindex` takes `file_ids` | list has no paging beyond `limit`, no timings. See E2 |
| "Where the time goes" | `index_timings` only on single `GET /v1/files/{id}` | no aggregate. See E2 |
| Pause indexing | only `POST /imports/{id}/cancel` | not in v1; show Cancel instead |
| Search with filters, fold views, rerank | `POST /v1/search` (`filter`, `group_by`, `rerank`, `pending_files`) | Studio cannot tell whether a reranker is configured. See E3 |
| Search all collections | search needs a `collection_id` or `video_ids` | not in v1 (collections can use different embedding models) |
| Result clip, neighbours, metadata | `GET /v1/moments`, `GET /v1/files/{id}/segments`, ranged `/files/{id}/content` | none |
| Filter counts | none | computed in the Studio from `/collections/{id}/videos`; fine for hundreds of videos |
| Thumbnails | `GET /v1/moments/frames` runs ffmpeg per call | v1 uses `<video>` at `#t=start` as in `evals/fineart/viewer.py`; a cached thumbnail route comes later |
| Session on a collection or on chosen videos | `POST /v1/sessions` with a `collection` resource or several `file` resources | none |
| Citations to moments | agent is told to cite `<video_id>@<start>-<end>` | Studio only links `mm:ss` today. Studio work |
| Watched or caption only | tool calls carry `video_id`, `start_time`, `end_time` | derived in the Studio from the run's tool calls |

## Engine changes (small, do first)

**E1. Estimate without side effects.** Add `POST /v1/imports/estimate`. Body: `uri`,
`glob`, `limit`, `options`, and a full `index` config (embedding keys allowed, because
nothing is saved). Returns `estimate`, `counts.listed`, total duration, and a `preview`:
the metadata keys found and up to 50 distinct values per key with counts (cameras,
tasks), plus the detected format (for example `lerobot v2.1`). No import record is
written. Reuses `ImportRunner.start`'s listing and `estimate()`.

**E2. Collection video listing for a table.** Extend `GET /v1/collections/{id}/videos`
with `index_stages`, `index_error`, `index_timings.total`, `import_id`; add `offset`,
`limit`, `index_status` and a `q` filter on filename; return `has_more`. Add
`stage_timings` (median seconds per stage over ready videos) to the collection view.

**E3. Capabilities.** Add `search: {rerank_available: bool}` and the list of segmenters
and embedding models (from `registry.py` and `embedding_models.json`) to a
`GET /v1/index/capabilities` route, so the recipe form and the rerank toggle show only
what this engine can run.

**E4. Known index bugs the UI would expose.** Already diagnosed, not yet fixed:
a failed caption call fails the whole video; a timeout stores an empty `index_error`;
the transcribe stage stays `processing` when captioning fails. Fix these before the
Collection screen ships, because that screen shows stage status and error text.

Tests: extend `tests/test_video_index.py` for E1 to E4.

## Studio changes

All paths are under `ambient/studio/console/`.

### S1. Plumbing

- `lib/ambient/engine.ts`: typed functions for collections, imports, estimate, search,
  moments, segments, capabilities; `createSession` gains a scope argument
  (`{videoId}` | `{collectionId}` | `{videoIds}`) and sends `resources`.
- `app/api/ambient/…`: proxy routes for the above, same sign-in check as
  `files/route.ts`. The engine key stays server-side.
- New route group `app/(library)/` with its own layout: the sidebar without
  `ChatShell` (today `(chat)/layout.tsx` always mounts the chat shell).
- `components/chat/app-sidebar.tsx`: add Library and Search items under New chat.
- Add the shadcn primitives that are missing: `tabs`, `table`, `checkbox`, `progress`,
  `toggle-group`.

### S2. Library and Collection (mockups 1 and 3)

- `/library`: collection cards and recent imports. SWR, refreshed every 5 s while any
  collection has pending videos.
- `/library/[id]`: tabs Videos, Search, Recipe, Imports. Videos tab: progress summary,
  filterable paged table with stage chips, error text and Retry (`reindex` with
  `file_ids`), "Retry failed", and Cancel on a running import.
- Clicking a video opens a sheet with its segment timeline, captions and transcript
  (`/files/{id}/segments`, `/transcript`).
- Recipe tab: read-only summary plus Edit, which reuses the recipe form from S3 and
  warns that pinned changes re-index everything, with the estimate.

### S3. New collection (mockup 2)

- `/library/new`: name, source, recipe, review.
- Sources in v1: Upload (existing upload route with `collection_id`), YouTube, Hugging
  Face and LeRobot, S3 or R2 using credentials already configured on the engine,
  server folder.
- Recipe form: three presets that fill the four stage rows; options come from E3.
- Review panel calls E1 as the form changes (debounced) and shows count, time and
  cost. "Create and start indexing" creates the collection, then the import with
  `max_cost_usd` set to the shown estimate plus 20%.
- "Add videos" on a collection opens the same source step without the recipe.

### S4. Search (mockup 4)

- `/search?collection=…&q=…`, also the Search tab of a collection. State lives in the
  URL so a search can be shared and reloaded.
- Filters built from the collection's video metadata; fold-views toggle sets
  `group_by` to a key the user picks (default `episode_index` when present); rerank
  toggle only when E3 says it is available.
- Result cards and the preview panel (clip looping inside the moment, neighbour
  segments, metadata, switch camera when the result has other views).
- Select moments, then "Ask the agent about these" (opens a chat scoped to those
  videos with the moment ids in the first message) or "Export JSON".
- `evals/fineart/viewer.py` stays as an eval tool; it is not removed.

### S5. Agent session on a collection (mockup 5)

- DB: migration adding `Chat.collectionId` and `Chat.scopeVideoIds`.
  `lib/ambient/chat-video.ts` becomes a scope resolver.
- `lib/ai/ambient-provider.ts` and the chat route pass the scope through to
  `createSession`.
- Entry points: "Ask the agent" on a collection, on search selections, and a
  collection choice in the new-chat empty state next to the video picker.
- `components/chat/evidence-stage.tsx` replaces `VideoStage` when the chat has a
  collection or several videos: one player, the video's segment strip, the index
  caption, a camera toggle, and the "moments in this answer" strip.
- `components/chat/seek.ts`: parse `<video_id>@<start>-<end>` into chips, and extend
  the seek event to carry `{videoId, start, end}`. Single-video chats keep `mm:ss`.
- `components/chat/message.tsx`: a `search_moments` tool card (query, count, first
  clips) in place of the generic tool block; other tools unchanged.
- Watched or caption only: a cited moment counts as watched when a `focus_clip`,
  `grab_frames` or `search_clip` call in the same run overlaps it on the same video.
- "Narrow to some videos" starts a new chat with a `videoIds` scope. A session's scope
  is fixed when it is created, so it cannot be changed in place.

### S6. Finish

Empty and error states, phone widths, dark theme, Playwright tests for the three
flows (create and index, search, ask), and a check that the replay gallery and
single-video chats are unchanged.

## Order and size

| Step | Size | Depends on |
|---|---|---|
| E1 to E4 engine changes | medium | none |
| S1 plumbing | small | none (can start alongside E) |
| S2 Library and Collection | medium | S1, E2, E4 |
| S3 New collection | medium | S1, E1, E3 |
| S4 Search | medium | S1 |
| S5 Agent session | large | S1, S4 for the entry point |
| S6 Finish | small | all |

S2, S3 and S4 touch separate routes and can be built in parallel after S1. S5 changes
the chat path (provider, DB, message rendering) and is the riskiest step, given the
streaming and resume behaviour recorded for the Studio.

## Checking each step

Run the Studio against the eval engine on `:8097`, which already holds the 240-video
FineART index. Search and reading cost nothing except one query embedding per search.
S3 is checked with a `dry_run` and a 2-video import. S5 needs agent runs: a few cents
each on the current model.

## Not in v1

Pause and resume of indexing, search across all collections, a cached thumbnail
route, filter counts computed by the engine, entering bucket credentials in the UI,
changing a session's scope after it starts.
