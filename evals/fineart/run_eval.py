"""Run the FineART evaluation end to end against an Ambient server.

    uv run --no-project --with httpx python run_eval.py --base-url http://127.0.0.1:8080 [options]
    python score.py runs/<run>/predictions.json

Stages (all by default; pick with --stages):
  ingest   create the collection, import the subset through POST /v1/imports
           (lerobot:// local root; dry run first, refused above --max-cost),
           wait until it completes
  search   q01-q07 through POST /v1/search
  segments q09 from the pipeline's own level-0 segments (cam_high)
  agent    q08 and q10 through sessions over the collection
  tempora  q09 straight from the Tempora endpoint, bypassing the server
           (a reference point for the pipeline's own segmentation)

The REST calls follow docs/video-index-runbook.md (section 3).
Source openrouter_env.sh in the server's shell first. Anything the server does not
implement yet fails loudly at that stage; the other stages still run.

Configuration this run is meant for (override with flags or AMBIENT_* env):
  segmenter   Tempora-1 on Modal, instruction TEMPORA_INSTRUCTION below, thinking off
  embedding   google/gemini-embedding-2 via OpenRouter, frames as images (not video)
  agent       deepseek/deepseek-v4.1-flash via OpenRouter (the server's AGENT_MODEL)
"""
from __future__ import annotations

import argparse
import json
import os
import re
import time
from datetime import datetime
from pathlib import Path

import httpx

HERE = Path(__file__).parent
EPISODES = [json.loads(l) for l in open(HERE / "subset" / "episodes.jsonl")]
QUERIES = {q["id"]: q for q in json.loads((HERE / "subset" / "queries.json").read_text())["queries"]}

# Chosen by tune_instruction.py on 6 short episodes outside q09 and outside
# Tempora's own FineART selection: step F1@0.5 = 0.89 (0.88 for a one-line
# version). An earlier 12-episode run had WGO's pick/place prompt at 0.41: it
# splits every pick from its place, twice as fine as FineART's labels.
TEMPORA_INSTRUCTION = (
    "Segment the video into the robot's subtasks.\n"
    "- One segment per object handled: reach, grasp, move and place it are a single segment.\n"
    "- Folding, rolling, inserting, wrapping, opening or closing an item is one segment.\n"
    "- Do not split grasp adjustments or small repositioning into their own segments.\n"
    "- The last segment is the arms returning to the home position.\n"
    "- Segments are contiguous and cover the whole video."
)
TEMPORA_FIELDS = ["caption"]

INDEX_CONFIG = {
    "segmenter": "tempora_modal",              # SEGMENTER_BASE_URL / SEGMENTER_API_KEY point at the Modal app
    "segment_instruction": TEMPORA_INSTRUCTION,
    "segment_thinking": False,
    "segment_fields": TEMPORA_FIELDS,
    "transcribe": False,                       # FineART has no audio
    "embedding_provider": "openai",            # OpenRouter's OpenAI-compatible /embeddings
    "embedding_model": "google/gemini-embedding-2",
    "embedding_input": "frames",               # frames as image parts, not a video part (~45x cheaper)
}

ANSWER_FORMATS = {
    "counts": 'End with a ```json block of the form {"counts": {"<task name>": <episodes>, ...}}.',
    "segments": 'End with a ```json block of the form {"steps": [{"start": <s>, "end": <s>, "label": "<step>"}, ...]}.',
    "episode_set": 'End with a ```json block of the form {"episodes": [<episode_index>, ...]}.',
}


class Api:
    def __init__(self, base_url: str, api_key: str):
        self.http = httpx.Client(base_url=base_url.rstrip("/"), timeout=300.0,
                                 headers={"x-api-key": api_key, "Authorization": f"Bearer {api_key}"})

    def __call__(self, method: str, path: str, **kw) -> dict:
        r = self.http.request(method, path, **kw)
        if r.status_code >= 400:
            raise RuntimeError(f"{method} {path} -> {r.status_code}: {r.text[:400]}")
        return r.json()


# --- ingest -------------------------------------------------------------------

def pick_episodes(per_task: int | None) -> list[int]:
    """All episodes, or per_task per task with q09's scored episode always first."""
    if not per_task:
        return [e["episode_index"] for e in EPISODES]
    q09 = {int(x) for x in QUERIES["q09"]["ground_truth"]["episodes"]}
    out: dict[str, list[int]] = {}
    for e in sorted(EPISODES, key=lambda e: (e["episode_index"] not in q09, e["episode_index"])):
        lst = out.setdefault(e["task"], [])
        if len(lst) < per_task:
            lst.append(e["episode_index"])
    return sorted(x for v in out.values() for x in v)


