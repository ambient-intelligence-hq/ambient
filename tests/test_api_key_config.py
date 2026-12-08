"""The server refuses the built-in API key unless it is clearly a local setup."""
import unittest
from unittest import mock

from ambient.config import settings
from ambient.server.auth import api_key_config_error


def _with(**kw):
    return mock.patch.multiple(settings, **kw)


class ApiKeyConfigTest(unittest.TestCase):
    def test_default_key_on_loopback_is_allowed(self):
        with _with(api_key="dev-token", server_host="127.0.0.1", allow_default_api_key=False):
            self.assertIsNone(api_key_config_error())

    def test_default_key_on_public_host_is_refused(self):
        with _with(api_key="dev-token", server_host="0.0.0.0", allow_default_api_key=False):
            self.assertIn("API_KEY", api_key_config_error())

    def test_empty_key_on_public_host_is_refused(self):
        with _with(api_key="", server_host="0.0.0.0", allow_default_api_key=False):
            self.assertIsNotNone(api_key_config_error())

    def test_default_key_allowed_when_opted_in(self):
        with _with(api_key="dev-token", server_host="0.0.0.0", allow_default_api_key=True):
            self.assertIsNone(api_key_config_error())

    def test_real_key_on_public_host_is_allowed(self):
        with _with(api_key="a-long-random-value", server_host="0.0.0.0", allow_default_api_key=False):
            self.assertIsNone(api_key_config_error())


if __name__ == "__main__":
    unittest.main()
