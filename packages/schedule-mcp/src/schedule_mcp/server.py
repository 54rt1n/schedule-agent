# packages/schedule-mcp/src/schedule_mcp/server.py
# Copyright (C) 2025 Martin Bukowski

"""Server for the Scheduling Agent MCP."""

import sys
from contextlib import asynccontextmanager

from mcp.server import MCPServer
from schedule_core.core.logging_config import get_logger
from schedule_core.core.settings import Settings
from schedule_core.profile import open_store

from schedule_mcp.handlers import register_handlers

logger = get_logger(__name__)


async def setup_mcp_server(settings: Settings) -> MCPServer:
    """
    Initializes the MCP instance with lifespan manager and registers handlers.
    Services are created per-request/tool-call in handlers using the shared session factory.
    """
    try:
        db_service = await open_store(settings)
    except Exception:
        logger.exception("Cannot open Schedule MCP profile")
        sys.exit(1)

    @asynccontextmanager
    async def mcp_lifespan(_app: MCPServer):
        try:
            yield
        finally:
            await db_service.close()

    try:
        mcp = MCPServer("SchedulingAgentMCP", lifespan=mcp_lifespan)
        logger.info("MCPServer server instance created.")

        register_handlers(
            mcp=mcp,
            settings=settings,
            db_service=db_service,
        )

        logger.info("MCP Server setup complete.")
        return mcp

    except Exception:
        await db_service.close()
        logger.exception("Failed to register Schedule MCP tools")
        sys.exit(1)
