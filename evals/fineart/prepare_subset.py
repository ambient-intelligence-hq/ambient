"""Prepare a small FineART subset for end-to-end pipeline evaluation.

Run from this directory:
    uv run --no-project --with huggingface_hub --with pyarrow --with pandas \
        python prepare_subset.py [select|labels|videos|all]

Stages
  select  pick EPISODES_PER_TASK episodes for each task in TASKS (seeded)
  labels  pull the human subtask annotations for those episodes
  videos  download the per-episode mp4s for CAMERAS

Outputs (under ./subset)
  episodes.jsonl   one row per episode: task, duration, video files, subtasks
Raw downloads land in ./data (git-ignored).
"""
from __future__ import annotations

import json
import random
import sys
from pathlib import Path

import pandas as pd
from huggingface_hub import hf_hub_download

REPO = "lerobot/FineART"
HERE = Path(__file__).parent
DATA = HERE / "data"
OUT = HERE / "subset"
SEED = 7
EPISODES_PER_TASK = 10
FPS = 30
CAMERAS = ["cam_high", "cam_left_wrist"]

# Seven everyday pick/place/sort tasks (the bulk of the dataset) and five
# contact-rich ones (deformables, insertion, cables, tools).
TASKS = [
    "Place and stack bowls onto a shelf",
    "Sort flowers into vase by color",
    "Pick and place plate/cup/fork/spoon on tray",
    "Pick and placing Produce into tupperware",
    "Sort silverware by color (type)",
    "Pick & Place candle stick holders",
    "Hang tools onto peg board",
    "Fold microfiber towels",
    "Roll bandage",
    "Screw lightbulb",
    "Insert USB",
    "Ziptie cables",
]

EP_META = "meta/episodes/chunk-000/file-000.parquet"


def _get(path: str) -> Path:
    return Path(hf_hub_download(REPO, path, repo_type="dataset", local_dir=DATA))


def select() -> pd.DataFrame:
    cols = ["episode_index", "tasks", "length", "subtask_count", "data/chunk_index", "data/file_index"]
    for cam in CAMERAS:
        cols += [f"videos/observation.images.{cam}/chunk_index", f"videos/observation.images.{cam}/file_index"]
    e = pd.read_parquet(_get(EP_META), columns=cols)
    e["task"] = e["tasks"].str[0]
    # Never evaluate on episodes Tempora-1 saw: drop all of its FineART selection.
    excl = OUT / "exclude_episodes.json"
    if excl.exists():
        e = e[~e.episode_index.isin(set(json.loads(excl.read_text())["episodes"]))]
    rng = random.Random(SEED)
    picked = []
    for task in TASKS:
        t = e[(e.task == task) & (e.subtask_count > 0)]
        # Keep each task inside one data file so few label files are needed.
        best_file = t["data/file_index"].value_counts().idxmax()
        pool = sorted(t[t["data/file_index"] == best_file].episode_index.tolist())
        picked += rng.sample(pool, min(EPISODES_PER_TASK, len(pool)))
    sel = e[e.episode_index.isin(picked)].copy()
    OUT.mkdir(exist_ok=True)
    sel.drop(columns=["tasks"]).to_parquet(OUT / "selection.parquet")
    print(f"selected {len(sel)} episodes, {sel.length.sum() / FPS / 3600:.2f} h per camera, "
          f"{sel['data/file_index'].nunique()} label files")
    return sel


def labels() -> None:
    sel = pd.read_parquet(OUT / "selection.parquet")
    subtasks: dict[int, list[dict]] = {}
    for (chunk, file), grp in sel.groupby(["data/chunk_index", "data/file_index"]):
        p = _get(f"data/chunk-{chunk:03d}/file-{file:03d}.parquet")
        df = pd.read_parquet(
            p, columns=["episode_index", "frame_index", "language_persistent"],
            filters=[("episode_index", "in", grp.episode_index.tolist()), ("frame_index", "==", 0)],
        )
        for _, row in df.iterrows():
            rows = [r for r in row.language_persistent if r.get("style") == "subtask"]
            subtasks[int(row.episode_index)] = sorted(
                ({"start": float(r["timestamp"]), "text": str(r["content"]).strip()} for r in rows),
                key=lambda r: r["start"],
            )
        p.unlink()  # label files are ~116 MB each; keep only what we extracted
    with open(OUT / "episodes.jsonl", "w") as f:
        for _, r in sel.sort_values("episode_index").iterrows():
            ep = int(r.episode_index)
            dur = r.length / FPS
            subs = subtasks.get(ep, [])
            for i, s in enumerate(subs):  # segments are contiguous: end = next start
                s["end"] = subs[i + 1]["start"] if i + 1 < len(subs) else round(dur, 3)
            videos = {
                cam: "videos/observation.images.{}/chunk-{:03d}/file-{:03d}.mp4".format(
                    cam, r[f"videos/observation.images.{cam}/chunk_index"],
                    r[f"videos/observation.images.{cam}/file_index"])
                for cam in CAMERAS
            }
            f.write(json.dumps({"episode_index": ep, "task": r.task, "duration_s": round(dur, 3),
                                "videos": videos, "subtasks": subs}) + "\n")
    print(f"wrote {OUT / 'episodes.jsonl'} with {sum(len(v) for v in subtasks.values())} subtasks")


def videos() -> None:
    n = 0
    for line in open(OUT / "episodes.jsonl"):
        for path in json.loads(line)["videos"].values():
            _get(path)
            n += 1
    print(f"{n} video files present under {DATA}")


if __name__ == "__main__":
    stage = sys.argv[1] if len(sys.argv) > 1 else "all"
    if stage in ("select", "all"):
        select()
    if stage in ("labels", "all"):
        labels()
    if stage in ("videos", "all"):
        videos()
