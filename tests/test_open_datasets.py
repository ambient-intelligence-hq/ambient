"""The open-dataset manifest and its import script (no engine, no network)."""
from __future__ import annotations

import argparse
import importlib.util
import unittest
from pathlib import Path

from ambient.server.routes import index as index_routes

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("import_open_dataset", ROOT / "scripts" / "import_open_dataset.py")
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)


class FakeEngine:
    def __init__(self, collections=(), imports=(), refuse=False):
        self.collections, self.imports, self.refuse, self.calls = list(collections), list(imports), refuse, []

    def call(self, method, path, body=None):
        self.calls.append((method, path, body))
        if (method, path) == ("GET", "/collections"):
            return {"data": self.collections}
        if (method, path) == ("POST", "/collections"):
            col = {"id": "col_new", **body}
            self.collections.append(col)
            return col
        if (method, path) == ("GET", "/imports"):
            return {"data": self.imports}
        if (method, path) == ("POST", "/imports"):
            return {"id": "imp_1", "status": "refused" if self.refuse else "running",
                    "counts": {"listed": 3}, "estimate": {"cost_usd": 9.5}}
        return {}


def args(**kw):
    return argparse.Namespace(**{"glob": None, "limit": None, "options": None, **kw})


class ManifestTests(unittest.TestCase):
    def setUp(self):
        self.manifest = tool.load_manifest()

    def test_every_entry_is_something_the_engine_accepts_as_a_collection(self):
        self.assertGreaterEqual(len(self.manifest), 7)
        for d in self.manifest.values():
            body = tool.collection_body(d)
            self.assertEqual(index_routes._clean_details(body)["visibility"], "private", d["id"])
            self.assertTrue(body["name"].strip())
            if not d.get("blocked"):
                self.assertTrue(d["licence"] and d["attribution"] and d["source_url"], d["id"])

    def test_ids_are_unique_and_slug_like(self):
        for dataset_id in self.manifest:
            self.assertRegex(dataset_id, r"^[a-z0-9-]+$")


class ImportTests(unittest.TestCase):
    def setUp(self):
        self.manifest = tool.load_manifest()

    def test_import_creates_a_private_collection_and_passes_the_cost_cap(self):
        e = FakeEngine()
        tool.cmd_import(e, self.manifest, args(dataset="comma2k19", uri="file:///d", limit=5, max_cost_usd=3.0))
        created = next(b for m, p, b in e.calls if (m, p) == ("POST", "/collections"))
        self.assertEqual((created["visibility"], created["licence"]), ("private", "MIT"))
        sent = next(b for m, p, b in e.calls if (m, p) == ("POST", "/imports"))
        self.assertEqual(sent, {"uri": "file:///d", "collection_id": "col_new", "limit": 5, "max_cost_usd": 3.0})

    def test_a_second_import_reuses_the_collection(self):
        e = FakeEngine(collections=[{"id": "col_x", "name": "comma2k19"}])
        tool.cmd_import(e, self.manifest, args(dataset="comma2k19", uri="file:///d", max_cost_usd=3.0))
        self.assertNotIn(("POST", "/collections"), [(m, p) for m, p, _ in e.calls])

    def test_an_estimate_over_the_cap_stops_with_nothing_queued(self):
        with self.assertRaises(SystemExit) as cm:
            tool.cmd_import(FakeEngine(refuse=True), self.manifest,
                            args(dataset="comma2k19", uri="file:///d", max_cost_usd=1.0))
        self.assertIn("Nothing was queued", str(cm.exception))

    def test_a_blocked_dataset_is_not_imported_and_the_cap_is_required(self):
        e = FakeEngine()
        with self.assertRaises(SystemExit):
            tool.cmd_import(e, self.manifest, args(dataset="fineart", uri="file:///d", max_cost_usd=1.0))
        self.assertEqual(e.calls, [])
        with self.assertRaises(SystemExit):
            tool.main(["import", "comma2k19", "--uri", "file:///d"])      # no --max-cost-usd


class PublishTests(unittest.TestCase):
    COL = {"id": "col_x", "name": "comma2k19", "licence": "MIT"}
    D = {"id": "comma2k19", "name": "comma2k19"}

    def done(self, **counts):
        return [{"id": "imp_1", "collection_id": "col_x", "status": "completed",
                 "counts": {"indexed": 10, "indexing": 0, "failed": 0, **counts}}]

    def test_goes_ahead_only_when_everything_is_indexed_and_checked(self):
        self.assertEqual(tool.publish_blockers(self.D, self.COL, self.done(), True), [])
        e = FakeEngine(collections=[self.COL], imports=self.done())
        tool.cmd_publish(e, {"comma2k19": self.D}, args(dataset="comma2k19", checked=True))
        self.assertEqual(e.calls[-1], ("PATCH", "/collections/col_x", {"visibility": "public"}))

    def test_reasons_not_to_publish(self):
        b = tool.publish_blockers
        self.assertTrue(any("--checked" in w for w in b(self.D, self.COL, self.done(), False)))
        self.assertTrue(any("still running" in w for w in b(self.D, self.COL, self.done(indexing=2), True)))
        self.assertTrue(any("failed" in w for w in b(self.D, self.COL, self.done(failed=1), True)))
        self.assertTrue(any("nothing has been imported" in w for w in b(self.D, self.COL, [], True)))
        refused = [{"id": "imp_r", "collection_id": "col_x", "status": "refused", "counts": {"indexed": 0}}]
        self.assertTrue(any("nothing has been imported" in w for w in b(self.D, self.COL, refused, True)))
        self.assertTrue(any("no licence" in w for w in b(self.D, {**self.COL, "licence": ""}, self.done(), True)))
        self.assertTrue(any("blocked" in w for w in b({**self.D, "blocked": "x"}, self.COL, self.done(), True)))
        e = FakeEngine(collections=[self.COL], imports=self.done(failed=1))
        with self.assertRaises(SystemExit):
            tool.cmd_publish(e, {"comma2k19": self.D}, args(dataset="comma2k19", checked=True))
        self.assertNotIn("PATCH", [m for m, _, _ in e.calls])


if __name__ == "__main__":
    unittest.main()
