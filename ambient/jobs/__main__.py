"""Command line for jobs.

  python -m ambient.jobs recipe save NAME --file spec.json
  python -m ambient.jobs sample save NAME --items a,b,c | --file ids.txt | --fake 50
  python -m ambient.jobs sample save NAME --collection ID_OR_NAME [--count 20] [--seed 0]
  python -m ambient.jobs run start --recipe NAME[@VERSION] --sample NAME [--concurrency 4] [--budget 1.5]
  python -m ambient.jobs work RUN_ID [--tasks N]
  python -m ambient.jobs status RUN_ID
  python -m ambient.jobs pause|resume|cancel RUN_ID
  python -m ambient.jobs compare RUN_A RUN_B

AMBIENT_JOBS_SCHEMA puts the tables in their own Postgres schema.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import sys
from pathlib import Path

import yaml

from ambient.jobs.store import JobStore
from ambient.jobs.worker import work


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m ambient.jobs")
    sub = p.add_subparsers(dest="cmd", required=True)

    recipe = sub.add_parser("recipe").add_subparsers(dest="action", required=True)
    r = recipe.add_parser("save")
    r.add_argument("name")
    r.add_argument("--file", required=True, help="JSON file with the recipe's spec")
    r = recipe.add_parser("show")
    r.add_argument("name", help="NAME or NAME@VERSION")

    sample = sub.add_parser("sample").add_subparsers(dest="action", required=True)
    s = sample.add_parser("save")
    s.add_argument("name")
    s.add_argument("--items", help="comma-separated item ids")
    s.add_argument("--file", help="text file, one item id per line")
    s.add_argument("--fake", type=int, help="make this many made-up ids, for trying the queue")
    s.add_argument("--collection", help="take videos from this collection on the engine (id or name)")
    s.add_argument("--count", type=int, help="with --collection: pick this many at random (default: all)")
    s.add_argument("--seed", type=int, default=0, help="with --count: the same seed picks the same videos")

    run = sub.add_parser("run").add_subparsers(dest="action", required=True)
    s = run.add_parser("start")
    s.add_argument("--recipe", required=True, help="NAME or NAME@VERSION (default: latest)")
    s.add_argument("--sample", required=True)
    s.add_argument("--kind", default="trial", choices=["trial", "full"])
    s.add_argument("--concurrency", type=int, default=4)
    s.add_argument("--budget", type=float, default=0.0, help="USD; the run pauses when reached (0 = none)")
    s.add_argument("--max-attempts", type=int, default=3)
    s.add_argument("--lease-seconds", type=float, default=120)
    s.add_argument("--no-reuse", action="store_true", help="run every item again")

    w = sub.add_parser("work")
    w.add_argument("run_id")
    w.add_argument("--tasks", type=int, help="items this process works on at once (default: the run's limit)")
    w.add_argument("--stay", action="store_true", help="keep waiting while the run is paused")

    for name in ("status", "pause", "resume", "cancel"):
        sub.add_parser(name).add_argument("run_id")
    c = sub.add_parser("compare")
    c.add_argument("run_a")
    c.add_argument("run_b")

    m = sub.add_parser("manifest", help="check a manifest folder (no database needed)")
    m = m.add_subparsers(dest="action", required=True)
    m.add_parser("check").add_argument("folder")
    m.add_parser("save", help="check a manifest folder and save it as the next version of a recipe").add_argument("folder")
    m.add_parser("schema", help="print the JSON Schema of manifest.yaml")
    return p


def _manifest_command(args: argparse.Namespace) -> int:
    from ambient.jobs.manifest import MANIFEST_SCHEMA, ManifestError, load_manifest, read_folder

    if args.action == "schema":
        print(json.dumps(MANIFEST_SCHEMA, indent=2))
        return 0
    try:
        manifest = load_manifest(read_folder(args.folder))
    except ManifestError as exc:
        print(f"{len(exc.problems)} problem(s):", file=sys.stderr)
        for where, what in exc.problems:
            print(f"  {where or '(manifest)'}: {what}", file=sys.stderr)
        return 1
    print(f"{manifest.name}  version {manifest.version}  hash {manifest.hash[:12]}")
    src = manifest.source
    print("  source        " + (f"layer {src['layer']}" if "layer" in src else
                                "each video" if "video" in src else
                                "a query over the collection's tables" if "table" in src else
                                f"windows of {src['windows']:g}s"))
    for s in manifest.steps:
        what = (s.model if s.uses == "model" else s.model or "the engine's agent" if s.uses == "agent"
                else f"{s.entry_path}:{s.entry_function}")
        rows = s.rows_from + (" (filtered)" if s.where is not None else "")
        extra = f"  -> publishes {s.publish}" if s.publish else ""
        print(f"  {s.id:<12} {s.uses:<5} {what:<28} rows from {rows:<20} {s.hash[:10]}{extra}")
    return 0


def _split_recipe(ref: str) -> tuple[str, int | None]:
    name, _, version = ref.partition("@")
    return name, int(version) if version else None


def _print_status(p: dict) -> None:
    print(f"{p['id']}  {p['recipe_name']}@{p['recipe_version']}  {p['kind']}  {p['status']}"
          + (f" ({p['pause_reason']})" if p.get("pause_reason") else ""))
    print(f"  items     {p['done']}/{p['total']} done, {p['failed']} failed, {p['running']} running,"
          f" {p['pending']} waiting" + (f"  ({p['reused']} reused)" if p["reused"] else ""))
    print(f"  limit     {p['concurrency']} at once" + (
        f" (now {int(p['current_limit'])} after rate limits)" if p["current_limit"] < p["concurrency"] else ""))
    budget = f" of ${p['budget_usd']:.2f}" if p["budget_usd"] else ""
    print(f"  spent     ${p['spent']:.4f}{budget}")
    if p["cost_per_item"] is not None:
        print(f"  per item  ${p['cost_per_item']:.4f}, {p['seconds_per_item']:.1f}s"
              f"   remaining items would cost about ${p['projected_remaining_usd']:.4f}")
    for kind, n in p["failed_by_kind"].items():
        print(f"  failed    {n} x {kind}")


async def _compare(store: JobStore, run_a: str, run_b: str) -> None:
    a = {i["item_id"]: i for i in await store.list_items(run_a)}
    b = {i["item_id"]: i for i in await store.list_items(run_b)}
    both = [k for k in a if k in b]
    if not both:
        print("the two runs share no items")
        return
    ok = [k for k in both if a[k]["state"] == "done" and b[k]["state"] == "done"]
    changed = [k for k in ok if a[k]["output"] != b[k]["output"]]
    print(f"{len(both)} shared items, {len(ok)} finished in both, {len(changed)} with a different output")
    for run_id, items in ((run_a, a), (run_b, b)):
        p = await store.progress(run_id)
        cost = "n/a" if p["cost_per_item"] is None else f"${p['cost_per_item']:.4f}"
        print(f"  {run_id}  {p['recipe_name']}@{p['recipe_version']}  failed {p['failed']}/{p['total']}"
              f"  per item {cost}")
    for k in changed[:20]:
        print(f"- {k}\n    a: {json.dumps(a[k]['output'])}\n    b: {json.dumps(b[k]['output'])}")
    if len(changed) > 20:
        print(f"  ... and {len(changed) - 20} more")


async def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.cmd == "manifest" and args.action != "save":
        return _manifest_command(args)
    store = JobStore(schema=os.environ.get("AMBIENT_JOBS_SCHEMA") or None)
    await store.connect()
    try:
        if args.cmd == "manifest":            # save
            from ambient.jobs.manifest import ManifestError, read_folder, recipe_spec
            try:
                spec = recipe_spec(read_folder(args.folder))
            except ManifestError as exc:
                for where, what in exc.problems:
                    print(f"  {where or '(manifest)'}: {what}", file=sys.stderr)
                return 1
            name = yaml.safe_load(spec["manifest"]["manifest.yaml"])["name"]
            version = await store.save_recipe(name, spec)
            print(f"{name}@{version}")
        elif args.cmd == "recipe" and args.action == "save":
            version = await store.save_recipe(args.name, json.loads(Path(args.file).read_text()))
            print(f"{args.name}@{version}")
        elif args.cmd == "recipe":
            rec = await store.get_recipe(*_split_recipe(args.name))
            if rec is None:
                print("no such recipe", file=sys.stderr)
                return 1
            print(json.dumps({"name": rec["name"], "version": rec["version"], "spec": rec["spec"]}, indent=2))
        elif args.cmd == "sample":
            if args.collection:
                from ambient.jobs.engine import collection_video_ids
                items = await collection_video_ids(args.collection)
                if args.count and args.count < len(items):
                    items = sorted(random.Random(args.seed).sample(items, args.count))
            elif args.fake:
                items = [f"fake_{i:05d}" for i in range(args.fake)]
            elif args.file:
                items = [ln.strip() for ln in Path(args.file).read_text().splitlines() if ln.strip()]
            else:
                items = [x.strip() for x in (args.items or "").split(",") if x.strip()]
            await store.save_sample(args.name, items)
            print(f"{args.name}: {len(items)} items")
        elif args.cmd == "run":
            name, version = _split_recipe(args.recipe)
            rec = await store.get_recipe(name, version)
            sample = await store.get_sample(args.sample)
            if rec is None or sample is None:
                print("no such recipe" if rec is None else "no such sample", file=sys.stderr)
                return 1
            run_id = await store.create_run(
                rec["name"], rec["version"], sample["items"], concurrency=args.concurrency,
                budget_usd=args.budget, kind=args.kind, source=f"sample:{args.sample}",
                max_attempts=args.max_attempts, lease_seconds=args.lease_seconds,
                # manifests reuse their work row by row, never a whole video (see the routes)
                reuse=not args.no_reuse and rec["spec"].get("executor") != "manifest")
            print(run_id)
        elif args.cmd == "work":
            state = await work(store, args.run_id, tasks=args.tasks, stay_when_paused=args.stay)
            _print_status(await store.progress(args.run_id))
            return 0 if state == "done" else 2
        elif args.cmd in ("pause", "resume", "cancel"):
            status = {"pause": "paused", "resume": "running", "cancel": "cancelled"}[args.cmd]
            if not await store.set_status(args.run_id, status, "by hand"):
                print("the run is finished, cancelled, or does not exist", file=sys.stderr)
                return 1
            print(status)
        elif args.cmd == "status":
            p = await store.progress(args.run_id)
            if p is None:
                print("no such run", file=sys.stderr)
                return 1
            _print_status(p)
        elif args.cmd == "compare":
            await _compare(store, args.run_a, args.run_b)
        return 0
    finally:
        await store.close()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
