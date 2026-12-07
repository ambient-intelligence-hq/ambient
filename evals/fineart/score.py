"""Score pipeline output against the FineART soft ground truth.

    python score.py predictions.json          # print a table, write predictions.scores.json
    python score.py --self-test               # ground truth as predictions; every score should be 1.0

predictions.json maps query id to an answer whose shape depends on the query kind:

    search       {"moments":  [{"episode_index": 522, "start": 1.9, "end": 12.0}, ...]}   ranked, best first
    counts       {"counts":   {"<task name>": 10, ...}}
    segments     {"episodes": {"522": [{"start": 0.0, "end": 9.5, "label": "..."}, ...]}}
    episode_set  {"episodes": [3101, 3107, ...]}

Camera is ignored: a moment is identified by its episode and time range.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

HERE = Path(__file__).parent
K = 10


def _inter(a: dict, b: dict) -> float:
    return max(0.0, min(a["end"], b["end"]) - max(a["start"], b["start"]))


def _iou(a: dict, b: dict) -> float:
    i = _inter(a, b)
    u = (a["end"] - a["start"]) + (b["end"] - b["start"]) - i
    return i / u if u > 0 else 0.0


def _matches(pred: dict, gt: dict) -> bool:
    """Lenient on purpose: labels are ~10 s, while indexed segments may be 45 s
    tiles or finer events. A prediction counts if it lines up with the labelled
    span (IoU >= 0.3), or covers most of it, or sits mostly inside it."""
    if pred["episode_index"] != gt["episode_index"]:
        return False
    i = _inter(pred, gt)
    pl, gl = pred["end"] - pred["start"], gt["end"] - gt["start"]
    return _iou(pred, gt) >= 0.3 or (gl > 0 and i / gl >= 0.5) or (pl > 0 and i / pl >= 0.5)


def score_search(pred: dict, gt: dict) -> dict:
    moments, spans = (pred.get("moments") or [])[:K], gt["spans"]
    hits, found, first = [], set(), None
    for rank, m in enumerate(moments, 1):
        idx = [j for j, s in enumerate(spans) if _matches(m, s)]
        hits.append(bool(idx))
        found.update(idx)
        if idx and first is None:
            first = rank
    gt_eps = {s["episode_index"] for s in spans}
    return {
        "precision@10": sum(hits) / min(K, len(spans)) if spans else 0.0,   # capped when fewer than 10 correct spans exist
        # One result can cover several labelled spans, so recall is the share of all spans found.
        "recall@10": len(found) / len(spans) if spans else 0.0,
        "mrr": 1 / first if first else 0.0,
        "episode_recall@10": len({m["episode_index"] for m, h in zip(moments, hits) if h}) / min(K, len(gt_eps)) if gt_eps else 0.0,
        "returned": len(moments),
    }


def _prf(pred: set, gt: set) -> dict:
    tp = len(pred & gt)
    p, r = (tp / len(pred) if pred else 0.0), (tp / len(gt) if gt else 0.0)
    return {"precision": p, "recall": r, "f1": 2 * p * r / (p + r) if p + r else 0.0}


def score_counts(pred: dict, gt: dict) -> dict:
    norm = lambda s: " ".join(s.lower().split())
    p = {norm(k): v for k, v in (pred.get("counts") or {}).items()}
    g = {norm(k): v for k, v in gt["counts"].items()}
    out = _prf(set(p), set(g))
    out["mean_abs_count_error"] = sum(abs(p.get(k, 0) - v) for k, v in g.items()) / len(g)
    return out


def score_segments(pred: dict, gt: dict, thr: float = 0.5) -> dict:
    """Boundary quality only: one-to-one greedy matching at IoU >= thr, pooled
    over episodes. Whether the step labels are right is a manual check."""
    tp = n_pred = n_gt = 0
    for ep, gsegs in gt["episodes"].items():
        psegs = (pred.get("episodes") or {}).get(str(ep), [])
        n_pred, n_gt = n_pred + len(psegs), n_gt + len(gsegs)
        pairs = sorted(((_iou(p, g), i, j) for i, p in enumerate(psegs) for j, g in enumerate(gsegs)), reverse=True)
        used_p, used_g = set(), set()
        for iou, i, j in pairs:
            if iou < thr:
                break
            if i not in used_p and j not in used_g:
                used_p.add(i); used_g.add(j); tp += 1
    p, r = (tp / n_pred if n_pred else 0.0), (tp / n_gt if n_gt else 0.0)
    return {"precision": p, "recall": r, "f1": 2 * p * r / (p + r) if p + r else 0.0,
            "predicted_steps": n_pred, "labelled_steps": n_gt}


def score_episode_set(pred: dict, gt: dict) -> dict:
    return _prf(set(pred.get("episodes") or []), set(gt["episodes"]))


SCORERS = {"search": score_search, "counts": score_counts, "segments": score_segments, "episode_set": score_episode_set}
HEADLINE = {"search": "precision@10", "counts": "f1", "segments": "f1", "episode_set": "f1"}


def main() -> None:
    queries = json.loads((HERE / "subset" / "queries.json").read_text())["queries"]
    if sys.argv[1:] == ["--self-test"]:
        preds = {}
        for q in queries:
            g = q["ground_truth"]
            preds[q["id"]] = {"moments": g["spans"]} if q["kind"] == "search" else g
        out_path = None
    else:
        preds = json.loads(Path(sys.argv[1]).read_text())
        out_path = Path(sys.argv[1]).with_suffix(".scores.json")
        # Ablations index a few episodes per task: score search only against those.
        run_json = Path(sys.argv[1]).parent / "run.json"
        eps = set(json.loads(run_json.read_text()).get("episodes") or []) if run_json.exists() else set()
        if eps:
            for q in queries:
                if q["kind"] == "search":
                    q["ground_truth"]["spans"] = [s for s in q["ground_truth"]["spans"] if s["episode_index"] in eps]
            print(f"search ground truth restricted to the {len(eps)} indexed episodes")
    results = {}
    for q in queries:
        s = SCORERS[q["kind"]](preds.get(q["id"], {}), q["ground_truth"])
        results[q["id"]] = {"kind": q["kind"], "query": q["query"], "answered": q["id"] in preds, **s}
        rest = "  ".join(f"{k}={v:.2f}" if isinstance(v, float) else f"{k}={v}" for k, v in s.items())
        print(f"{q['id']}  {q['kind']:<11}  {HEADLINE[q['kind']]}={s[HEADLINE[q['kind']]]:.2f}  |  {rest}")
    if "q09_tempora" in preds:   # reference: Tempora alone, outside the pipeline
        q9 = next(q for q in queries if q["id"] == "q09")
        s = score_segments(preds["q09_tempora"], q9["ground_truth"])
        results["q09_tempora"] = {"kind": "segments", "query": "q09 straight from Tempora", "answered": True, **s}
        print(f"q09_tempora  segments     f1={s['f1']:.2f}  |  reference, not part of the pipeline score")
    search = [r["precision@10"] for r in results.values() if r["kind"] == "search"]
    print(f"\nsearch mean precision@10 = {sum(search) / len(search):.2f} over {len(search)} queries; "
          f"answered {sum(r['answered'] for r in results.values())}/{len(results)}")
    if out_path:
        out_path.write_text(json.dumps(results, indent=1))
        print("wrote", out_path)


if __name__ == "__main__":
    main()
