"""Build the soft ground truth for the ten FineART evaluation queries.

    python build_ground_truth.py        # reads subset/episodes.jsonl, writes subset/queries.json

"Soft" because it is derived from FineART's human subtask labels by text rules,
not labelled per query. A regex can miss a paraphrase, and a label names the
goal of a span rather than everything visible in it. Treat scores as a guide
and review the top results by eye (see README.md).
"""
from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from pathlib import Path

HERE = Path(__file__).parent
EPISODES = [json.loads(l) for l in open(HERE / "subset" / "episodes.jsonl")]

# One representative episode per task for the step-breakdown query: the first
# by episode index, so it is stable.
_first: dict[str, dict] = {}
for _e in EPISODES:
    _first.setdefault(_e["task"], _e)

# --- Search queries: the answer is a set of labelled spans -------------------
SEARCH = [
    # id, query text, regex over the subtask label, optional task restriction, what it probes
    ("q01", "inserting a USB cable into a charger adapter", r"insert.*(usb|charger) cable.*charger adapter", None,
     "precise insertion, small objects"),
    ("q02", "stacking one bowl on top of another", r"stack.*bowl", None,
     "common pick-and-place action"),
    ("q03", "hanging a wrench on the peg board", r"hang.*wrench", None,
     "tool use; distinguishing one tool among several"),
    ("q04", "closing a zip bag", r"close.*zip", None,
     "short deformable-object action"),
    ("q05", "putting a strawberry into a blue bin", r"strawberry.*blue bin", None,
     "fine-grained attributes: object and container colour"),
    ("q06", "the robot returns both arms to the home position", r"return to home", None,
     "episode phase rather than an object; one answer per episode"),
    ("q07", "the robot adjusts or repositions an object it already placed", r"^adjust", None,
     "corrections, the closest label to a retry"),
]


def spans(pattern: str, task: str | None) -> list[dict]:
    rx = re.compile(pattern, re.I)
    return [
        {"episode_index": e["episode_index"], "start": s["start"], "end": s["end"], "label": s["text"]}
        for e in EPISODES if task is None or e["task"] == task
        for s in e["subtasks"] if rx.search(s["text"])
    ]


def main() -> None:
    queries: list[dict] = []
    for qid, text, pattern, task, probes in SEARCH:
        gt = spans(pattern, task)
        queries.append({"id": qid, "kind": "search", "query": text, "probes": probes,
                        "rule": pattern, "ground_truth": {"spans": gt}})

    # q08 coverage: which tasks, how many episodes each
    counts = Counter(e["task"] for e in EPISODES)
    queries.append({"id": "q08", "kind": "counts",
                    "query": "Which tasks are in this collection, and how many episodes of each?",
                    "probes": "metadata passthrough and aggregation across the whole collection",
                    "ground_truth": {"counts": dict(counts)}})

    # q09 step breakdown for one episode per task
    queries.append({"id": "q09", "kind": "segments",
                    "query": "List the steps of this episode in order, with start and end times.",
                    "probes": "segmentation and captioning end to end, per episode",
                    "ground_truth": {"episodes": {
                        str(e["episode_index"]): [
                            {"start": s["start"], "end": s["end"], "label": s["text"]} for s in e["subtasks"]]
                        for e in _first.values()}}})

    # q10 cross-episode reasoning: which bandage episodes open the zip bag
    task = "Roll bandage"
    with_remove = sorted(e["episode_index"] for e in EPISODES
                         if e["task"] == task and any(re.search(r"open.*zip", s["text"], re.I) for s in e["subtasks"]))
    queries.append({"id": "q10", "kind": "episode_set",
                    "query": "In the 'Roll bandage' task, in which episodes does the robot open the zip bag "
                             "itself, rather than start with it already open?",
                    "probes": "search plus inspection across episodes, then a set answer",
                    "scope": {"task": task, "episodes": sorted(e["episode_index"] for e in EPISODES if e["task"] == task)},
                    "ground_truth": {"episodes": with_remove}})

    out = HERE / "subset" / "queries.json"
    out.write_text(json.dumps({"dataset": "lerobot/FineART", "episodes": len(EPISODES), "queries": queries}, indent=1))
    for q in queries:
        g = q["ground_truth"]
        if q["kind"] == "search":
            by_task = defaultdict(int)
            ep_task = {e["episode_index"]: e["task"] for e in EPISODES}
            for s in g["spans"]:
                by_task[ep_task[s["episode_index"]]] += 1
            size = f"{len(g['spans'])} spans in {len({s['episode_index'] for s in g['spans']})} episodes, tasks={dict(by_task)}"
        elif q["kind"] == "counts":
            size = f"{len(g['counts'])} tasks"
        elif q["kind"] == "segments":
            size = f"{len(g['episodes'])} episodes, {sum(len(v) for v in g['episodes'].values())} steps"
        else:
            size = f"{len(g['episodes'])} of {len(q['scope']['episodes'])} episodes"
        print(q["id"], q["kind"], "|", q["query"][:60], "|", size)


if __name__ == "__main__":
    main()
