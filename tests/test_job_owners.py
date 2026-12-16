"""Users' jobs kept apart (X-Ambient-Owner): names, runs, rows and call records
belong to their owner; a user's job names public videos only, runs on their own
relay, has no code steps and publishes nothing. Against a real Postgres when
one is reachable (skipped otherwise). No model is called."""
from __future__ import annotations

import asyncio
import os
import unittest
import uuid
from unittest import mock

import httpx
from fastapi import FastAPI

from ambient.config import settings
from ambient.jobs.manifest import read_folder, recipe_spec
from ambient.jobs.manifest.docs import EXAMPLES
from ambient.jobs.manifest_run import ManifestExecutor
from ambient.jobs.store import JobStore
from ambient.jobs.worker import work
from ambient.server.jobs import JobService
from ambient.server.routes import jobs as jobs_routes
from tests.test_manifest_runs import EGO, Fakes

PG = os.environ.get("TEST_DATABASE_URL") or settings.database_url
SECRET = "test-member-secret-0123456789abcdef0123456789"


def member_headers(owner: str) -> dict:
    """What Studio sends for a user: their id and their member key."""
    from ambient.server.auth import member_key
    with mock.patch.object(settings, "member_key_secret", SECRET):
        return {"x-api-key": member_key(owner), "x-ambient-owner": owner}
FAKE = {"executor": "fake", "fake": {"seconds": 0.02}}
A, B = "user-a", "user-b"


class _Files:
    """vid_pub_* are in the public collection, vid_priv_* in a private one."""

    async def find_files(self, collection_id=None, limit=0, **_):
        if collection_id == "col_pub":
            return [{"video_id": f"vid_pub_{i}"} for i in range(3)]
        if collection_id == "col_priv":
            return [{"video_id": f"vid_priv_{i}"} for i in range(3)]
        return []

    async def get_file(self, video_id):
        if video_id.startswith("vid_pub_"):
            return {"video_id": video_id, "collection_id": "col_pub"}
        if video_id.startswith("vid_priv_"):
            return {"video_id": video_id, "collection_id": "col_priv"}
        return None


class _Index:
    COLS = {"col_pub": {"id": "col_pub", "visibility": "public"}, "col_priv": {"id": "col_priv", "visibility": "private"}}

    async def get_collection(self, ref):
        return self.COLS.get(ref)

    async def list_collections(self):
        return list(self.COLS.values())


def _model_manifest() -> dict:
    files = dict(EXAMPLES["video-record"]["files"])
    files["manifest.yaml"] = files["manifest.yaml"].replace("MODEL_ID", "some-model")
    return {"executor": "manifest", "manifest": files}


class OwnerApiTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        try:
            import asyncpg
            self.admin_db = await asyncpg.connect(PG, timeout=2)
        except Exception as exc:
            self.skipTest(f"no Postgres: {exc}")
        self.schema = f"job_owners_{uuid.uuid4().hex[:10]}"
        self.app = FastAPI()
        self.app.include_router(jobs_routes.router)
        self.app.state.store = _Files()
        self.app.state.index = _Index()
        self.svc = JobService(self.app, broker=None, store=JobStore(PG, schema=self.schema))
        self.app.state.jobs = self.svc
        with mock.patch.object(settings, "jobs_poll_seconds", 0.2):
            await self.svc.start()
        self.prices = mock.patch.object(settings, "model_prices", '{"some-model": {"input_per_mtok": 1, "output_per_mtok": 1}}')
        self.prices.start()
        self.secret = mock.patch.object(settings, "member_key_secret", SECRET)
        self.secret.start()

        def client(owner=None):
            headers = member_headers(owner) if owner else {"x-api-key": settings.api_key}
            return httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://t/v1/jobs",
                                     headers=headers)
        self.admin, self.a, self.b = client(), client(A), client(B)

    async def asyncTearDown(self) -> None:
        self.prices.stop()
        self.secret.stop()
        for c in (self.admin, self.a, self.b):
            await c.aclose()
        await self.svc.stop()
        await self.admin_db.execute(f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE')
        await self.admin_db.close()

    async def test_names_belong_to_their_owner(self):
        for c, label in ((self.a, "a"), (self.b, "b"), (self.admin, "shared")):
            spec = _model_manifest()
            spec["manifest"]["prompts/record.md"] += f"\n({label})\n"
            r = await c.post("/recipes", json={"name": "same", "spec": spec})
            self.assertEqual((r.status_code, r.json()["version"]), (201, 1), r.text)
        got = {label: (await c.get("/recipes/same")).json()["spec"]["manifest"]["prompts/record.md"][-12:]
               for c, label in ((self.a, "a"), (self.b, "b"), (self.admin, "shared"))}
        self.assertIn("(a)", got["a"])
        self.assertIn("(b)", got["b"])
        self.assertIn("(shared)", got["shared"])
        await self.a.post("/samples", json={"name": "s", "items": ["vid_pub_0"]})
        self.assertEqual((await self.a.get("/samples/s")).status_code, 200)
        self.assertEqual((await self.b.get("/samples/s")).status_code, 404)
        self.assertEqual((await self.admin.get("/samples/s")).status_code, 404)

    async def test_a_users_run_is_theirs_alone_and_admins_see_every_run(self):
        await self.a.post("/recipes", json={"name": "r", "spec": _model_manifest()})
        r = await self.a.post("/runs", json={"recipe": "r", "items": ["vid_pub_0"], "budget_usd": 0.1})
        self.assertEqual(r.status_code, 201, r.text)
        run = r.json()
        self.assertEqual((run["owner"], run["relay_id"]), (A, A))       # their own relay, always
        self.assertIn("a user's run publishes no layer: its rows stay with the run", run["warnings"])
        rid = run["id"]
        for path in (f"/runs/{rid}", f"/runs/{rid}/items", f"/runs/{rid}/steps", f"/runs/{rid}/rows?step=record",
                     f"/runs/{rid}/compare/{rid}"):
            self.assertEqual((await self.b.get(path)).status_code, 404, path)
            self.assertEqual((await self.a.get(path)).status_code, 200, path)
        for action in ("pause", "resume", "cancel", "retry"):
            self.assertEqual((await self.b.post(f"/runs/{rid}/{action}")).status_code, 404, action)
        self.assertEqual([x["id"] for x in (await self.b.get("/runs")).json()["data"]], [])
        self.assertIn(rid, [x["id"] for x in (await self.a.get("/runs")).json()["data"]])
        # The recipe a run used, from its owner's space: the admin's own space has none.
        self.assertEqual((await self.admin.get("/recipes/r")).status_code, 404)
        rec = await self.admin.get(f"/runs/{rid}/recipe")
        self.assertEqual((rec.status_code, rec.json()["owner"], rec.json()["name"]), (200, A, "r"))
        self.assertEqual((await self.a.get(f"/runs/{rid}/recipe")).status_code, 200)
        self.assertEqual((await self.b.get(f"/runs/{rid}/recipe")).status_code, 404)
        everyone = {x["id"]: x["owner"] for x in (await self.admin.get("/runs")).json()["data"]}
        self.assertEqual(everyone.get(rid), A)
        self.assertEqual((await self.admin.get(f"/runs/{rid}")).status_code, 200)

    async def test_a_user_names_public_videos_only(self):
        await self.a.post("/recipes", json={"name": "r", "spec": _model_manifest()})
        base = {"recipe": "r", "budget_usd": 0.1}
        self.assertEqual((await self.a.post("/runs", json={**base, "items": ["vid_priv_0"]})).status_code, 404)
        self.assertEqual((await self.a.post("/runs", json={**base, "items": ["vid_pub_0", "vid_priv_1"]})).status_code, 404)
        self.assertEqual((await self.a.post("/runs", json={**base, "collection_id": "col_priv"})).status_code, 404)
        self.assertEqual((await self.a.post("/runs", json={**base, "collection_id": "col_pub"})).status_code, 201)
        self.assertEqual((await self.a.post("/samples", json={"name": "s", "items": ["vid_priv_0"]})).status_code, 404)
        probe = await self.a.post("/manifests/probe", json={"recipe": "r", "video_id": "vid_priv_0", "step": "record"})
        self.assertEqual(probe.status_code, 404)
        # Admins are not held to this.
        await self.admin.post("/recipes", json={"name": "r", "spec": _model_manifest()})
        self.assertEqual((await self.admin.post("/runs", json={**base, "items": ["vid_priv_0"]})).status_code, 201)

    async def test_what_a_user_may_save_and_run(self):
        ego = {"executor": "manifest", "manifest": read_folder(EGO)}      # has code steps
        r = await self.a.post("/recipes", json={"name": "ego", "spec": ego})
        self.assertEqual((r.status_code, r.json()["detail"]["error"]["code"]), (403, "code_steps_not_allowed"))
        self.assertEqual((await self.admin.post("/recipes", json={"name": "ego", "spec": ego})).status_code, 201)
        self.assertEqual((await self.a.post("/recipes", json={"name": "f", "spec": FAKE})).status_code, 403)
        probe = await self.a.post("/manifests/probe", json={"manifest": ego["manifest"], "video_id": "vid_pub_0",
                                                            "step": "see"})
        self.assertEqual(probe.status_code, 403)
        await self.a.post("/recipes", json={"name": "r", "spec": _model_manifest()})
        other = await self.a.post("/runs", json={"recipe": "r", "items": ["vid_pub_0"], "budget_usd": 0.1,
                                                 "relay_id": B})
        self.assertEqual(other.status_code, 403)                  # never someone else's relay

    async def test_who_a_request_is_for_comes_from_its_key(self):
        async def status(headers):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),
                                         base_url="http://t/v1/jobs", headers=headers) as c:
                return (await c.get("/runs")).status_code
        a_key = member_headers(A)["x-api-key"]
        self.assertEqual(await status({"x-api-key": a_key}), 401)                          # no user named
        self.assertEqual(await status({"x-api-key": a_key, "x-ambient-owner": B}), 401)    # another user's key
        self.assertEqual(await status({"x-api-key": settings.api_key, "x-ambient-owner": A}), 403)
        self.assertEqual(await status({"x-api-key": a_key, "x-ambient-owner": A}), 200)
        with mock.patch.object(settings, "api_key_read", "read-key"):
            self.assertEqual(await status({"x-api-key": "read-key", "x-ambient-owner": A}), 403)
        with mock.patch.object(settings, "member_key_secret", "another-secret-0123456789abcdef0123"):
            self.assertEqual(await status({"x-api-key": a_key, "x-ambient-owner": A}), 401)   # rotated
        with mock.patch.object(settings, "member_key_secret", None):
            self.assertEqual(await status({"x-api-key": a_key, "x-ambient-owner": A}), 401)   # none set