def ingest(api: Api, run: dict, cameras: list[str], max_cost: float, limit: int | None = None,
           per_task: int | None = None) -> None:
    if not run.get("collection_id"):
        col = api("POST", "/v1/collections", json={"name": run["name"], "index": run["index_config"]})
        run["collection_id"] = col["id"]
    run["episodes"] = pick_episodes(per_task)[:limit]
    body = {"uri": f"lerobot://{(HERE / 'data').resolve()}", "collection_id": run["collection_id"],
            "options": {"episodes": run["episodes"], "cameras": cameras}}
    est = api("POST", "/v1/imports", json={**body, "dry_run": True})
    run["estimate"] = est.get("estimate")
    print(f"estimate: {json.dumps(est.get('estimate'))}  listed={est.get('counts', {}).get('listed')}", flush=True)
    cost = (est.get("estimate") or {}).get("cost_usd") or 0
    if cost > max_cost:
        raise RuntimeError(f"estimate ${cost:.2f} is over --max-cost ${max_cost:.2f}; nothing imported")
    imp = api("POST", "/v1/imports", json={**body, "dry_run": False, "max_cost_usd": max_cost})
    run["import_id"], t0 = imp["id"], time.time()
    while True:
        imp = api("GET", f"/v1/imports/{run['import_id']}")
        c = imp.get("counts", {})
        print(f"  {imp.get('status')}: indexed {c.get('indexed', 0)}/{c.get('listed', '?')} "
              f"failed {c.get('failed', 0)}  ({time.time() - t0:.0f}s)", flush=True)
        if imp.get("status") in ("completed", "failed", "cancelled"):
            break
        time.sleep(20)
    run["import"] = imp
    run["ingest_s"] = round(time.time() - t0, 1)


def _episode_of(m: dict) -> int | None:
    md = m.get("metadata") or {}
    return int(md["episode_index"]) if "episode_index" in md else None


# --- search: q01-q07 -----------------------------------------------------------

def search(api: Api, run: dict, preds: dict, camera: str | None) -> None:
    usage = run.setdefault("search_usage", {})
    for qid, q in QUERIES.items():
        if q["kind"] != "search":
            continue
        body = {"query": q["query"], "collection_id": run["collection_id"], "k": 10, "rerank": False}
        if camera:
            body["filter"] = {"camera": camera}
        res = api("POST", "/v1/search", json=body)
        moments = []
        for m in res.get("data", []):
            ep = _episode_of(m)
            if ep is not None:
                moments.append({"episode_index": ep, "start": float(m["start"]), "end": float(m["end"]),
                                "camera": (m.get("metadata") or {}).get("camera"),
                                "moment_id": m.get("moment_id"), "label": m.get("label")})
        preds[qid] = {"moments": moments}
        usage[qid] = res.get("usage")
        print(f"{qid}: {len(moments)} moments", flush=True)


# --- agent: q08-q10 ------------------------------------------------------------

def _json_tail(text: str) -> dict:
    blocks = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    for b in reversed(blocks):
        try:
            return json.loads(b)
        except json.JSONDecodeError:
            continue
    return {}


def _ask(api: Api, resources: list[dict], question: str, timeout_s: float) -> dict:
    s = api("POST", "/v1/sessions", json={"resources": resources})
    sid = s["id"]
    for _ in range(300):
        if api("GET", f"/v1/sessions/{sid}")["status"] == "idle":
            break
        time.sleep(1)
    api("POST", f"/v1/sessions/{sid}/events", json={"events": [{"type": "user.message", "content": question}]})
    answer, tools, event, t0 = "", 0, None, time.time()
    with api.http.stream("GET", f"/v1/sessions/{sid}/events/stream", timeout=timeout_s) as resp:
        for line in resp.iter_lines():
            if line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:") and event:
                data = json.loads(line[5:].strip() or "{}")
                if event == "agent.tool_use":
                    tools += 1
                elif event == "agent.message":
                    answer = "".join(b.get("text", "") for b in data.get("content") or [])
                elif event == "session.status_idle":
                    break
    final = api("GET", f"/v1/sessions/{sid}")
    return {"session_id": sid, "answer": answer, "tool_calls": tools, "secs": round(time.time() - t0, 1),
            "usage": final.get("usage")}


def agent(api: Api, run: dict, preds: dict, timeout_s: float) -> None:
    """q08 and q10: the collection agent (AGENT_MODEL on the server)."""
    log = run.setdefault("agent_runs", {})
    col = [{"type": "collection", "collection_id": run["collection_id"]}]
    for qid in ("q08", "q10"):
        q = QUERIES[qid]
        r = _ask(api, col, f"{q['query']}\n\n{ANSWER_FORMATS[q['kind']]}", timeout_s)
        log[qid] = r
        j = _json_tail(r["answer"])
        preds[qid] = {"counts": j.get("counts", {})} if q["kind"] == "counts" else {"episodes": j.get("episodes", [])}
        print(f"{qid}: {r['tool_calls']} tool calls, {r['secs']}s, parsed={bool(j)}", flush=True)


