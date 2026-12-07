"""Compare rerankers on q01-q07 over an existing run's index.

    uv run --no-project --with httpx python rerank_eval.py runs/ablation/text [off decisions_text decisions]

For each variant it sets the collection's rerank_provider (no re-index), runs the
seven searches with k=10 and scores plain P@10 (hits/10) and recall@10 against
the episodes that run indexed. Writes <run>/rerank.json.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import httpx

from score import _matches

HERE = Path(__file__).parent
BASE, KEY = "http://127.0.0.1:8097", "dev-token"


def main() -> None:
    run_dir = Path(sys.argv[1])
    variants = sys.argv[2:] or ["off", "decisions_text", "decisions"]
    run = json.loads((run_dir / "run.json").read_text())
    eps = set(run["episodes"])
    queries = [q for q in json.loads((HERE / "subset" / "queries.json").read_text())["queries"] if q["kind"] == "search"]
    c = httpx.Client(base_url=BASE, headers={"x-api-key": KEY}, timeout=600)
    out = {}
    for v in variants:
        if v != "off":
            r = c.patch(f"/v1/collections/{run['collection_id']}", json={"index": {"rerank_provider": v}})
            r.raise_for_status()
        rows, cost, secs = {}, 0.0, 0.0
        for q in queries:
            spans = [s for s in q["ground_truth"]["spans"] if s["episode_index"] in eps]
            t0 = time.time()
            r = c.post("/v1/search", json={"query": q["query"], "collection_id": run["collection_id"], "k": 10,
                                           "rerank": v != "off"})
            r.raise_for_status()
            secs += time.time() - t0
            data = r.json()["data"][:10]
            cost += sum((m.get("why") or {}).get("rerank_cost_usd", 0) for m in data)
            ms = [{"episode_index": (m.get("metadata") or {}).get("episode_index"), "start": m["start"], "end": m["end"]}
                  for m in data]
            hits = [any(_matches(m, s) for s in spans) for m in ms]
            found = {j for m in ms for j, s in enumerate(spans) if _matches(m, s)}
            rows[q["id"]] = {"p@10": sum(hits) / 10, "r@10": len(found) / max(1, len(spans)),
                             "reranked": any("rerank_score" in (m.get("why") or {}) for m in data)}
        p = sum(x["p@10"] for x in rows.values()) / len(rows)
        rr = sum(x["r@10"] for x in rows.values()) / len(rows)
        out[v] = {"p@10": p, "r@10": rr, "cost_usd": cost, "search_s": secs, "queries": rows}
        print(f"{v:<15} P@10={p:.2f}  R@10={rr:.2f}  cost=${cost:.4f}  {secs:.0f}s  "
              + " ".join(f"{x['p@10']:.1f}{'' if x['reranked'] or v == 'off' else '!'}" for x in rows.values()), flush=True)
    c.patch(f"/v1/collections/{run['collection_id']}", json={"index": {"rerank_provider": None}})
    (run_dir / "rerank.json").write_text(json.dumps(out, indent=1))


if __name__ == "__main__":
    main()