class OwnerRowsTest(unittest.IsolatedAsyncioTestCase):
    """Rows are reused only within an owner, through the executor and the store."""

    async def asyncSetUp(self) -> None:
        try:
            import asyncpg
            self.admin_db = await asyncpg.connect(PG, timeout=2)
        except Exception as exc:
            self.skipTest(f"no Postgres: {exc}")
        self.schema = f"job_owner_rows_{uuid.uuid4().hex[:10]}"
        self.store = JobStore(PG, schema=self.schema)
        await self.store.connect()

    async def asyncTearDown(self) -> None:
        await self.store.close()
        await self.admin_db.execute(f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE')
        await self.admin_db.close()

    async def video(self, f: Fakes, owner=None):
        spec = {**f.spec(), "_run_kind": "full"}
        if owner:
            spec["_owner"] = owner
        calls_before = sum(f.calls.values())
        await ManifestExecutor(f.services()).run(spec, "v1", 1)
        return sum(f.calls.values()) - calls_before

    async def test_a_users_rows_reach_no_one_else(self):
        f = Fakes()
        f.rows = self.store
        made = await self.video(f, A)
        self.assertGreater(made, 0)
        self.assertEqual(f.published, {})                      # a user's run publishes nothing
        self.assertEqual(await self.video(f, A), 0)            # their own rows: reused
        self.assertEqual(await self.video(f, B), made)         # another user's: made again
        self.assertEqual(await self.video(f), made)            # the shared space's: made again
        self.assertTrue(f.published)                           # an admin's full run publishes
        self.assertEqual(await self.video(f), 0)

    async def test_call_records_and_runs_by_owner(self):
        f = Fakes()
        f.rows = self.store
        await self.video(f, A)
        mine = await self.admin_db.fetch(f'SELECT call_id, owner FROM "{self.schema}".job_calls')
        self.assertTrue(mine and all(r["owner"] == A for r in mine))
        cid = mine[0]["call_id"]
        self.assertIsNotNone(await self.store.get_call(cid, A))
        self.assertIsNone(await self.store.get_call(cid, B))
        self.assertIsNotNone(await self.store.get_call(cid))   # admins: any owner's
        version = await self.store.save_recipe("ego", recipe_spec(f.files), owner=A)
        run_id = await self.store.create_run("ego", version, ["v1"], owner=A, kind="full")
        self.assertIsNone(await self.store.get_run(run_id, B))
        self.assertEqual((await self.store.get_run(run_id, A))["owner"], A)
        self.assertEqual(await work(self.store, run_id, executor=ManifestExecutor(f.services()), poll_seconds=0.05),
                         "done")
        self.assertEqual(f.published, {})

    async def test_old_tables_are_moved_to_owner_keys(self):
        """An engine that ran before owners existed: its rows become the shared space's."""
        schema = f"job_owner_migrate_{uuid.uuid4().hex[:8]}"
        await self.admin_db.execute(f'CREATE SCHEMA "{schema}"')
        try:
            await self.admin_db.execute(f'''
                CREATE TABLE "{schema}".job_recipes (name TEXT NOT NULL, version INTEGER NOT NULL, spec JSONB NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now(), PRIMARY KEY (name, version));
                INSERT INTO "{schema}".job_recipes(name, version, spec) VALUES ('old', 1, '{{"executor": "fake"}}');
                CREATE TABLE "{schema}".job_samples (name TEXT PRIMARY KEY, items JSONB NOT NULL,
                    expected JSONB NOT NULL DEFAULT '{{}}'::jsonb, created_at TIMESTAMPTZ NOT NULL DEFAULT now());
                CREATE TABLE "{schema}".job_step_rows (step_hash TEXT NOT NULL, row_id TEXT NOT NULL,
                    video_id TEXT NOT NULL, step TEXT NOT NULL, manifest TEXT NOT NULL, state TEXT NOT NULL,
                    output JSONB, error_kind TEXT, error TEXT, attempts INTEGER NOT NULL DEFAULT 1,
                    cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0, created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(), PRIMARY KEY (step_hash, row_id));''')
            store = JobStore(PG, schema=schema)
            await store.connect()
            try:
                self.assertEqual((await store.get_recipe("old"))["owner"], "")
                self.assertEqual(await store.save_recipe("old", {"executor": "fake"}, owner=A), 1)
                await store.connect()                                    # running it again changes nothing
                await store.close()
            finally:
                await store.close()
            pk = await self.admin_db.fetch(f'''
                SELECT a.attname FROM pg_index i JOIN pg_attribute a ON a.attrelid = i.indrelid
                AND a.attnum = ANY(i.indkey) WHERE i.indrelid = '"{schema}".job_step_rows'::regclass AND i.indisprimary''')
            self.assertEqual({r["attname"] for r in pk}, {"owner", "step_hash", "row_id"})
        finally:
            await self.admin_db.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


class OwnerSessionTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_users_agent_step_session_is_in_the_public_scope(self):
        import json
        from ambient.jobs.manifest_services import build_services

        seen: list[tuple[str, str]] = []
        owners: dict[str, str] = {}
        keys: dict[str, str] = {}

        def handle(req: httpx.Request) -> httpx.Response:
            seen.append((req.url.path, req.headers.get("x-ambient-scope") or ""))
            owners[req.url.path] = req.headers.get("x-ambient-owner") or ""
            keys[req.url.path] = req.headers.get("x-api-key") or ""
            if req.url.path.endswith("/agents"):
                return httpx.Response(200, json={"id": "agt_1"})
            if req.url.path.endswith("/sessions"):
                return httpx.Response(201, json={"id": "ses_1"})
            if req.method == "POST":
                return httpx.Response(200, json={"seq": 1})
            return httpx.Response(200, json={"last_seq": 1, "data": [
                {"type": "agent.message", "content": [{"type": "text", "text": json.dumps({"ok": True})}]},
                {"type": "session.status_idle", "stop_reason": "end_turn", "usage": {}}]})

        client = httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="http://engine/v1",
                                   headers={"x-api-key": "the-full-key"})
        svc = build_services(None, None, None, None, engine=lambda: client)
        with mock.patch.object(settings, "member_key_secret", SECRET):
            await svc.agent("vid_pub_0", "Make a record", {"type": "object"},
                            {"public": True, "relay_id": A, "owner": A})
        # The session is opened, used and read with the user's member key: theirs,
        # and in the public scope. The agent definition is made without it.
        self.assertEqual(owners["/v1/sessions"], A)
        self.assertEqual(owners["/v1/sessions/ses_1/events"], A)
        self.assertEqual(keys["/v1/sessions"], member_headers(A)["x-api-key"])
        self.assertEqual(owners["/v1/agents"], "")
        self.assertNotEqual(keys["/v1/agents"], keys["/v1/sessions"])
        await client.aclose()


