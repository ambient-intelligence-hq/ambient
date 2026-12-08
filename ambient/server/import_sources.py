"""Which sources the import routes may read from.

An import reads whatever its URI names with the engine's own access, so the
server limits where that may be:

- ``IMPORT_ALLOWED_SCHEMES``: the URI schemes accepted (``file``, ``s3``,
  ``r2``, ``gs``, ``hf``, ``lerobot``). A bare path counts as ``file``, and so
  does ``lerobot://`` (a LeRobot dataset on the server's disk).
- ``IMPORT_LOCAL_ROOTS``: when set, a local source must sit inside one of these
  folders (links are resolved first). Unset means any path the engine can read.

The CLI and the index library are not limited by this: it guards the HTTP API.
"""
from __future__ import annotations

import os
from urllib.parse import unquote, urlparse

from ambient.config import settings
from ambient.server.errors import APIError, bad_request

_LOCAL = ("file", "lerobot")


def _list(raw: str | None) -> list[str]:
    return [p.strip() for p in (raw or "").split(",") if p.strip()]


def scheme_of(uri: str) -> str:
    scheme = urlparse(uri).scheme.lower() if "://" in uri else ""
    return scheme or "file"


def _local_path(uri: str) -> str:
    if "://" in uri:
        return unquote(urlparse(uri).path)
    return os.path.expanduser(uri)


def check_import_source(uri: str) -> None:
    """Refuse an import URI this server doesn't read from (403)."""
    scheme = scheme_of(uri)
    allowed = [s.lower() for s in _list(settings.import_allowed_schemes)]
    # lerobot:// is a local path, so it also needs "file".
    needs = {scheme, "file"} if scheme in _LOCAL else {scheme}
    if not needs.issubset(allowed):
        what = "local files" if scheme in _LOCAL else f"{scheme}:// sources"
        raise APIError(403, "source_not_allowed",
                       f"imports from {what} are turned off on this server "
                       "(IMPORT_ALLOWED_SCHEMES)")
    if scheme not in _LOCAL:
        return
    roots = _list(settings.import_local_roots)
    if not roots:
        return
    path = _local_path(uri)
    if not path:
        raise bad_request("the import URI has no path")
    real = os.path.realpath(path)
    for root in roots:
        base = os.path.realpath(os.path.expanduser(root))
        if real == base or real.startswith(base.rstrip(os.sep) + os.sep):
            return
    raise APIError(403, "source_not_allowed",
                   "this path is outside the folders this server imports from (IMPORT_LOCAL_ROOTS)")
