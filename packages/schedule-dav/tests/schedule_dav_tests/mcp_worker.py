"""Launch real Schedule MCP over stdio with the plugin's explicit settings contract."""

import asyncio
import sys
from contextlib import redirect_stdout
from pathlib import Path

from schedule_core.core.logging_config import setup_logging
from schedule_core.core.settings import Settings
from schedule_core.storage import read_config
from schedule_mcp.server import setup_mcp_server


async def main(data: Path) -> None:
    with redirect_stdout(sys.stderr):
        settings = Settings(
            _env_file=None,
            database_url="sqlite+aiosqlite:///" + (data / "schedule-agent.db").as_posix(),
            **read_config(data).model_dump(),
        )
        setup_logging(settings)
        server = await setup_mcp_server(settings)
    await server.run_stdio_async()


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1])))
