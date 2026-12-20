"""Probes (try_step in the background): a record the caller can follow, stop
and read the end of, and failure records that say where and why. The API
cases run against a real Postgres when one is reachable (skipped otherwise);
no model is called."""
from __future__ import annotations

import asyncio
import dataclasses
import unittest
import unittest.mock

from ambient.jobs import failures
from ambient.jobs.manifest_run import ManifestExecutor
from ambient.jobs.manifest_services import ModelAnswer, ModelCallError
from tests.test_jobs_api import ApiCase
from tests.test_manifest_runs import Fakes


class FailureRecordTest(unittest.TestCase):
    """Messages as the engine and its providers really sent them."""

    def test_a_provider_timeout_behind_openrouter(self):
        rec = failures.describe("server", 'the session ended with an error: error from openrouter.ai: '
                                '{"code": 504, "message": "A Timeout Occurred", "metadata": {"error_type": "timeout"}}',
                                provider="openrouter.ai", relay=True)
        self.assertEqual((rec["where"], rec["kind"], rec["provider_status"]), ("provider", "provider_timeout", 504))
        self.assertEqual(rec["provider_said"], "A Timeout Occurred")
        self.assertTrue(rec["retry"])
        self.assertIn("openrouter.ai", rec["message"])

    def test_a_refusal_carries_the_upstream_providers_words(self):
        raw = ('{\\n  \\"error\\": {\\n    \\"code\\": 400,\\n    \\"message\\": \\"Request contains an invalid '
               'argument.\\",\\n    \\"status\\": \\"INVALID_ARGUMENT\\"\\n  }\\n}\\n')
        msg = ('the session ended with an error: HTTP 400 from openrouter.ai (through the relay): '
               '{"error": {"message": "Provider returned error", "code": 400, "metadata": {"raw": "' + raw
               + '", "provider_name": "Google AI Studio"}}}')
        rec = failures.describe("server", msg, relay=True)
        self.assertEqual((rec["where"], rec["kind"], rec["retry"]), ("provider", "provider_rejected", False))
        self.assertEqual(rec["provider_said"], "Provider returned error: Request contains an invalid argument.")

    def test_too_large_slow_relay_and_gone_relay(self):
        rec = failures.describe("server", 'HTTP 413 from openrouter.ai (through the relay): {"error": {"message": '
                                '"Downloaded image content cannot exceed 30MB", "code": 413}}', relay=True)
        self.assertEqual((rec["kind"], rec["provider_said"]),
                         ("request_too_large", "Downloaded image content cannot exceed 30MB"))
        rec = failures.describe("server", "the session ended with an error: the relay did not answer within 330 s",
                                provider="openrouter.ai", relay=True)
        self.assertEqual((rec["where"], rec["kind"]), ("relay", "relay_timeout"))
        rec = failures.describe("relay_refused", "the relay refused a call: model x/vision-capable is not in "
                                "this relay's allowed models", relay=True)
        self.assertIn("--models", rec["next"])            # not --spend-cap: "capable" is no cap
        rec = failures.describe("relay_refused", "the relay refused a call: spend cap reached: $0.50 of $0.50",
                                relay=True)
        self.assertIn("--spend-cap", rec["next"])
        rec = failures.describe("needs_relay", "no relay is connected for u1", relay=True)
        self.assertEqual((rec["where"], rec["kind"], rec["retry"]), ("relay", "relay_gone", True))
        self.assertIn("reconnects", rec["next"])


class ProbeLimitTest(unittest.IsolatedAsyncioTestCase):
    """A probe gives an agent step as long as the step's own timeout allows."""

    async def test_the_limit_follows_the_agent_steps_timeout(self):
        from unittest import mock

        from ambient.jobs import manifest_run
        files = dict(Fakes().files)
        files["manifest.yaml"] = files["manifest.yaml"].replace(
            "  see:\n    uses: model\n", "  see:\n    uses: agent\n    timeout: 900\n", 1)
        seen = []

        async def wait_for(coro, timeout):
            seen.append(timeout)
            coro.close()
            return {}
        executor = ManifestExecutor(Fakes().services())
        spec = {"executor": "manifest", "manifest": files}
        with mock.patch.object(manifest_run.asyncio, "wait_for", wait_for):
            try:
                await executor.probe(spec, "v1", "see", call=True)
            except Exception:  # noqa: BLE001 - only the limit matters here
                pass
        self.assertEqual(seen, [1020.0])


