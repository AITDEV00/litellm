import asyncio
import os
import typing
from typing import Final

os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "true"

import uvicorn
from prisma import Prisma

from litellm.proxy.db.db_url_settings import DatabaseURLSettings, apply_connection_limit
from litellm.proxy.mcp_source_broker.keys import Keys
from litellm.proxy.mcp_source_broker.store import Database, SourceStore

MCP_SOURCE_BROKER_DATABASE_CONNECTION_LIMIT: Final = 4


def configure_broker_database_url() -> str:
    """Assemble the broker's DATABASE_URL with an explicit Prisma connection limit.

    Uses the same `DatabaseURLSettings` path as the gateway and collector, so
    token auth or discrete `DATABASE_*` fields are preserved, then appends
    `connection_limit=4` without clobbering a pinned value.
    """
    DatabaseURLSettings.from_env().apply_to_env()
    url: Final = os.environ.get("DATABASE_URL")
    if url is None:
        raise RuntimeError("database environment is not configured")
    limited: Final = apply_connection_limit(url, MCP_SOURCE_BROKER_DATABASE_CONNECTION_LIMIT)
    os.environ["DATABASE_URL"] = limited
    return limited


async def serve() -> None:
    configure_broker_database_url()
    db: Final = Prisma()
    await db.connect()
    store: Final = SourceStore(
        typing.cast(Database, db),  # noqa: TID251  # cast-ok: Prisma generated async methods satisfy this protocol
        Keys(os.environ["MCP_SOURCE_BROKER_PEPPER"]),
    )
    await store.ensure()
    await store.remote.reset_health()
    if os.environ.get("MCP_SOURCE_LINK_ENABLED") != "true":
        raise RuntimeError("a source-link transport must be enabled")
    from litellm.proxy.mcp_source_broker.remote_gateway import create_remote_control_app

    remote: Final = create_remote_control_app(store, os.environ["MCP_SOURCE_BROKER_SERVICE_TOKEN"])
    server: Final = uvicorn.Server(uvicorn.Config(remote, host="0.0.0.0", port=9091))
    try:
        await server.serve()
    finally:
        await db.disconnect()


if __name__ == "__main__":
    asyncio.run(serve())
