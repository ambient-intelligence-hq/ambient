"""Pick the Tempora-1 instruction for FineART by step F1 against the subtask labels.

    uv run --no-project --with httpx python tune_instruction.py [n_tasks]

Uses a few short episodes (<= 3 min, one call each, cam_high), one per task,
never the episodes q09 is scored on. Kept small on purpose: each call is
about 30 s of H200 time.
Writes runs/tune_instruction.json.
"""
from __future__ import annotations

import concurrent.futures as cf
import json
import sys
import time
from pathlib import Path

from score import score_segments
from tempora_client import TemporaClient

HERE = Path(__file__).parent
EPISODES = [json.loads(l) for l in open(HERE / "subset" / "episodes.jsonl")]

FIELDS = ["caption"]
CANDIDATES = {
    # Matches FineART's unit: one object handled from reach to release, plus homing.
    "per_object": ("One segment per object the robot handles, from reaching for it until it is released in its "
                   "new place. Folding, rolling, inserting, wrapping, opening or closing an item is one segment. "
                   "End with a segment for returning the arms to the home position."),
    "per_object_rules": ("Segment the video into the robot's subtasks.\n"
                         "- One segment per object handled: reach, grasp, move and place it are a single segment.\n"
                         "- Folding, rolling, inserting, wrapping, opening or closing an item is one segment.\n"
                         "- Do not split grasp adjustments or small repositioning into their own segments.\n"
                         "- The last segment is the arms returning to the home position.\n"
                         "- Segments are contiguous and cover the whole video."),
}


TUNE_TASKS = ["Place and stack bowls onto a shelf", "Sort silverware by color (type)",
              "Pick and placing Produce into tupperware", "Roll bandage", "Insert USB", "Screw lightbulb"]


def pick_episodes(n: int) -> list[dict]:
    q09 = {e["task"]: e["episode_index"] for e in reversed(EPISODES)}   # q09 scores the first episode per task
    seen, out = set(), []
    for e in EPISODES:
        if (e["task"] in TUNE_TASKS and e["task"] not in seen and e["episode_index"] != q09[e["task"]]
                and e["duration_s"] <= 180 and e["subtasks"]):
            seen.add(e["task"])
            out.append(e)
    return out[:n]


def main() -> None:
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 6
    eps = pick_episodes(n)
    client = TemporaClient()
    jobs = [(name, e) for name in CANDIDATES for e in eps]

    def run(job):
        name, e = job
        path = str(HERE / "data" / e["videos"]["cam_high"])
        t0 = time.time()
        try:
            res = client.chunk(path, CANDIDATES[name], task=e["task"], fields=FIELDS)
            return name, e, res, time.time() - t0, None
        except Exception as exc:  # noqa: BLE001
            return name, e, None, time.time() - t0, str(exc)

    results: dict[str, dict] = {k: {"pred": {}, "gt": {}, "secs": [], "errors": [], "samples": {}} for k in CANDIDATES}
    with cf.ThreadPoolExecutor(4) as pool:   # the endpoint serves 4 concurrent inputs on one GPU
        for name, e, res, secs, err in pool.map(run, jobs):
            r, ep = results[name], str(e["episode_index"])
            r["gt"][ep] = [{"start": s["start"], "end": s["end"]} for s in e["subtasks"]]
            r["secs"].append(secs)
            if err:
                r["errors"].append({"episode": ep, "error": err})
                continue
            r["pred"][ep] = [{"start": float(c["start"]), "end": float(c["end"]),
                              "label": c.get("label"), "caption": (c.get("metadata") or {}).get("caption", c.get("caption"))}
                             for c in res["chunks"]]
            r["samples"][ep] = {"task": e["task"], "stats": res.get("stats"),
                                "labels": [s["text"] for s in e["subtasks"]], "chunks": r["pred"][ep]}
            print(f"{name:<17} ep {ep:>6}  {len(r['pred'][ep]):>3} chunks vs {len(e['subtasks']):>3} labels  {secs:5.1f}s",
                  flush=True)

    summary = {}
    print()
    for name, r in results.items():
        s = score_segments({"episodes": r["pred"]}, {"episodes": r["gt"]})
        s3 = score_segments({"episodes": r["pred"]}, {"episodes": r["gt"]}, thr=0.3)
        summary[name] = {"f1@0.5": s["f1"], "f1@0.3": s3["f1"], "precision@0.5": s["precision"],
                         "recall@0.5": s["recall"], "predicted": s["predicted_steps"], "labelled": s["labelled_steps"],
                         "errors": len(r["errors"]), "mean_call_s": sum(r["secs"]) / len(r["secs"])}
        print(f"{name:<17} F1@0.5={s['f1']:.3f}  F1@0.3={s3['f1']:.3f}  P={s['precision']:.2f}  R={s['recall']:.2f}  "
              f"steps {s['predicted_steps']}/{s['labelled_steps']}  errors={len(r['errors'])}")
    out = HERE / "runs" / "tune_instruction.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps({"candidates": CANDIDATES, "fields": FIELDS, "summary": summary,
                               "results": results}, indent=1))
    print("wrote", out)


if __name__ == "__main__":
    main()
