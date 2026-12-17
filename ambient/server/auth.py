import hashlib
import hmac
import re

from fastapi import Header, Request

from ambient.config import settings
from ambient.server.errors import APIError, unauthorized


DEFAULT_API_KEY = "dev-token"
OWNER_HEADER = "x-ambient-owner"
OWNER_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
MIN_MEMBER_SECRET = 32
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def api_key_config_error() -> str | None:
    """Why the server must not start with its current API key, or None if it may.

    The built-in key is public knowledge, so it is only accepted when the server
    listens on loopback, or when ALLOW_DEFAULT_API_KEY is set on purpose."""
    key = (settings.api_key or "").strip()
    read = (settings.api_key_read or "").strip()
    secret = (settings.member_key_secret or "").strip()
    if read and read == key:
        return "API_KEY_READ must differ from API_KEY: the same value would give full access."
    if secret and secret in (key, read):
        return "MEMBER_KEY_SECRET must differ from API_KEY and API_KEY_READ."
    if secret and len(secret) < MIN_MEMBER_SECRET:
        return (f"MEMBER_KEY_SECRET must be at least {MIN_MEMBER_SECRET} characters "
                "(e.g. `openssl rand -hex 32`).")
    if key and key != DEFAULT_API_KEY:
        return None
    if settings.server_host in _LOOPBACK_HOSTS or settings.allow_default_api_key:
        return None
    return (
        f"API_KEY is unset or the default ({DEFAULT_API_KEY!r}) while listening on "
        f"{settings.server_host}. Set API_KEY to a long random value "
        "(e.g. `openssl rand -hex 32`), or set ALLOW_DEFAULT_API_KEY=1 for a "
        "private development stack."
    )


def _same(a: str, b: str | None) -> bool:
    return bool(b) and hmac.compare_digest(a.encode(), b.strip().encode())


def member_key(owner: str) -> str:
    """The key a request for user `owner` carries: HMAC-SHA256 of the id under
    MEMBER_KEY_SECRET, in hex. Studio computes the same. Rotating the secret
    ends every member key at once."""
    secret = (settings.member_key_secret or "").strip()
    if not secret:
        raise RuntimeError("MEMBER_KEY_SECRET is not set, so there are no member keys")
    return hmac.new(secret.encode(), owner.encode(), hashlib.sha256).hexdigest()


async def require_api_key(
    request: Request,
    x_api_key: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
) -> None:
    """Auth for the Managed Agents protocol.

    The Anthropic SDK sends the key as `x-api-key`. We also accept
    `Authorization: Bearer <key>` so the same token works for curl/Postman. The
    key is never read from the URL: browsers get media through
    `GET /files/{id}/url` (see ambient/server/media_urls.py) or a proxy that
    adds the header.

    Three kinds of key are accepted. ``API_KEY`` is an admin's and may do
    everything. ``API_KEY_READ``, when set, is held to the public scope
    (ambient/server/scope.py): public collections and their videos, search and
    sessions over them, and no changes. A member key acts for one user: the
    request names them in ``X-Ambient-Owner`` and its key is ``member_key`` of
    that id. It is locked to that user's jobs and sessions and to public data.

    Neither of the first two keys may name a user: an admin request never
    carries a user's identity, and a user's request can never run as an
    admin's (with the plain header on the full key, forgetting the header
    would have done exactly that).
    """
    token: str | None = None
    if x_api_key:
        token = x_api_key.strip()
    elif authorization and authorization.lower().startswith("bearer "):
        token = authorization.split(" ", 1)[1].strip()
    if not token:
        raise unauthorized("missing x-api-key (or Authorization: Bearer) header")
    owner = (request.headers.get(OWNER_HEADER) or "").strip()
    if _same(token, settings.api_key) or _same(token, settings.api_key_read):
        if owner:
            raise APIError(403, "forbidden", f"{OWNER_HEADER} goes with that user's member key, "
                           "not with the server's keys")
        if not _same(token, settings.api_key):
            request.state.read_only = True
        return
    if owner and OWNER_ID.match(owner) and (settings.member_key_secret or "").strip() \
            and hmac.compare_digest(token.encode(), member_key(owner).encode()):
        request.state.owner = owner
        return
    raise unauthorized("api key does not match")