class ProbeApiTest(ApiCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.fakes = Fakes()
        self.fakes.rows = self.svc.store
        self.svc._loop_task.cancel()
        self.files = dict(self.fakes.files)

    def use(self, **replace) -> None:
        self.svc._manifests = ManifestExecutor(dataclasses.replace(self.fakes.services(), **replace))

    async def probe(self, step: str, wait: float) -> dict:
        r = await self.http.post("/manifests/probe", json={"manifest": self.files, "video_id": "v1", "step": step,
                                                           "call": True, "background": True, "wait": wait})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    async def test_a_quick_step_comes_back_done_with_its_rows(self):
        self.use()
        out = await self.probe("see", 10)
        self.assertEqual(out["status"], "done")
        self.assertTrue(out["id"].startswith("prb_"))
        self.assertEqual(out["result"]["rows"][0]["state"], "ok")
        self.assertEqual((out["paid_by"], out["spent_usd"]), ("the server", 0.01))
        again = (await self.http.get(f"/probes/{out['id']}")).json()
        self.assertEqual((again["status"], again["result"]["rows"][0]["state"]), ("done", "ok"))
        # Once it has ended, a late progress write changes nothing.
        self.assertFalse(await self.svc.store.probe_progress(out["id"], {"phase": "model"}, 0))
        self.assertEqual((await self.http.get(f"/probes/{out['id']}")).json()["progress"]["phase"], "done")

    async def test_a_failed_step_says_where_and_what_it_cost(self):
        async def model(model_id, text, frame_list, schema, options):
            raise ModelCallError("server", 'HTTP 504 from openrouter.ai: {"error": {"message": "A Timeout Occurred",'
                                 ' "code": 504}}', cost_usd=0.003)
        self.use(model=model)
        out = await self.probe("see", 10)
        self.assertEqual(out["status"], "failed")
        err = out["error"]
        self.assertEqual((err["where"], err["kind"], err["provider_said"]),
                         ("provider", "provider_timeout", "A Timeout Occurred"))
        self.assertEqual((err["spent_usd"], err["paid_by"]), (0.003, "the server"))
        self.assertEqual(out["spent_usd"], 0.003)

    async def test_a_long_step_runs_on_and_can_be_stopped(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def model(model_id, text, frame_list, schema, options):
            started.set()
            await release.wait()
            return ModelAnswer({"line": "late"}, 0.01)
        self.use(model=model)
        out = await self.probe("see", 0)
        self.assertEqual(out["status"], "running")
        await asyncio.wait_for(started.wait(), 5)
        await asyncio.sleep(0.1)
        running = (await self.http.get(f"/probes/{out['id']}")).json()
        self.assertEqual((running["status"], running["progress"]["phase"]), ("running", "model"))
        self.assertGreaterEqual(running["phase_seconds"], 0)       # by the engine's clock
        stopped = (await self.http.post(f"/probes/{out['id']}/stop")).json()
        self.assertEqual(stopped["status"], "stopped")
        self.assertEqual(stopped["error"]["kind"], "stopped")
        self.assertEqual((await self.http.get("/probes/prb_0000000000000000")).status_code, 404)

    async def test_an_offline_relay_is_not_labelled_with_the_servers_provider(self):
        self.use()
        r = await self.http.post("/manifests/probe", json={"manifest": self.files, "video_id": "v1", "step": "see",
                                                           "call": True, "background": True, "wait": 10,
                                                           "relay_id": "user-1"})
        out = r.json()
        self.assertEqual((out["paid_by"], out["provider"], out["status"]), ("your relay", None, "failed"))
        self.assertEqual((out["error"]["where"], out["error"]["kind"]), ("relay", "relay_gone"))

    async def test_a_probe_whose_worker_went_quiet_is_lost(self):
        release = asyncio.Event()

        async def model(model_id, text, frame_list, schema, options):
            await release.wait()
            return ModelAnswer({"line": "late"}, 0.01)
        self.use(model=model)
        from unittest import mock

        from ambient.jobs import probes
        slow = mock.patch.object(probes, "HEARTBEAT_SECONDS", 3600)
        slow.start()
        self.addCleanup(slow.stop)
        out = await self.probe("see", 0)
        await asyncio.sleep(0.2)
        task = self.app.state.job_probes.tasks[out["id"]]
        await self.admin.execute(f'UPDATE "{self.schema}".job_probes SET heartbeat_at = now() - interval \'5 minutes\''
                                 ' WHERE id=$1', out["id"])
        view = await self.app.state.job_probes.view(out["id"])
        self.assertEqual(view["status"], "lost")
        self.assertEqual(view["error"]["kind"], "lost")
        task.cancel()
        release.set()


if __name__ == "__main__":
    unittest.main()


class SessionStopTest(unittest.IsolatedAsyncioTestCase):
    """A stop asked for on any worker reaches the worker running the session."""

    async def test_a_stop_flag_cancels_the_running_run(self):
        from types import SimpleNamespace

        from ambient.server import runner as runner_mod
        from tests.test_relay import RedisCase

        case = RedisCase()
        await case.asyncSetUp()
        self.addAsyncCleanup(case.redis.aclose)
        fake = SimpleNamespace(broker=case.broker, session_id=f"ses_{case.rid}", _cancel_requested=False)
        run = asyncio.create_task(asyncio.sleep(30))
        with unittest.mock.patch.object(runner_mod, "STOP_POLL_SECONDS", 0.05):
            watcher = asyncio.create_task(runner_mod.SessionRunner._watch_for_stop(fake, run))
            self.assertTrue(await runner_mod.request_session_stop(case.broker, fake.session_id))
            await asyncio.wait_for(watcher, 5)
        self.assertTrue(run.cancelled() or run.cancelling())
        self.assertTrue(fake._cancel_requested)
        # The flag is used up, so a later run of the session is not stopped by it.
        self.assertIsNone(await case.redis.get(runner_mod._stop_key(fake.session_id)))


class QuietPollingTest(unittest.IsolatedAsyncioTestCase):
    """An agent step looks at its session less often while nothing happens,
    and the engine's requests to itself stay out of the INFO log."""

    async def test_the_poll_backs_off_while_the_session_is_quiet(self):
        import httpx

        from ambient.jobs import manifest_services as ms

        pages = iter([[]] * 6 + [[{"type": "agent.tool_use", "name": "focus_clip", "input": {}}]] + [[]] * 2
                     + [[{"type": "agent.message", "content": [{"type": "text", "text": '{"a": 1}'}]},
                         {"type": "session.status_idle", "stop_reason": "end_turn", "usage": {}}]])
        seq = iter(range(1, 100))

        def handle(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path.endswith("/agents"):
                return httpx.Response(200, json={"id": "agt_1"})
            if path.endswith("/sessions"):
                return httpx.Response(200, json={"id": "ses_1"})
            if request.method == "POST":
                return httpx.Response(200, json={})
            return httpx.Response(200, json={"data": next(pages), "last_seq": next(seq)})

        client = httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="http://engine/v1")
        services = ms.build_services(None, None, None, None, engine=lambda: client)
        waits = []
        real_sleep = asyncio.sleep

        async def sleep(seconds):
            waits.append(round(seconds, 3))
            await real_sleep(0)
        with unittest.mock.patch.object(ms.asyncio, "sleep", sleep):
            answer = await services.agent("v1", "look", {"type": "object"}, {"timeout": 60})
        await client.aclose()
        self.assertEqual(answer.call["answer"], '{"a": 1}')
        quiet = waits[:6]
        self.assertEqual(quiet[0], 0.75)                  # 0.5 grown once: nothing came
        self.assertTrue(all(b >= a for a, b in zip(quiet, quiet[1:])))
        self.assertLessEqual(max(waits), ms.POLL_SECONDS[1])
        self.assertEqual(waits[6], ms.POLL_SECONDS[0])    # an event: look again soon

    def test_only_the_engines_own_requests_leave_the_info_log(self):
        import logging

        from ambient.server.jobs import _NotInProcess

        f = _NotInProcess()

        def rec(level, msg):
            return logging.LogRecord("httpx", level, __file__, 1, msg, None, None)
        self.assertFalse(f.filter(rec(logging.INFO, 'HTTP Request: GET http://engine/v1/sessions/s/events "200 OK"')))
        self.assertTrue(f.filter(rec(logging.INFO, 'HTTP Request: GET https://huggingface.co/api/x "200 OK"')))
        self.assertTrue(f.filter(rec(logging.WARNING, "HTTP Request: GET http://engine/v1/x failed")))
