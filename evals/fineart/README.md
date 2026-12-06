# FineART end-to-end evaluation

A small, fixed test of the whole video index pipeline (import → segment →
caption → embed → search → agent), not of any single model in it. It uses a
subset of [`lerobot/FineART`](https://huggingface.co/datasets/lerobot/FineART),
whose human-written subtask labels give a ground truth without hand labelling.

## Subset

120 episodes: 10 from each of 12 tasks, picked with a fixed seed. About 6.4
hours per camera, two cameras (`cam_high`, `cam_left_wrist`), 1,353 labelled
subtasks. Every FineART episode Tempora-1 was trained or evaluated on
(`subset/exclude_episodes.json`, 1,268 episodes) is excluded. Eleven of the
twelve tasks did appear in Tempora's training, on other episodes. Seven tasks are everyday pick/place/sort; five are contact-rich
(folding towels, rolling bandages, screwing a lightbulb, inserting USB,
zip-tying cables).

## The ten queries

| Id | Kind | Query | What it probes |
|---|---|---|---|
| q01 | search | inserting a USB cable into a charger adapter | precise insertion, small objects |
| q02 | search | stacking one bowl on top of another | a common pick-and-place action |
| q03 | search | hanging a wrench on the peg board | one tool among several |
| q04 | search | closing a zip bag | a short deformable-object action |
| q05 | search | putting a strawberry into a blue bin | object and container colour |
| q06 | search | the robot returns both arms to the home position | an episode phase, one per episode |
| q07 | search | the robot adjusts or repositions an object it already placed | corrections |
| q08 | counts | Which tasks are in this collection, and how many episodes of each? | metadata passthrough, aggregation |
| q09 | segments | List the steps of this episode in order, with times (12 episodes) | segmentation and captioning |
| q10 | episode set | In "Roll bandage", in which episodes does the robot open the zip bag itself? | search plus inspection across episodes |

q01–q07 go to search (`POST /v1/search` or `search_moments`). q08–q10 go to
the agent over the collection.

## Why the ground truth is "soft"

It is derived from the subtask labels by text rules (`build_ground_truth.py`),
so:

- A rule can miss a paraphrase, and a correct result outside the labelled
  spans counts as wrong. Read the top 10 for each search query by eye before
  trusting a low score.
- A label names the goal of a span, not everything visible in it.
- q07 relies on labels that start with "Adjust". Unlabelled corrections exist.
- q09 scores step boundaries only (IoU ≥ 0.5). Whether the step names are
  right is a manual check.

A search result counts as correct when it is in the right episode and lines up
with a labelled span: IoU ≥ 0.3, or it covers at least half of the span, or
at least half of it lies inside the span. That leniency is deliberate, since
indexed segments may be 45 s tiles while labels are about 10 s.

## Running it

```bash
# 1. Build the subset (downloads about 2 GB of video into ./data, git-ignored)
uv run --no-project --with huggingface_hub --with pyarrow --with pandas python prepare_subset.py

# 2. Build the ground truth
python build_ground_truth.py

# 3. Check the scorer: every score should be 1.00
python score.py --self-test

# 4. Score a pipeline run
python score.py predictions.json
```

`predictions.json` maps each query id to an answer; the shapes are in the
docstring of `score.py`. Moments are given as `episode_index`, `start`, `end`,
so the run script has to map each moment id back to its episode (the
connector should pass `episode_index` and `camera` through as metadata).

## Segmenter instruction (Tempora-1)

Chosen with `tune_instruction.py` on 6 short episodes, none of them scored in
q09 and none in Tempora's training data (about 12 calls, under $1 of GPU):

```text
Segment the video into the robot's subtasks.
- One segment per object handled: reach, grasp, move and place it are a single segment.
- Folding, rolling, inserting, wrapping, opening or closing an item is one segment.
- Do not split grasp adjustments or small repositioning into their own segments.
- The last segment is the arms returning to the home position.
- Segments are contiguous and cover the whole video.
```

with `metadata_fields: ["caption"]`, the episode's task as `Task:`, thinking
off. Step F1@0.5 = 0.89 against the labels. Tempora's benchmark prompt
("Separate segments for picking up and for placing each object.") scored 0.41
in an earlier run because it splits every pick from its place.

`tempora_client.py` talks to the Modal endpoint (`video-chunker` app: POST
`/chunk_async`, poll `/job/<id>`; not OpenAI-compatible). It reads
`VC_MODAL_URL` / `VC_MODAL_API_TOKEN` from `video-chunker/.env` and cuts videos
over 3 minutes into windows, since the endpoint samples at most 540 frames.

## Running the pipeline eval

```bash
uv run --no-project --with httpx python run_eval.py --base-url http://127.0.0.1:8080
python score.py runs/<timestamp>/predictions.json
```

Stages: `ingest` (collection + upload with `episode_index` / `camera` / `task`
metadata, wait for indexing), `search` (q01–q07), `agent` (q08–q10, the agent
ends each answer with a JSON block that is parsed), and the optional `tempora`
(q09 from Tempora alone, as a reference). Resume with `--run runs/<dir>`. It
follows `docs/video-index-api.md`; stages the server doesn't support yet fail
and are recorded in `run.json` while the others still run.

## Headline numbers to track

- Mean precision@10 over q01–q07.
- q09 step F1.
- q08 and q10 F1.
- Cost and wall-clock time to index the subset.
