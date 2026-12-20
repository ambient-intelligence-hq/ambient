"""An import's own Hugging Face token: it reaches every Hub call for that
import, is checked by the routes, is kept only while the import queues (never
on the import record), and Hub errors tell the form that a token may help.
A fake Hub stands in for huggingface_hub, so nothing goes over the network."""
from __future__ import annotations

import asyncio
import importlib.util
import unittest
from types import SimpleNamespace
from unittest import mock

from ambient.index import connectors
from ambient.index.connectors import HFConnector, build_connector
from ambient.server import indexing
from ambient.server.errors import APIError
from ambient.server.routes.index import _clean_hf_token

HAS_HUB = importlib.util.find_spec("huggingface_hub") is not None
TOKEN = "hf_testtoken123"


class FakeRedis:
    def __init__(self) -> None:
        self.data: dict = {}
        self.ttl: dict = {}

    async def set(self, key, value, nx=False, ex=None):
        if nx and key in self.data:
            return False
        self.data[key] = value
        self.ttl[key] = ex
        return True

    async def get(self, key):
        return self.data.get(key)

    async def delete(self, key):
        self.data.pop(key, None)

    async def expire(self, key, ex):
        self.ttl[key] = ex


class TokenReachesTheHub(unittest.TestCase):
    def test_build_connector_hands_the_token_to_hf_only(self) -> None:
        self.assertEqual(build_connector("hf://datasets/org/x", hf_token=TOKEN).token, TOKEN)
        self.assertIsNone(getattr(build_connector("/data/videos", hf_token=TOKEN), "token", None))

    def test_every_hub_client_gets_the_token(self) -> None:
        seen: list = []

        class Hub:
            def file_exists(self, *a, **k):
                return False

            def list_repo_tree(self, *a, **k):
                yield SimpleNamespace(path="a.mp4", size=1)

        def api(token=None):
            seen.append(token)
            return Hub()

        async def go(conn):
            return [r async for r in conn.list("hf://datasets/org/plain")]

        with mock.patch.object(connectors, "_hf_api", api):
            refs = asyncio.run(go(HFConnector(token=TOKEN)))
            asyncio.run(go(HFConnector()))
        self.assertEqual(len(refs), 1)
        self.assertEqual(seen, [TOKEN, TOKEN, None, None])

    @unittest.skipUnless(HAS_HUB, "needs huggingface_hub (the index extra)")
    def test_downloads_carry_the_token(self) -> None:
        calls: list = []

        def download(*a, **k):
            calls.append(k.get("token"))
            return "/tmp/x.mp4"

        ref = SimpleNamespace(uri="hf://datasets/org/plain/a.mp4", meta={}, span=None)
        with mock.patch("huggingface_hub.hf_hub_download", download):
            asyncio.run(HFConnector(token=TOKEN).open(ref))
        self.assertEqual(calls, [TOKEN])


class RoutesCheckTheToken(unittest.TestCase):
    def test_a_token_is_for_hf_sources_only(self) -> None:
        body = {"uri": "hf://datasets/org/x", "hf_token": f"  {TOKEN} "}
        _clean_hf_token(body)
        self.assertEqual(body["hf_token"], TOKEN)
        with self.assertRaises(APIError):
            _clean_hf_token({"uri": "s3://bucket/x", "hf_token": TOKEN})
        for bad in (123, "has space", "x" * 300):
            with self.assertRaises(APIError):
                _clean_hf_token({"uri": "hf://datasets/org/x", "hf_token": bad})
        empty = {"uri": "hf://datasets/org/x", "hf_token": ""}
        _clean_hf_token(empty)
        self.assertNotIn("hf_token", empty)


