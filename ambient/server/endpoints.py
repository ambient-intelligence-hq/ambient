"""Which LLM endpoints an agent definition may point at.

An agent can carry its own ``base_url`` (and key) so a Studio agent definition
can use another provider. The engine calls that URL from its own network, so
the hosts are limited to a list:

- ``AGENT_BASE_URL_ALLOWLIST`` unset: only the hosts of the engine's own
  ``LLM_BASE_URL`` and ``AGENT_BASE_URL``.
- A comma-separated list of hosts (``openrouter.ai, llm.internal:8000``): those
  hosts as well. An entry with a port matches that port only; ``*.example.com``
  matches subdomains.
- ``*``: any host.
"""
from __future__ import annotations

from typing import Optional
from urllib.parse import urlsplit

from ambient.config import settings
from ambient.server.errors import bad_request


def _host_port(url: str) -> tuple[str, Optional[int]]:
    parts = urlsplit(url if "//" in url else f"//{url}")
    return (parts.hostname or "").lower(), parts.port


def _entries() -> list[str]:
    raw = settings.agent_base_url_allowlist or ""
    return [e.strip().lower() for e in raw.split(",") if e.strip()]


def _matches(entry: str, host: str, port: Optional[int]) -> bool:
    if entry.startswith("*."):
        return host.endswith(entry[1:]) and host != entry[2:]
    want_host, want_port = _host_port(entry)
    return host == want_host and (want_port is None or want_port == port)


_DEFAULT_PORTS = {"http": 80, "https": 443}


def _origin(url: str) -> tuple[str, Optional[int]]:
    """Host and the port actually connected to (the scheme's default when none is written)."""
    parts = urlsplit(url if "//" in url else f"//{url}")
    try:
        port = parts.port
    except ValueError:
        port = None
    return (parts.hostname or "").lower(), port or _DEFAULT_PORTS.get(parts.scheme.lower())


def allowed(base_url: str) -> bool:
    parts = urlsplit(base_url)
    try:
        host, port = (parts.hostname or "").lower(), parts.port
    except ValueError:      # a port that is not a number
        return False
    if parts.scheme not in ("http", "https") or not host:
        return False
    entries = _entries()
    if "*" in entries:
        return True
    # The engine's own endpoints: the same host on the same port, not every
    # service that happens to run on that host.
    own = [u for u in (settings.llm_base_url, settings.agent_base_url) if u]
    if any(_origin(u) == _origin(base_url) for u in own):
        return True
    return any(_matches(e, host, port) for e in entries)


def check_base_url(base_url: object) -> Optional[str]:
    """Return the agent's base_url if it may be used, None if there is none; 400 otherwise."""
    if base_url in (None, ""):
        return None
    if not isinstance(base_url, str):
        raise bad_request("agent.base_url must be a string")
    if not allowed(base_url.strip()):
        host = urlsplit(base_url.strip()).hostname or base_url
        raise bad_request(
            f"agent.base_url host {host!r} is not allowed on this server. An operator can add "
            "it to AGENT_BASE_URL_ALLOWLIST.")
    return base_url.strip()
