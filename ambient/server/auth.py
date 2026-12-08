import hmac

from fastapi import Header, Query, Request

from ambient.config import settings
from ambient.server.errors import unauthorized


DEFAULT_API_KEY = "dev-token"
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def api_key_config_error() -> str | None:
    """Why the server must not start with its current API key, or None if it may.

    The built-in key is public knowledge, so it is only accepted when the server
    listens on loopback, or when ALLOW_DEFAULT_API_KEY is set on purpose."""
    key = (settings.api_key or "").strip()
    read = (settings.api_key_read or "").strip()
    if read and read == key:
        return "API_KEY_READ must differ from API_KEY: the same value would give full access."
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


async def require_api_key(
    request: Request,
    x_api_key: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
    api_key: str | None = Query(default=None),
) -> None:
    """Auth for the Managed Agents protocol.

    The Anthropic SDK sends the key as `x-api-key`. We also accept
    `Authorization: Bearer <key>` so the same token works for curl/Postman, and
    an `?api_key=` query param so browser-native elements (Studio's `<video>` /
    thumbnail `<img>` on `/files/{id}/content`) — which can't set custom headers —
    can still authenticate.

    Two keys are accepted. ``API_KEY`` may do everything. ``API_KEY_READ``, when
    set, is held to the public scope (ambient/server/scope.py): public
    collections and their videos, search and sessions over them, and no changes.
    """
    token: str | None = None
    if x_api_key:
        token = x_api_key.strip()
    elif authorization and authorization.lower().startswith("bearer "):
        token = authorization.split(" ", 1)[1].strip()
    elif api_key:
        token = api_key.strip()
    if not token:
        raise unauthorized("missing x-api-key (or Authorization: Bearer) header")
    if _same(token, settings.api_key):
        return
    if _same(token, settings.api_key_read):
        request.state.read_only = True
        return
    raise unauthorized("api key does not match")
