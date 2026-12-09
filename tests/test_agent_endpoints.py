"""Which hosts an agent's base_url may point at (ambient/server/endpoints.py)."""
from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest import mock

from ambient.config import settings
from ambient.server import endpoints
from ambient.server.errors import APIError
from ambient.server.routes import managed_agents as ma


def _cfg(allowlist=None, llm="https://openrouter.ai/api/v1", agent=None):
    return mock.patch.multiple(settings, agent_base_url_allowlist=allowlist,
                               llm_base_url=llm, agent_base_url=agent)


class AllowedTests(unittest.TestCase):
    def test_default_is_the_engines_own_hosts(self):
        with _cfg(agent="http://vllm.internal:8000/v1"):
            self.assertTrue(endpoints.allowed("https://openrouter.ai/api/v1"))
            self.assertTrue(endpoints.allowed("https://OpenRouter.ai/other/path"))
            self.assertTrue(endpoints.allowed("http://vllm.internal:8000/v1"))
            self.assertFalse(endpoints.allowed("https://example.com/v1"))
            self.assertFalse(endpoints.allowed("http://169.254.169.254/latest/meta-data"))
            self.assertFalse(endpoints.allowed("http://localhost:6379"))

    def test_own_host_means_the_same_port(self):
        with _cfg(llm="http://localhost:8000/v1"):
            self.assertTrue(endpoints.allowed("http://localhost:8000/other"))
            for url in ("http://localhost:6379", "http://localhost:5432/x", "http://localhost/v1",
                        "http://localhost:notaport/v1"):
                self.assertFalse(endpoints.allowed(url), url)
        with _cfg():
            self.assertTrue(endpoints.allowed("https://openrouter.ai:443/api/v1"))
            self.assertFalse(endpoints.allowed("http://openrouter.ai/api/v1"))
            self.assertFalse(endpoints.allowed("https://openrouter.ai:8443/api/v1"))

    def test_lookalike_hosts_are_refused(self):
        with _cfg():
            for url in ("https://openrouter.ai.example.com/v1", "https://notopenrouter.ai/v1",
                        "https://example.com/openrouter.ai", "https://openrouter.ai@example.com/v1"):
                self.assertFalse(endpoints.allowed(url), url)

    def test_only_http_and_https(self):
        with _cfg(allowlist="*"):
            self.assertTrue(endpoints.allowed("https://anything.example/v1"))
            for url in ("file:///etc/passwd", "ftp://openrouter.ai/x", "openrouter.ai/api/v1", "https://"):
                self.assertFalse(endpoints.allowed(url), url)

    def test_listed_hosts_ports_and_wildcards(self):
        with _cfg(allowlist="api.openai.com, llm.internal:8000, *.modal.run"):
            self.assertTrue(endpoints.allowed("https://api.openai.com/v1"))
            self.assertTrue(endpoints.allowed("http://llm.internal:8000/v1"))
            self.assertFalse(endpoints.allowed("http://llm.internal:9000/v1"))   # other port
            self.assertTrue(endpoints.allowed("https://me--app.modal.run/v1"))
            self.assertFalse(endpoints.allowed("https://modal.run/v1"))          # not a subdomain
            self.assertFalse(endpoints.allowed("https://evilmodal.run/v1"))
            self.assertTrue(endpoints.allowed("https://openrouter.ai/api/v1"))   # own host still fine

    def test_check_base_url(self):
        with _cfg():
            self.assertIsNone(endpoints.check_base_url(None))
            self.assertIsNone(endpoints.check_base_url(""))
            self.assertEqual(endpoints.check_base_url(" https://openrouter.ai/api/v1 "),
                             "https://openrouter.ai/api/v1")
            with self.assertRaises(APIError) as ctx:
                endpoints.check_base_url("https://example.com/v1")
            self.assertEqual(ctx.exception.status_code, 400)
            self.assertIn("AGENT_BASE_URL_ALLOWLIST", ctx.exception.detail["error"]["message"])
            with self.assertRaises(APIError):
                endpoints.check_base_url(["https://openrouter.ai"])


class RouteTests(unittest.IsolatedAsyncioTestCase):
    def _request(self, agents):
        class Store:
            async def put_agent(self, rec):
                agents[rec["id"]] = rec

            async def get_agent(self, agent_id):
                return agents.get(agent_id)

        return SimpleNamespace(headers={}, app=SimpleNamespace(state=SimpleNamespace(store=Store())))

    async def test_create_agent_refuses_an_unlisted_host(self):
        agents: dict = {}
        with _cfg():
            with self.assertRaises(APIError) as ctx:
                await ma.create_agent(self._request(agents), {"name": "x", "base_url": "http://10.0.0.5:9200"})
            self.assertEqual(ctx.exception.status_code, 400)
            self.assertEqual(agents, {})
            await ma.create_agent(self._request(agents), {"name": "ok", "base_url": "https://openrouter.ai/api/v1"})
            await ma.create_agent(self._request(agents), {"name": "plain"})
        self.assertEqual(sorted(a["base_url"] or "" for a in agents.values()),
                         ["", "https://openrouter.ai/api/v1"])

    async def test_a_stored_agent_with_an_unlisted_host_cannot_start_a_session(self):
        agents = {"agt_old": {"id": "agt_old", "version": 1, "model": "m", "base_url": "https://example.com/v1"}}
        store = self._request(agents).app.state.store
        with _cfg():
            with self.assertRaises(APIError) as ctx:
                await ma.build_session_record({"agent": "agt_old", "metadata": {"video_id": "v"}}, store)
        self.assertEqual(ctx.exception.status_code, 400)


if __name__ == "__main__":
    unittest.main()
