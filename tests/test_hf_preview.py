"""Hugging Face sources: detecting LeRobot with one request, previews from
meta/info.json, plain listings that stop early, and readable errors. A fake
Hub stands in for huggingface_hub, so nothing goes over the network."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from ambient.index import connectors
from ambient.index.connectors import HFConnector, LeRobotConnector
from ambient.index.types import IndexConfig
from ambient.server import indexing


# CI installs the engine without the optional "index" extra.
HAS_PYARROW = importlib.util.find_spec("pyarrow") is not None
HAS_HUB = importlib.util.find_spec("huggingface_hub") is not None


class FakeHub:
    """file_exists answers for the files it holds; list_repo_tree yields one
    entry at a time and records how many were read."""

    def __init__(self, files: list[str]) -> None:
        self.files = files
        self.read = 0
        self.full_listings = 0
        self.tree_paths: list = []

    def file_exists(self, repo, filename, repo_type=None, revision=None):
        return filename in self.files

    def list_repo_tree(self, repo, path_in_repo=None, recursive=False, repo_type=None, revision=None):
        self.tree_paths.append(path_in_repo)
        if path_in_repo is None:
            self.full_listings += 1
        for f in self.files:
            if path_in_repo and not f.startswith(path_in_repo.rstrip("/") + "/"):
                continue
            self.read += 1
            yield SimpleNamespace(path=f, size=100)


def collect(agen):
    async def go():
        return [r async for r in agen]
    return asyncio.run(go())


INFO = {"codebase_version": "v3.0", "total_episodes": 1000, "total_frames": 1000 * 300, "fps": 30,
        "features": {"observation.images.cam_high": {"dtype": "video"},
                     "observation.images.cam_wrist": {"dtype": "video"},
                     "action": {"dtype": "float32"}}}


@unittest.skipUnless(HAS_PYARROW, "needs pyarrow (the index extra)")
class LeRobotOnHub(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp()
        with open(os.path.join(self.dir, "info.json"), "w") as fh:
            json.dump(INFO, fh)
        import pyarrow as pa
        import pyarrow.parquet as pq
        pq.write_table(pa.table({"task": ["pick the cup", "fold the towel"], "task_index": [0, 1]}),
                       os.path.join(self.dir, "tasks.parquet"))
        files = {"meta/info.json": "info.json", "meta/tasks.parquet": "tasks.parquet"}
        self.hub = FakeHub(["meta/info.json", "meta/tasks.parquet"]
                           + [f"videos/c/f{i}.mp4" for i in range(50)])
        self.fetched: list[str] = []

        def fetch(_self, root, rel):
            self.fetched.append(rel)
            return os.path.join(self.dir, files[rel])

        self.patches = [mock.patch.object(connectors, "_hf_api", return_value=self.hub),
                        mock.patch.object(LeRobotConnector, "_fetch", fetch)]
        for p in self.patches:
            p.start()

    def tearDown(self) -> None:
        for p in self.patches:
            p.stop()

    def test_overview_comes_from_info_json_without_listing(self) -> None:
        o = asyncio.run(HFConnector().overview("hf://datasets/org/robots"))
        self.assertEqual(o["detected"], "LeRobot v3.0")
        self.assertEqual(o["videos"], 2000)                 # 1000 episodes x 2 cameras
        self.assertAlmostEqual(o["seconds_per_video"], 10.0)
        self.assertEqual([v["value"] for v in o["metadata"]["camera"]["values"]], ["cam_high", "cam_wrist"])
        self.assertEqual([v["value"] for v in o["metadata"]["task"]["values"]], ["pick the cup", "fold the towel"])
        # No listing of the repo: only its episodes folder, for the example episodes.
        self.assertEqual(self.hub.tree_paths, ["meta/episodes"])
        self.assertEqual(self.hub.full_listings, 0)
        self.assertNotIn("meta/episodes", " ".join(self.fetched))     # no episode file downloaded

    def test_overview_narrows_cameras_and_defers_task_filters(self) -> None:
        o = asyncio.run(HFConnector().overview("hf://datasets/org/robots", {"cameras": ["cam_high"]}))
        self.assertEqual(o["videos"], 1000)
        self.assertIsNone(asyncio.run(HFConnector().overview("hf://datasets/org/robots", {"tasks": ["x"]})))

    def test_overview_counts_splits_and_narrows_to_the_chosen_ones(self) -> None:
        with open(os.path.join(self.dir, "info.json"), "w") as fh:
            json.dump({**INFO, "splits": {"train": "0:800", "test": "800:1000"}}, fh)
        o = asyncio.run(HFConnector().overview("hf://datasets/org/robots"))
        self.assertEqual(o["splits"], {"train": 800, "test": 200})
        self.assertEqual(o["videos"], 2000)
        o = asyncio.run(HFConnector().overview("hf://datasets/org/robots", {"splits": ["test"]}))
        self.assertEqual(o["videos"], 400)                   # 200 episodes x 2 cameras
        self.assertEqual(o["splits"], {"train": 800, "test": 200})   # every split, whatever is chosen
        self.assertEqual([v["value"] for v in o["metadata"]["split"]["values"]], ["test"])

    def test_the_preview_proposes_the_lerobot_reader_without_listing(self) -> None:
        with open(os.path.join(self.dir, "info.json"), "w") as fh:
            json.dump({**INFO, "splits": {"train": "0:800", "test": "800:1000"}}, fh)
        r = indexing.ImportRunner.__new__(indexing.ImportRunner)
        r.index = None
        p = asyncio.run(r.preview({"uri": "hf://datasets/org/robots"}))
        self.assertEqual(p["mapping"]["preset"], "lerobot")
        self.assertEqual(p["mapping_source"], "proposed")
        self.assertFalse(p["mapping_needs_confirmation"])
        self.assertEqual(p["splits"], {"train": 800, "test": 200})
        self.assertEqual(p["counts"], {"listed": 2000, "complete": True})
        self.assertEqual(self.hub.tree_paths, ["meta/episodes"])       # the episodes folder only
        self.assertEqual(self.hub.full_listings, 0)

    def _episode_file(self) -> str:
        import pyarrow as pa
        import pyarrow.parquet as pq
        path = os.path.join(self.dir, "episodes.parquet")
        pq.write_table(pa.table({
            "episode_index": [0, 1, 2],
            "tasks": [["Make dough"], ["Frost a cake"], ["Fold towels"]],
            "task_instructions": ["Mix and knead. Record with your phone sideways.", "Spread the frosting.", ""],
            "country": ["NG", "PL", "IN"],
            "observation.state/min": [[0.0], [0.0], [0.0]],
            "length": [10, 20, 30],
        }), path)
        return path

    def test_the_overview_shows_example_episodes_read_by_range(self) -> None:
        path = self._episode_file()
        self.hub.files += ["meta/episodes/chunk-000/file-000.parquet"]
        opened = []

        def open_remote(_self, rel):
            opened.append(rel)
            return open(path, "rb")

        with open(os.path.join(self.dir, "info.json"), "w") as fh:
            json.dump(INFO, fh)
        with mock.patch.object(LeRobotConnector, "_open_remote", open_remote):
            o = asyncio.run(HFConnector().overview("hf://datasets/org/robots"))
            r = indexing.ImportRunner.__new__(indexing.ImportRunner)
            r.index = None
            p = asyncio.run(r.preview({"uri": "hf://datasets/org/robots"}))
        self.assertEqual(opened[0], "meta/episodes/chunk-000/file-000.parquet")
        self.assertEqual(o["examples"][0], {"episode_index": 0, "task": "Make dough", "country": "NG",
                                            "task_instructions": "Mix and knead. Record with your phone sideways."})
        self.assertNotIn("task_instructions", o["examples"][2])          # empty text is left out
        self.assertEqual(p["examples"], o["examples"])

    def test_a_listed_video_carries_its_episodes_text(self) -> None:
        rows = [{"episode_index": 0, "tasks": ["Make dough"], "task_instructions": "Mix and knead.",
                 "country": "NG", "observation.state/min": [0.0], "length": 10}]
        info = {**INFO, "video_path": "videos/{video_key}/chunk-{chunk_index:03d}/file-{file_index:03d}.mp4"}
        with open(os.path.join(self.dir, "info.json"), "w") as fh:
            json.dump(info, fh)
        with mock.patch.object(LeRobotConnector, "_episodes", lambda _s, _r, _i: rows):
            refs = collect(HFConnector().list("hf://datasets/org/robots", limit=1))
        self.assertEqual(refs[0].meta["task_instructions"], "Mix and knead.")
        self.assertEqual(refs[0].meta["country"], "NG")
        self.assertEqual(refs[0].meta["task"], "Make dough")
        self.assertNotIn("observation.state/min", refs[0].meta)
        self.assertNotIn("length", refs[0].meta)

    def _episodes(self, lengths: list[float]) -> list[dict]:
        rows = []
        for i, n in enumerate(lengths):
            row = {"episode_index": i, "tasks": ["pick the cup"]}
            for k in ("observation.images.cam_high", "observation.images.cam_wrist"):
                row.update({f"videos/{k}/chunk_index": 0, f"videos/{k}/file_index": i,
                            f"videos/{k}/from_timestamp": 0.0, f"videos/{k}/to_timestamp": n})
            rows.append(row)
        return rows

    def test_a_limited_preview_prices_the_first_episodes_not_the_average(self) -> None:
        # The first episodes run 40 s against the dataset's 10 s average: the
        # limit takes those, so the price must too (a guard set from the average
        # refused the real import).
        with open(os.path.join(self.dir, "info.json"), "w") as fh:
            json.dump({**INFO, "video_path": "videos/{video_key}/chunk-{chunk_index:03d}/file-{file_index:03d}.mp4"}, fh)
        r = indexing.ImportRunner.__new__(indexing.ImportRunner)
        r.index = None
        with mock.patch.object(LeRobotConnector, "_episodes", lambda _s, _r, _i: self._episodes([40.0] * 5)):
            limited = asyncio.run(r.preview({"uri": "hf://datasets/org/robots", "limit": 4}))
        self.assertEqual(limited["counts"], {"listed": 4, "complete": True})
        self.assertAlmostEqual(limited["estimate"]["duration_s"], 160.0)
        whole = asyncio.run(r.preview({"uri": "hf://datasets/org/robots"}))
        self.assertAlmostEqual(whole["estimate"]["duration_s"], 20000.0)    # every video: the average is exact

    def test_a_limited_preview_keeps_the_average_when_the_episodes_cannot_be_read(self) -> None:
        r = indexing.ImportRunner.__new__(indexing.ImportRunner)
        r.index = None

        def broken(_s, _r, _i):
            raise OSError("hub down")

        with mock.patch.object(LeRobotConnector, "_episodes", broken):
            p = asyncio.run(r.preview({"uri": "hf://datasets/org/robots", "limit": 4}))
        self.assertAlmostEqual(p["estimate"]["duration_s"], 40.0)

    def test_a_folder_is_not_a_lerobot_overview(self) -> None:
        self.assertIsNone(asyncio.run(HFConnector().overview("hf://datasets/org/robots/videos")))

    def test_episode_files_are_found_by_listing_only_their_folder(self) -> None:
        self.hub.files += ["meta/episodes/chunk-000/file-000.parquet"]
        with mock.patch.object(LeRobotConnector, "_fetch", side_effect=FileNotFoundError("stop here")):
            with self.assertRaises(FileNotFoundError):
                LeRobotConnector("org/robots")._episodes(None, INFO)
        self.assertEqual(self.hub.tree_paths, ["meta/episodes"])
        self.assertEqual(self.hub.full_listings, 0)


class PlainOnHub(unittest.TestCase):
    def test_lists_only_the_folder_and_stops_at_the_limit(self) -> None:
        hub = FakeHub([f"a/v{i}.mp4" for i in range(5000)] + [f"b/v{i}.mp4" for i in range(10)])
        with mock.patch.object(connectors, "_hf_api", return_value=hub):
            refs = collect(HFConnector().list("hf://datasets/org/plain/b"))
            self.assertEqual(len(refs), 10)
            self.assertEqual(hub.tree_paths, ["b"])
            hub.read = 0
            refs = collect(HFConnector().list("hf://datasets/org/plain", limit=20))
        self.assertEqual(len(refs), 20)
        self.assertLessEqual(hub.read, 500)                  # one batch, not 5010 entries

    def test_a_single_file_needs_no_listing(self) -> None:
        hub = FakeHub([])
        with mock.patch.object(connectors, "_hf_api", return_value=hub):
            refs = collect(HFConnector().list("hf://datasets/org/plain/x/clip.mp4"))
        self.assertEqual([r.uri for r in refs], ["hf://datasets/org/plain/x/clip.mp4"])
        self.assertEqual(hub.tree_paths, [])


class Preview(unittest.TestCase):
    def runner(self):
        r = indexing.ImportRunner.__new__(indexing.ImportRunner)
        r.index = None
        return r

    def test_a_large_plain_source_stops_and_says_at_least(self) -> None:
        hub = FakeHub([f"v{i:05d}.mp4" for i in range(6000)])
        with mock.patch.object(connectors, "_hf_api", return_value=hub), \
                mock.patch.object(indexing, "PREVIEW_MAX_VIDEOS", 100):
            p = asyncio.run(self.runner().preview({"uri": "hf://datasets/org/plain"}))
        self.assertEqual(p["counts"], {"listed": 100, "complete": False})

    def test_a_limit_the_user_set_is_a_complete_answer(self) -> None:
        hub = FakeHub([f"v{i:05d}.mp4" for i in range(6000)])
        with mock.patch.object(connectors, "_hf_api", return_value=hub):
            p = asyncio.run(self.runner().preview({"uri": "hf://datasets/org/plain", "limit": 30}))
        self.assertEqual(p["counts"], {"listed": 30, "complete": True})

    @unittest.skipUnless(HAS_HUB, "needs huggingface_hub (the index extra)")
    def test_a_proposal_reads_only_part_of_a_huge_repo(self) -> None:
        hub = FakeHub([f"v{i:05d}.mp4" for i in range(6000)])
        with mock.patch.object(connectors, "_hf_api", return_value=hub), \
                mock.patch.object(indexing, "PREVIEW_PROPOSAL_FILES", 500), \
                mock.patch.object(indexing, "PREVIEW_MAX_VIDEOS", 100):
            p = asyncio.run(self.runner().preview({"uri": "hf://datasets/org/plain"}))
        self.assertEqual(p["mapping"]["preset"], "files")
        self.assertTrue(any("first 500" in n for n in p["mapping_notes"]))
        self.assertLessEqual(hub.read, 500 + 500)            # the proposal's part, then one page of listing
        self.assertEqual(p["counts"], {"listed": 100, "complete": False})

    def test_priced_by_count_and_total(self) -> None:
        p = asyncio.run(self.runner().preview({"videos": 160000, "total_seconds": 160000 * 150.0}))
        self.assertEqual(p["counts"]["listed"], 160000)
        self.assertAlmostEqual(p["estimate"]["duration_s"], 160000 * 150.0, delta=1)


@unittest.skipUnless(HAS_HUB, "needs huggingface_hub (the index extra)")
class HubErrors(unittest.TestCase):
    def test_hub_errors_become_answers(self) -> None:
        from huggingface_hub.errors import HfHubHTTPError, RepositoryNotFoundError
        from ambient.server.routes.index import _hub_error
        limited = HfHubHTTPError("429 Too Many Requests", response=mock.Mock(status_code=429, headers={}))
        self.assertEqual(_hub_error(limited).status_code, 502)
        self.assertIn("HF_TOKEN", _hub_error(limited).detail["error"]["message"])
        missing = RepositoryNotFoundError("nope", response=mock.Mock(status_code=404, headers={}))
        self.assertEqual(_hub_error(missing).status_code, 400)
        self.assertIsNone(_hub_error(ValueError("other")))


if __name__ == "__main__":
    unittest.main()