class TokenIsKeptOnlyWhileQueueing(unittest.IsolatedAsyncioTestCase):
    def runner(self):
        r = indexing.ImportRunner.__new__(indexing.ImportRunner)
        r._tokens = {}
        r._worker = "imw_test"
        r.tasks = {}
        r.redis = FakeRedis()
        r.ingest = SimpleNamespace(redis=r.redis)
        return r

    async def test_kept_with_an_expiry_then_forgotten(self) -> None:
        r = self.runner()
        await r._keep_token("imp_1", TOKEN)
        key = "ambient:import:imp_1:hf_token"
        self.assertEqual(r.redis.data[key], TOKEN)
        self.assertEqual(r.redis.ttl[key], indexing._HF_TOKEN_SECONDS)
        r._tokens.clear()                       # another worker: only Redis has it
        self.assertEqual(await r._token("imp_1"), TOKEN)
        await r._forget_token("imp_1")
        self.assertNotIn(key, r.redis.data)
        self.assertIsNone(await r._token("imp_1"))

    async def test_the_import_record_never_holds_it(self) -> None:
        r = self.runner()
        saved: list = []
        r.index = SimpleNamespace(put_import=lambda rec: _record(saved, rec))
        collection = {"id": "col_1", "index": {}}
        started = asyncio.Event()

        async def list_and_queue(*a, **k):
            started.set()

        with mock.patch.object(indexing, "resolve_collection", new=mock.AsyncMock(return_value=collection)), \
                mock.patch.object(indexing, "resolve_index_config",
                                  return_value=indexing.IndexConfig.from_dict({})), \
                mock.patch.object(r, "_list_and_queue", list_and_queue):
            rec = await r.start({"uri": "hf://datasets/org/x", "collection_id": "col_1", "hf_token": TOKEN})
            await started.wait()
        self.assertNotIn(TOKEN, repr(rec))
        self.assertNotIn(TOKEN, repr(saved))
        self.assertEqual(await r._token(rec["id"]), TOKEN)

    async def test_forgotten_when_queueing_ends(self) -> None:
        r = self.runner()
        await r._keep_token("imp_2", TOKEN)
        rec = {"id": "imp_2", "status": "running", "counts": {}}
        r.index = SimpleNamespace(get_import=lambda iid: _done(rec), put_import=lambda x: _done(None))
        await r._queue_refs("imp_2", None, [], {"id": "col_1"}, {}, {})
        self.assertIsNone(await r._token("imp_2"))

    async def test_forgotten_when_listing_fails(self) -> None:
        r = self.runner()
        await r._keep_token("imp_3", TOKEN)
        r.index = SimpleNamespace(get_import=lambda iid: _done({"id": iid}), put_import=lambda x: _done(None))

        async def boom(body):
            raise RuntimeError("gated")

        with mock.patch.object(r, "_list", boom):
            await r._list_and_queue("imp_3", {"id": "col_1"}, None, {"uri": "hf://datasets/org/x"})
        self.assertIsNone(await r._token("imp_3"))


@unittest.skipUnless(HAS_HUB, "needs huggingface_hub (the index extra)")
class ErrorsSayATokenMayHelp(unittest.TestCase):
    def test_codes(self) -> None:
        from huggingface_hub.errors import GatedRepoError, HfHubHTTPError, RepositoryNotFoundError
        from ambient.server.routes.index import _hub_error
        resp = lambda code: mock.Mock(status_code=code, headers={})  # noqa: E731
        gated = GatedRepoError("gated", response=resp(403))
        err = _hub_error(gated).detail["error"]
        self.assertEqual((err["code"], err["details"]["token_given"]), ("hf_gated", False))
        self.assertIn("token", err["message"])
        err = _hub_error(gated, token_given=True).detail["error"]
        self.assertEqual((err["code"], err["details"]["token_given"]), ("hf_gated", True))
        self.assertIn("accept", err["message"])
        missing = RepositoryNotFoundError("nope", response=resp(404))
        self.assertEqual(_hub_error(missing).detail["error"]["code"], "hf_not_found")
        refused = HfHubHTTPError("401 Unauthorized", response=resp(401))
        self.assertEqual(_hub_error(refused, token_given=True).detail["error"]["code"], "hf_token_refused")
        self.assertEqual(_hub_error(refused).status_code, 502)   # no token of the import's own


@unittest.skipUnless(HAS_HUB, "needs huggingface_hub (the index extra)")
class TokenIsCheckedFirst(unittest.IsolatedAsyncioTestCase):
    async def test_a_refused_token_is_named(self) -> None:
        from huggingface_hub.errors import HfHubHTTPError
        from ambient.server.routes.index import _check_hf_token
        refused = HfHubHTTPError("401", response=mock.Mock(status_code=401, headers={}))
        with mock.patch("huggingface_hub.HfApi.whoami", side_effect=refused):
            with self.assertRaises(APIError) as ctx:
                await _check_hf_token({"hf_token": TOKEN})
        self.assertEqual(ctx.exception.detail["error"]["code"], "hf_token_refused")

    async def test_a_failed_check_lets_the_import_answer(self) -> None:
        from ambient.server.routes.index import _check_hf_token
        with mock.patch("huggingface_hub.HfApi.whoami", side_effect=OSError("offline")):
            await _check_hf_token({"hf_token": TOKEN})
        await _check_hf_token({})


async def _done(value):
    return value


async def _record(saved, rec):
    saved.append(dict(rec))


if __name__ == "__main__":
    unittest.main()
