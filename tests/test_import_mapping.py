"""Import mappings: proposing one for a source, applying it, and the tables it builds."""
import csv
import json
import os
import tempfile
import unittest

from ambient.index import mapping as mp
from ambient.index import tables


def _touch(root: str, rel: str, data: bytes = b"x") -> None:
    path = os.path.join(root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data)


def _questions(root: str, rel: str, rows: list[dict]) -> None:
    import pyarrow as pa
    import pyarrow.parquet as pq
    path = os.path.join(root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    pq.write_table(pa.Table.from_pylist(rows), path)


class ProposeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.addCleanup(self.tmp.cleanup)

    def test_plain_videos_need_no_mapping(self) -> None:
        _touch(self.root, "a.mp4")
        _touch(self.root, "b.mp4")
        m = mp.propose(mp.local_listing(self.root))
        self.assertEqual(m["preset"], "files")
        self.assertEqual(m["tables"], [])
        self.assertEqual(m["videos"], {})

    def test_lerobot_is_left_to_its_own_reader(self) -> None:
        _touch(self.root, "meta/info.json", b"{}")
        _touch(self.root, "data/chunk-000/file.parquet")
        self.assertEqual(mp.propose(mp.local_listing(self.root))["preset"], "lerobot")

    def test_folder_names_become_fields(self) -> None:
        for split in ("train", "val"):
            for label in ("archery", "bowling"):
                for n in range(2):
                    _touch(self.root, f"{split}/{label}/clip{n}.mp4")
        listing = mp.local_listing(self.root)
        m = mp.propose(listing)
        self.assertEqual(m["preset"], "folders")
        self.assertEqual(m["videos"]["pattern"], "{split}/{label}")
        got = dict(mp.resolve(m, listing).videos)
        self.assertEqual(got["val/bowling/clip1.mp4"], {"split": "val", "label": "bowling"})

    def test_a_folder_level_with_one_value_is_skipped(self) -> None:
        for label in ("cat", "dog"):
            for n in range(2):
                _touch(self.root, f"videos/{label}/c{n}.mp4")
        m = mp.propose(mp.local_listing(self.root))
        self.assertEqual(m["videos"]["pattern"], "*/{label}")

    def test_the_hub_metadata_file_convention(self) -> None:
        for n in range(4):
            _touch(self.root, f"clip{n}.mp4")
        with open(os.path.join(self.root, "metadata.csv"), "w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["file_name", "scene", "caption"])
            for n in range(4):
                w.writerow([f"clip{n}.mp4", "kitchen" if n < 2 else "street", f"caption number {n}"])
        listing = mp.local_listing(self.root)
        m = mp.propose(listing)
        self.assertEqual(m["preset"], "video_folder")
        (t,) = m["tables"]
        self.assertEqual((t["name"], t["key"], t["format"]), ("metadata", "file_name", "csv"))
        # scene repeats across videos, so it is a filter; a caption per video is not.
        self.assertEqual(t["promote"], {"scene": "scene"})
        r = mp.resolve(m, listing)
        self.assertEqual(dict(r.videos)["clip3.mp4"], {"scene": "street"})
        self.assertEqual(r.report["tables"][0]["rows_unmatched"], 0)

    def test_a_table_of_questions_is_linked_by_the_column_that_names_videos(self) -> None:
        rows = []
        for i, (vid, domain, length) in enumerate([("aaa", "Knowledge", "short"), ("bbb", "Knowledge", "long"),
                                                   ("ccc", "Sports", "short"), ("zzz", "Sports", "long")]):
            _touch(self.root, f"videos/{vid}.mp4") if vid != "zzz" else None
            for q in range(3):
                rows.append({"video_id": f"{i + 1:03d}", "duration": length, "domain": domain,
                             "url": f"https://example.com/watch?v={vid}", "videoID": vid,
                             "question_id": f"{i + 1:03d}-{q + 1}", "question": f"question {i} {q}?",
                             "options": ["A. one", "B. two"], "answer": "AB"[q % 2]})
        _questions(self.root, "videomme/test-00000-of-00001.parquet", rows)
        listing = mp.local_listing(self.root)
        m = mp.propose(listing)
        self.assertEqual(m["preset"], "inferred")
        (t,) = m["tables"]
        self.assertEqual(t["key"], "videoID")
        self.assertEqual(t["name"], "videomme")     # a shard of a split is named after its folder
        # Per-video and shared between videos: filters. Per-question, or one
        # value per video (ids, links): left in the table only.
        self.assertEqual(t["promote"], {"split": "split", "duration": "duration", "domain": "domain"})
        r = mp.resolve(m, listing)
        self.assertEqual(dict(r.videos)["videos/bbb.mp4"], {"split": "test", "duration": "long", "domain": "Knowledge"})
        rep = r.report["tables"][0]
        self.assertEqual((rep["rows"], rep["rows_matched"], rep["rows_unmatched"]), (12, 9, 3))
        self.assertEqual((rep["videos_matched"], rep["videos_without_rows"]), (3, 0))
        self.assertEqual(rep["unmatched_sample"], ["zzz"])

    def test_table_files_named_after_splits_give_rows_a_split(self) -> None:
        for vid in ("aaa", "bbb", "ccc", "ddd"):
            _touch(self.root, f"videos/{vid}.mp4")
        row = lambda vid, n: {"clip": vid, "question": f"q{n}", "kind": "easy" if vid in "aaaccc" else "hard"}
        _questions(self.root, "data/train-00000-of-00002.parquet", [row("aaa", 1), row("aaa", 2)])
        _questions(self.root, "data/train-00001-of-00002.parquet", [row("bbb", 3), row("bbb", 4)])
        _questions(self.root, "data/test-00000-of-00001.parquet", [row("ccc", 5), row("ddd", 6), row("ddd", 7)])
        listing = mp.local_listing(self.root)
        m = mp.propose(listing)
        (t,) = m["tables"]
        self.assertEqual((t["name"], t["key"], t["split_from_files"]), ("data", "clip", True))
        self.assertEqual(t["promote"], {"split": "split", "kind": "kind"})
        r = mp.resolve(m, listing)
        self.assertEqual(dict(r.videos)["videos/ddd.mp4"], {"split": "test", "kind": "hard"})
        self.assertEqual(dict(r.videos)["videos/bbb.mp4"]["split"], "train")
        self.assertEqual(r.report["tables"][0]["splits"], ["test", "train"])
        import duckdb
        db = duckdb.connect()
        try:
            got = db.execute(f"SELECT split, count(*) FROM {r.tables[0].reader} GROUP BY 1 ORDER BY 1").fetchall()
        finally:
            db.close()
        self.assertEqual(got, [("test", 3), ("train", 4)])

    def test_a_table_with_its_own_split_column_is_left_as_it_is(self) -> None:
        _touch(self.root, "a.mp4")
        _touch(self.root, "b.mp4")
        _questions(self.root, "train.parquet", [{"file_name": "a.mp4", "split": "fold_1"},
                                                {"file_name": "b.mp4", "split": "fold_2"}])
        (t,) = mp.propose(mp.local_listing(self.root))["tables"]
        self.assertFalse(t["split_from_files"])

    def test_split_folders_are_kept_next_to_a_linked_table(self) -> None:
        for split in ("train", "val"):
            for n in range(2):
                _touch(self.root, f"{split}/clip_{split}_{n}.mp4")
        with open(os.path.join(self.root, "metadata.csv"), "w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["file_name", "scene"])
            for split in ("train", "val"):
                for n in range(2):
                    w.writerow([f"{split}/clip_{split}_{n}.mp4", "kitchen" if n else "street"])
        listing = mp.local_listing(self.root)
        m = mp.propose(listing)
        self.assertEqual(m["preset"], "video_folder")
        self.assertEqual(m["videos"], {"pattern": "{split}"})
        self.assertEqual(dict(mp.resolve(m, listing).videos)["val/clip_val_1.mp4"],
                         {"split": "val", "scene": "kitchen"})

    def test_file_names_that_are_and_are_not_splits(self) -> None:
        self.assertEqual([mp.file_split(f) for f in ("data/train-00000-of-00002.parquet", "test.csv",
                                                     "Validation_set.jsonl", "metadata.csv", "trainer.csv")],
                         ["train", "test", "validation", None, None])

    def test_a_table_that_names_no_videos_loads_unlinked(self) -> None:
        _touch(self.root, "a.mp4")
        _touch(self.root, "b.mp4")
        with open(os.path.join(self.root, "notes.jsonl"), "w") as fh:
            fh.write(json.dumps({"topic": "weather", "n": 1}) + "\n")
        m = mp.propose(mp.local_listing(self.root))
        self.assertEqual(m["preset"], "files")
        self.assertIsNone(m["tables"][0]["key"])
        self.assertTrue(any("without a link" in n for n in m["notes"]))


class LeRobotSplitTests(unittest.TestCase):
    def test_episode_ranges_become_a_split_per_episode(self) -> None:
        from ambient.index.connectors import lerobot_splits
        of = lerobot_splits({"splits": {"train": "0:40", "test": "40:50"}})
        self.assertEqual([of(0), of(39), of(40), of(49), of(50)], ["train", "train", "test", "test", None])
        self.assertIsNone(lerobot_splits({})(3))
        self.assertEqual(lerobot_splits({"splits": {"train": "0:2, 5:7", "odd": "x:y"}})(6), "train")


class ValidateTests(unittest.TestCase):
    def test_refuses_what_it_cannot_apply(self) -> None:
        bad = [
            {"preset": "magic"},
            {"videos": {"pattern": "{split}/extra"}},
            {"videos": {"pattern": "{video_id}"}},
            {"tables": [{"files": ["../secret.csv"]}]},
            {"tables": [{"files": ["/etc/passwd.csv"]}]},
            {"tables": [{"files": ["m.csv"], "promote": {"a": "b"}}]},
            {"tables": [{"files": ["m.csv"], "key": "f", "promote": {"a": "filename"}}]},
            {"tables": [{"files": ["m.txt"]}]},
        ]
        for m in bad:
            with self.assertRaises(mp.MappingError, msg=str(m)):
                mp.validate(m)

    def test_table_names_never_shadow_the_engine_s(self) -> None:
        m = mp.validate({"tables": [{"files": ["videos.csv"]}]})
        self.assertEqual(m["tables"][0]["name"], "dataset_videos")

    def test_a_missing_column_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            _touch(root, "a.mp4")
            with open(os.path.join(root, "m.csv"), "w") as fh:
                fh.write("file_name,scene\na.mp4,x\n")
            with self.assertRaisesRegex(mp.MappingError, "no column nope"):
                mp.resolve({"tables": [{"files": ["m.csv"], "key": "nope"}]}, mp.local_listing(root))


class PreviewTests(unittest.IsolatedAsyncioTestCase):
    """The import preview proposes a mapping; an import applies one only when it is sent."""

    def setUp(self) -> None:
        from ambient.server.indexing import ImportRunner
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.addCleanup(self.tmp.cleanup)
        for split in ("train", "val"):
            for label in ("archery", "bowling"):
                _touch(self.root, f"{split}/{label}/clip.mp4")
        self.runner = ImportRunner(None, None, None)

    async def test_a_proposal_is_shown_and_marked_as_needing_confirmation(self) -> None:
        p = await self.runner.preview({"uri": self.root})
        self.assertEqual(p["mapping_source"], "proposed")
        self.assertTrue(p["mapping_needs_confirmation"])
        self.assertEqual(p["mapping"]["videos"], {"pattern": "{split}/{label}"})
        # The preview shows what confirming would bring in.
        self.assertEqual(p["metadata"]["label"]["distinct"], 2)
        self.assertEqual(p["mapping_report"]["videos_found"], 4)

    async def test_an_edited_mapping_is_previewed_as_given(self) -> None:
        p = await self.runner.preview({"uri": self.root, "mapping": {"videos": {"pattern": "*/{action}"}}})
        self.assertEqual(p["mapping_source"], "given")
        self.assertFalse(p["mapping_needs_confirmation"])
        self.assertEqual(sorted(p["metadata"]), ["action"])

    async def test_listing_without_a_mapping_adds_no_fields(self) -> None:
        _, refs, _ = await self.runner._list({"uri": self.root})
        self.assertEqual({k for r in refs for k in r.meta}, {"path"})
        _, refs, _ = await self.runner._list({"uri": self.root, "mapping": {"preset": "files"}})
        self.assertEqual({k for r in refs for k in r.meta}, {"path"})

    async def test_listing_with_a_confirmed_mapping_adds_its_fields_and_keeps_video_ids(self) -> None:
        from ambient.index.connectors import video_id_for
        _, plain, _ = await self.runner._list({"uri": self.root})
        _, mapped, _ = await self.runner._list(
            {"uri": self.root, "mapping": mp.validate({"videos": {"pattern": "{split}/{label}"}})})
        self.assertEqual(mapped[0].meta, {"path": "train/archery/clip.mp4", "split": "train", "label": "archery"})
        # Same video either way, so confirming later updates it and does not import it twice.
        self.assertEqual([video_id_for(r, "c") for r in plain], [video_id_for(r, "c") for r in mapped])
        self.assertEqual([r.etag for r in plain], [r.etag for r in mapped])

    async def test_a_limit_spreads_over_the_source(self) -> None:
        m = mp.validate({"videos": {"pattern": "{split}/{label}"}})
        _, refs, _ = await self.runner._list({"uri": self.root, "mapping": m, "limit": 2})
        self.assertEqual([r.meta["split"] for r in refs], ["train", "val"])

    async def test_the_preview_lists_every_split_whatever_is_chosen(self) -> None:
        m = mp.validate({"videos": {"pattern": "{split}/{label}"}})
        out = await self.runner.preview({"uri": self.root, "mapping": m, "options": {"splits": ["val"]}})
        self.assertEqual(out["splits"], {"train": 2, "val": 2})
        self.assertEqual(out["counts"]["listed"], 2)

    async def test_only_the_chosen_splits_are_listed(self) -> None:
        m = mp.validate({"videos": {"pattern": "{split}/{label}"}})
        _, refs, _ = await self.runner._list({"uri": self.root, "mapping": m, "options": {"splits": ["val"]}})
        self.assertEqual({r.meta["split"] for r in refs}, {"val"})
        self.assertEqual(len(refs), 2)

    async def test_a_bad_mapping_is_a_plain_error(self) -> None:
        with self.assertRaises(ValueError):
            await self.runner.preview({"uri": self.root, "mapping": {"preset": "magic"}})


@unittest.skipUnless(tables.available(), "duckdb is not installed")
class BuildTests(unittest.TestCase):
    def test_the_dataset_table_is_loaded_whole_with_our_video_id(self) -> None:
        import duckdb
        with tempfile.TemporaryDirectory() as root:
            _questions(root, "q.parquet", [
                {"videoID": "aaa", "video_id": "001", "question": "q1", "answer": "A"},
                {"videoID": "aaa", "video_id": "001", "question": "q2", "answer": "B"},
                {"videoID": "bbb", "video_id": "002", "question": "q3", "answer": "C"}])
            out = os.path.join(root, "t.duckdb")
            names = tables.build(out, [{"video_id": "vid_1", "filename": "aaa.mp4", "duration": 3.0,
                                        "metadata": {"domain": "Sports"}}], [],
                                 [tables.MappedTable(name="q", reader=mp._reader("parquet", [os.path.join(root, "q.parquet")]),
                                                     key="videoID", links={"aaa": "vid_1"}, source="q.parquet")])
            self.assertEqual(names, ["videos", "q"])
            db = duckdb.connect(out, read_only=True)
            try:
                rows = db.execute('SELECT video_id, source_video_id, question FROM q ORDER BY question').fetchall()
                self.assertEqual(rows, [("vid_1", "001", "q1"), ("vid_1", "001", "q2"), (None, "002", "q3")])
                joined = db.execute("SELECT count(*) FROM q JOIN videos USING (video_id) WHERE domain = 'Sports'").fetchone()
                self.assertEqual(joined[0], 2)
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
