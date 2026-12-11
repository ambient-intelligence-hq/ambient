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
| `POST` | `/v1/jobs/runs/{id}/pause` | Stop taking new items; items in flight finish. |
| `POST` | `/v1/jobs/runs/{id}/resume` | Carry on. `{"budget_usd"}` raises the budget first. |
| `POST` | `/v1/jobs/runs/{id}/cancel` | End the run. |
| `GET` | `/v1/jobs/runs/{id}/compare/{other}` | Videos both runs finished whose outputs differ. |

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
