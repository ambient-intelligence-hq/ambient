import sys

import uvicorn

from ambient.config import settings
from ambient.server.auth import api_key_config_error


def main() -> None:
    problem = api_key_config_error()
    if problem:
        sys.exit(f"Refusing to start: {problem}")
    # `server_workers > 1` runs multiple processes sharing Postgres + Redis; it
    # is mutually exclusive with reload (not used here).
    uvicorn.run(
        "ambient.server.app:app",
        host=settings.server_host,
        port=settings.server_port,
        log_level="info",
        workers=settings.server_workers,
    )


if __name__ == "__main__":
    main()
