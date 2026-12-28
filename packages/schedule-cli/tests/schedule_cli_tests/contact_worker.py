# ruff: noqa: INP001 -- standalone stdio worker.
"""Run the production MCP server against an explicit disposable CLI database."""

import asyncio
import sys
from contextlib import redirect_stdout
from pathlib import Path

from schedule_core.core.logging_config import setup_logging
from schedule_core.core.settings import Settings
from schedule_mcp.server import setup_mcp_server


async def main(data: Path) -> None:
    with redirect_stdout(sys.stderr):
        settings = Settings(
            _env_file=None, database_url="sqlite+aiosqlite:///" + str(data / "schedule-agent.db")
        )
        setup_logging(settings)
        server = await setup_mcp_server(settings)
    await server.run_stdio_async()


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1])))