class _Request:
    def __init__(self, headers=None, store=None, index=None, session_id=None, read_only=False):
        from types import SimpleNamespace
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}
        self.app = SimpleNamespace(state=SimpleNamespace(store=store, index=index))
        self.path_params = {"session_id": session_id} if session_id else {}
        # As require_api_key leaves it after a member key for that user.
        self.state = SimpleNamespace(read_only=read_only, owner=self.headers.get("x-ambient-owner"))
        self.method = "GET"
        self.scope = {"route": SimpleNamespace(path="/v1/sessions/{session_id}")} if session_id else {}


class OwnedSessionTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        from tests.test_sdk_compat import _FakeAgentStore, _FakeRequest
        from ambient.server.routes import managed_agents as ma
        self.ma = ma
        self.store = _FakeAgentStore()
        self.agent = await ma.create_agent(_FakeRequest(self.store), {"name": "n", "model": "vision/model"})

    async def test_a_users_session_is_theirs_and_on_their_relay(self):
        from ambient.server import relay
        from ambient.server.errors import APIError
        body = {"agent": self.agent["id"], "metadata": {"video_id": "vid_pub_0"}}
        with mock.patch.object(relay, "check_session_model", return_value=None):
            # Until members can run a relay: theirs, on the server's key.
            rec = await self.ma.build_session_record(body, self.store, owner=A)
            self.assertEqual((rec["owner"], rec["relay_id"]), (A, None))
            # Asked for (an agent step of their job), or required: on their relay.
            rec = await self.ma.build_session_record(
                {**body, "metadata": {**body["metadata"], "relay_id": A}}, self.store, owner=A)
            self.assertEqual(rec["relay_id"], A)
            with mock.patch.object(settings, "member_sessions_need_relay", True):
                rec = await self.ma.build_session_record(body, self.store, owner=A)
            self.assertEqual((rec["owner"], rec["relay_id"]), (A, A))
            with self.assertRaises(APIError) as ctx:
                await self.ma.build_session_record(
                    {**body, "metadata": {**body["metadata"], "relay_id": B}}, self.store, owner=A)
            self.assertEqual(ctx.exception.status_code, 403)
        rec = await self.ma.build_session_record(body, self.store)
        self.assertIsNone(rec["owner"])                                # an admin's, as before

    async def test_only_its_owner_reaches_a_users_session(self):
        from ambient.server.errors import APIError
        from ambient.server.scope import require_scope_allows

        class Sessions(_Files):
            async def get_session(self, sid):
                return {"session_id": sid, "owner": A, "video_id": "vid_pub_0"} if sid == "ses_a" else None
        with self.assertRaises(APIError) as ctx:
            await require_scope_allows(_Request({"x-ambient-owner": B}, Sessions(), _Index(), session_id="ses_a"))
        self.assertEqual(ctx.exception.status_code, 404)
        await require_scope_allows(_Request({"x-ambient-owner": A}, Sessions(), _Index(), session_id="ses_a"))
        await require_scope_allows(_Request({}, Sessions(), _Index(), session_id="ses_a"))          # an admin
        # Nor the read key or the public scope, though its video is public.
        for headers, read_only in (({}, True), ({"x-ambient-scope": "public"}, False)):
            with self.assertRaises(APIError):
                await require_scope_allows(_Request(headers, Sessions(), _Index(), session_id="ses_a",
                                                    read_only=read_only))

    async def test_a_users_session_covers_public_videos_only(self):
        from ambient.server.errors import APIError
        from ambient.server.scope import check_session
        req = _Request({"x-ambient-owner": A}, _Files(), _Index())
        await check_session(req, {"video_id": "vid_pub_0"}, public=True)
        for record in ({"video_id": "vid_priv_0"}, {"video_ids": ["vid_pub_0", "vid_priv_1"]},
                       {"collection_id": "col_priv"}):
            with self.assertRaises(APIError, msg=record):
                await check_session(req, record, public=True)
        await check_session(req, {"collection_id": "col_pub"}, public=True)


