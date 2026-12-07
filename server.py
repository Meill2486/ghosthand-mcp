"""Start the Ghosthand MCP server over stdio."""

import logging
import os
import sys

import asyncssh

from ghosthand.mcp_server import create_server

if __name__ == "__main__":
    logging.basicConfig(
        level=(os.environ.get("SSH_MCP_LOG_LEVEL") or "INFO").upper(),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        stream=sys.stderr,
    )
    level = logging.getLogger().getEffectiveLevel()
    asyncssh.set_log_level(
        level if level == logging.DEBUG else max(level, logging.WARNING)
    )
    create_server().run(transport="stdio")
