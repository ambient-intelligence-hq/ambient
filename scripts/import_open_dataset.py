"""Import an open dataset as a collection, cost first.

    uv run python scripts/import_open_dataset.py list
    uv run python scripts/import_open_dataset.py estimate blender-open-movies --uri file:///data/blender
    uv run python scripts/import_open_dataset.py import   blender-open-movies --uri file:///data/blender --max-cost-usd 5
    uv run python scripts/import_open_dataset.py status   blender-open-movies
    uv run python scripts/import_open_dataset.py publish  blender-open-movies --checked

It talks to a running engine (AMBIENT_URL, default http://127.0.0.1:8080; key in
AMBIENT_API_KEY or API_KEY). ``estimate`` saves nothing and costs nothing.
``import`` needs --max-cost-usd: the engine refuses the import when its own
estimate is higher. The collection is created private, with the licence,
attribution and source from datasets/open_datasets.json; ``publish`` makes it
public and refuses while videos are still indexing or failed, or without
--checked (you have looked at the results and the licence).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Optional

MANIFEST = Path(__file__).resolve().parents[1] / "datasets" / "open_datasets.json"


class Engine:
    def __init__(self, url: str, key: str) -> None:
        self.url, self.key = url.rstrip("/") + "/v1", key

    def call(self, method: str, path: str, body: Optional[dict] = None) -> Any:
        req = urllib.request.Request(self.url + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"x-api-key": self.key, "content-type": "application/json",
                                              "x-ambient-source": "api"})
        try:
            with urllib.request.urlopen(req, timeout=600) as r:
                return json.load(r)
        except urllib.error.HTTPError as exc:
            raise SystemExit(f"{method} {path} -> {exc.code}: {exc.read().decode(errors='replace')[:500]}")
        except urllib.error.URLError as exc:
            raise SystemExit(f"cannot reach the engine at {self.url}: {exc.reason}")


def load_manifest(path: Path = MANIFEST) -> dict[str, dict]:
    return {d["id"]: d for d in json.loads(path.read_text())["datasets"]}


def dataset(manifest: dict[str, dict], dataset_id: str) -> dict:
    if dataset_id not in manifest:
        raise SystemExit(f"unknown dataset {dataset_id!r}; known: {', '.join(manifest)}")
    return manifest[dataset_id]


def collection_body(d: dict) -> dict:
    """What the collection says about itself. Always private to start with."""
    return {"name": d["name"], "visibility": "private", "description": d["description"],
            "licence": d["licence"], "attribution": d["attribution"], "source_url": d["source_url"],
            "sample_questions": d.get("sample_questions") or []}


def import_body(args: argparse.Namespace, collection_id: Optional[str] = None) -> dict:
    body: dict[str, Any] = {"uri": args.uri}
    if collection_id:
        body["collection_id"] = collection_id
    for key in ("glob", "limit"):
        if getattr(args, key, None) is not None:
            body[key] = getattr(args, key)
    if getattr(args, "options", None):
        body["options"] = json.loads(args.options)
    return body


def find_collection(engine: Engine, name: str) -> Optional[dict]:
    return next((c for c in engine.call("GET", "/collections")["data"] if c.get("name") == name), None)


def publish_blockers(d: dict, collection: dict, imports: list[dict], checked: bool) -> list[str]:
    """Why this collection should not be made public yet (empty = go ahead)."""
    why = []
    if d.get("blocked"):
        why.append(f"dataset is blocked: {d['blocked']}")
    if not (collection.get("licence") or "").strip():
        why.append("the collection has no licence recorded")
    mine = [i for i in imports if i.get("collection_id") == collection.get("id")]
    if not sum(int((i.get("counts") or {}).get("indexed") or 0) for i in mine):
        why.append("nothing has been imported into it")
    for i in mine:
        c = i.get("counts") or {}
        if i.get("status") == "running" or c.get("indexing"):
            why.append(f"import {i['id']} is still running ({c.get('indexing', 0)} videos indexing)")
        if c.get("failed") or c.get("failed_to_queue"):
            why.append(f"import {i['id']} has {c.get('failed', 0) + c.get('failed_to_queue', 0)} failed videos")
    if not checked:
        why.append("pass --checked once you have looked at search results and read the licence")
    return why


def cmd_list(_engine: Engine, manifest: dict[str, dict], _args) -> None:
    for d in manifest.values():
        flags = []
        if d.get("blocked"):
            flags.append(f"BLOCKED: {d['blocked']}")
        if d.get("needs"):
            flags.append("needs " + ", ".join(f"#{n}" for n in d["needs"]))
        print(f"{d['id']:<22} {d['name']:<26} {d['licence'] or '-':<40} {'; '.join(flags)}")
        if d.get("uri_hint"):
            print(f"{'':<22} source: {d['uri_hint']}")


def cmd_estimate(engine: Engine, manifest: dict[str, dict], args) -> None:
    dataset(manifest, args.dataset)
    out = engine.call("POST", "/imports/estimate", import_body(args))
    est = out["estimate"]
    print(f"{out['counts']['listed']} videos, {est['duration_s'] / 3600:.1f} h, estimated ${est['cost_usd']:.3f}")
    print("  " + ", ".join(f"{k} ${v}" for k, v in est["breakdown"].items()))
    print("  " + est["assumptions"])


def cmd_import(engine: Engine, manifest: dict[str, dict], args) -> None:
    d = dataset(manifest, args.dataset)
    if d.get("blocked"):
        raise SystemExit(f"{d['id']} is blocked: {d['blocked']}")
    col = find_collection(engine, d["name"]) or engine.call("POST", "/collections", collection_body(d))
    body = {**import_body(args, col["id"]), "max_cost_usd": args.max_cost_usd}
    rec = engine.call("POST", "/imports", body)
    est = (rec.get("estimate") or {}).get("cost_usd")
    if rec.get("status") == "refused":
        raise SystemExit(f"refused: estimate ${est} is over --max-cost-usd ${args.max_cost_usd}. Nothing was queued.")
    print(f"import {rec['id']} started into {col['id']} (private): {rec['counts']['listed']} videos, estimate ${est}")
    print(f"follow it with: status {d['id']}")


def cmd_status(engine: Engine, manifest: dict[str, dict], args) -> None:
    d = dataset(manifest, args.dataset)
    col = find_collection(engine, d["name"])
    if col is None:
        raise SystemExit("no collection yet: run import first")
    print(f"{col['id']} {col['name']} [{col.get('visibility')}]")
    for i in engine.call("GET", "/imports")["data"]:
        if i.get("collection_id") == col["id"]:
            print(f"  {i['id']} {i['status']}: {json.dumps(i.get('counts') or {})}")


def cmd_publish(engine: Engine, manifest: dict[str, dict], args) -> None:
    d = dataset(manifest, args.dataset)
    col = find_collection(engine, d["name"])
    if col is None:
        raise SystemExit("no collection yet: run import first")
    why = publish_blockers(d, col, engine.call("GET", "/imports")["data"], args.checked)
    if why:
        raise SystemExit("not publishing:\n  - " + "\n  - ".join(why))
    engine.call("PATCH", f"/collections/{col['id']}", {"visibility": "public"})
    print(f"{col['id']} is now public")


def main(argv: Optional[list[str]] = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    for name in ("estimate", "import"):
        p = sub.add_parser(name)
        p.add_argument("dataset")
        p.add_argument("--uri", required=True, help="where the videos are (file://, s3://, hf://, lerobot://)")
        p.add_argument("--glob")
        p.add_argument("--limit", type=int)
        p.add_argument("--options", help="connector options as JSON, e.g. '{\"camera\": \"exterior_1\"}'")
        if name == "import":
            p.add_argument("--max-cost-usd", type=float, required=True,
                           help="refuse the import when the engine's estimate is higher")
    for name in ("status", "publish"):
        p = sub.add_parser(name)
        p.add_argument("dataset")
        if name == "publish":
            p.add_argument("--checked", action="store_true")
    args = ap.parse_args(argv)
    engine = Engine(os.environ.get("AMBIENT_URL", "http://127.0.0.1:8080"),
                    os.environ.get("AMBIENT_API_KEY") or os.environ.get("API_KEY") or "dev-token")
    {"list": cmd_list, "estimate": cmd_estimate, "import": cmd_import,
     "status": cmd_status, "publish": cmd_publish}[args.cmd](engine, load_manifest(), args)


if __name__ == "__main__":
    main(sys.argv[1:])