def segments(api: Api, run: dict, preds: dict) -> None:
    """q09: the pipeline's own level-0 segments for each episode's cam_high video."""
    vids = api("GET", f"/v1/collections/{run['collection_id']}/videos").get("data", [])
    by_ep = {int(v["metadata"]["episode_index"]): v for v in vids
             if (v.get("metadata") or {}).get("camera") == "cam_high"}
    out = {}
    for ep in QUERIES["q09"]["ground_truth"]["episodes"]:
        v = by_ep.get(int(ep))
        if not v:
            continue
        vid = v.get("video_id") or v.get("id")
        segs = api("GET", f"/v1/files/{vid}/segments", params={"level": 0}).get("data", [])
        steps = [{"start": float(x["start"]), "end": float(x["end"]), "label": x.get("label")} for x in segs]
        # FineART labels start at the first action; drop a leading idle segment for scoring only.
        if len(steps) > 1 and re.search(r"\b(idle|still|stationary|rest(ing)?|wait(ing)?)\b", steps[0]["label"] or "", re.I):
            steps = steps[1:]
        out[ep] = steps
    preds["q09"] = {"episodes": out}
    print(f"q09: segments for {len(out)}/{len(QUERIES['q09']['ground_truth']['episodes'])} episodes", flush=True)


# --- tempora reference for q09 -------------------------------------------------

def tempora(run: dict, preds: dict) -> None:
    from tempora_client import TemporaClient
    client, out = TemporaClient(), {}
    by_ep = {str(e["episode_index"]): e for e in EPISODES}
    for ep in QUERIES["q09"]["ground_truth"]["episodes"]:
        e = by_ep[ep]
        res = client.chunk_windows(str(HERE / "data" / e["videos"]["cam_high"]), TEMPORA_INSTRUCTION,
                                   task=e["task"], fields=TEMPORA_FIELDS)
        out[ep] = [{"start": float(c["start"]), "end": float(c["end"]), "label": c.get("label")} for c in res["chunks"]]
        run.setdefault("tempora_calls", {})[ep] = res["calls"]
    preds["q09_tempora"] = {"episodes": out}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default=os.environ.get("AMBIENT_BASE_URL", "http://127.0.0.1:8080"))
    ap.add_argument("--api-key", default=os.environ.get("AMBIENT_API_KEY", ""))
    ap.add_argument("--stages", default="ingest,search,segments,agent")
    ap.add_argument("--run", help="resume an existing run directory (reuses its collection and files)")
    ap.add_argument("--cameras", default="cam_high,cam_left_wrist")
    ap.add_argument("--search-camera", default=None, help="restrict search to one camera, e.g. cam_high")
    ap.add_argument("--limit-episodes", type=int, default=None, help="import only the first N episodes (smoke test)")
    ap.add_argument("--max-cost", type=float, default=15.0, help="refuse to import above this estimate (USD)")
    ap.add_argument("--agent-timeout", type=float, default=900)
    ap.add_argument("--episodes-per-task", type=int, default=None,
                    help="import N episodes per task (q09's episode always included); for ablations")
    ap.add_argument("--index-override", default="{}", help='JSON merged into INDEX_CONFIG, e.g. {"segmenter": "fixed"}')
    args = ap.parse_args()

    run_dir = Path(args.run) if args.run else HERE / "runs" / datetime.now().strftime("%Y%m%d-%H%M%S")
    run_dir.mkdir(parents=True, exist_ok=True)
    run_path, pred_path = run_dir / "run.json", run_dir / "predictions.json"
    run = json.loads(run_path.read_text()) if run_path.exists() else {
        "name": f"fineart-eval-{run_dir.name}", "index_config": {**INDEX_CONFIG, **json.loads(args.index_override)}}
    preds = json.loads(pred_path.read_text()) if pred_path.exists() else {}
    api = Api(args.base_url, args.api_key)
    stages = args.stages.split(",")

    def save():
        run_path.write_text(json.dumps(run, indent=1))
        pred_path.write_text(json.dumps(preds, indent=1))

    for stage, fn in [("ingest", lambda: ingest(api, run, args.cameras.split(","), args.max_cost, args.limit_episodes,
                                                 args.episodes_per_task)),
                      ("search", lambda: search(api, run, preds, args.search_camera)),
                      ("segments", lambda: segments(api, run, preds)),
                      ("agent", lambda: agent(api, run, preds, args.agent_timeout)),
                      ("tempora", lambda: tempora(run, preds))]:
        if stage not in stages:
            continue
        t0 = time.time()
        try:
            fn()
            run.setdefault("stage_s", {})[stage] = round(time.time() - t0, 1)
        except Exception as exc:  # noqa: BLE001 - record and carry on with the other stages
            run.setdefault("errors", {})[stage] = str(exc)
            print(f"[{stage}] failed: {exc}", flush=True)
        save()
    print(f"\nwrote {pred_path}\nscore with: python score.py {pred_path}")


if __name__ == "__main__":
    main()