class RelayNamingTest(unittest.IsolatedAsyncioTestCase):
    """Only a relay's own user, or an admin, may send a session to it."""

    async def asyncSetUp(self) -> None:
        from types import SimpleNamespace
        from ambient.server.routes import managed_agents as ma
        self.app = FastAPI()
        self.app.include_router(ma.router)
        self.app.state.store = SimpleNamespace()          # never reached: refused first
        self.app.state.broker = SimpleNamespace(redis=None)
        self.patches = [mock.patch.object(settings, "member_key_secret", SECRET),
                        mock.patch.object(settings, "api_key_read", "read-key")]
        for p in self.patches:
            p.start()

    async def asyncTearDown(self) -> None:
        for p in self.patches:
            p.stop()

    async def status(self, headers, relay_id):
        body = {"metadata": {"video_id": "vid_pub_0", "relay_id": relay_id}}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app, raise_app_exceptions=False),
                                     base_url="http://t/v1") as c:
            return (await c.post("/sessions", json=body, headers=headers)).status_code

    async def test_the_public_scope_cannot_name_a_relay(self):
        self.assertEqual(await self.status({"x-api-key": "read-key"}, B), 403)
        self.assertEqual(await self.status({"x-api-key": settings.api_key, "x-ambient-scope": "public"}, B), 403)
        # (A member naming another member's relay: OwnedSessionTest.)
        # Their own relay, or an admin's choice, gets past this check (and fails later on the fake store).
        self.assertNotEqual(await self.status(member_headers(A), A), 403)
        self.assertNotEqual(await self.status({"x-api-key": settings.api_key}, B), 403)


class BatchedCheckTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_long_list_is_checked_a_batch_at_a_time(self):
        from ambient.server.errors import APIError
        from ambient.server.scope import public_video_ids

        class Store(_Files):
            def __init__(self):
                self.batches = []

            async def collections_of(self, ids):
                self.batches.append(len(ids))
                return {i: ("col_pub" if i.startswith("vid_pub_") else "col_priv") for i in ids
                        if i.startswith(("vid_pub_", "vid_priv_"))}

            async def get_file(self, video_id):
                raise AssertionError("looked up one at a time")
        store = Store()
        ids = [f"vid_pub_{i}" for i in range(12000)]
        await public_video_ids(_Request({}, store, _Index()), ids)
        self.assertEqual(store.batches, [5000, 5000, 2000])
        with self.assertRaises(APIError):
            await public_video_ids(_Request({}, Store(), _Index()), ids[:10] + ["vid_priv_3"])
        with self.assertRaises(APIError):
            await public_video_ids(_Request({}, Store(), _Index()), ["nope"])
        # A store without the batch lookup still works, one video at a time.
        await public_video_ids(_Request({}, _Files(), _Index()), ["vid_pub_1"])


class MemberKeyTest(unittest.TestCase):
    def test_keys_are_per_user_and_the_secret_is_checked_at_start(self):
        from ambient.server.auth import api_key_config_error, member_key
        with mock.patch.object(settings, "member_key_secret", SECRET):
            self.assertNotEqual(member_key(A), member_key(B))
            self.assertEqual(member_key(A), member_key(A))
        with mock.patch.object(settings, "member_key_secret", None):
            with self.assertRaises(RuntimeError):
                member_key(A)
        with mock.patch.multiple(settings, api_key="k" * 40, api_key_read=None, member_key_secret="short"):
            self.assertIn("at least 32", api_key_config_error())
        with mock.patch.multiple(settings, api_key="k" * 40, api_key_read=None, member_key_secret="k" * 40):
            self.assertIn("must differ", api_key_config_error())
        with mock.patch.multiple(settings, api_key="k" * 40, api_key_read=None, member_key_secret=SECRET):
            self.assertIsNone(api_key_config_error())


class MemberRelayTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_member_reaches_only_their_own_relay(self):
        from types import SimpleNamespace
        from ambient.server.routes import relay as relay_routes
        app = FastAPI()
        app.include_router(relay_routes.router)
        app.state.broker = SimpleNamespace(redis=None)
        with mock.patch.object(settings, "member_key_secret", SECRET):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t/v1/relay",
                                         headers=member_headers(A)) as c:
                self.assertEqual((await c.get(f"/{B}")).status_code, 404)
                self.assertEqual((await c.get(f"/{A}")).status_code, 503)   # theirs (this test has no Redis)


if __name__ == "__main__":
    unittest.main()
