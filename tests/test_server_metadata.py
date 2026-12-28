"""What a client sees before calling anything: version, instructions, tool annotations."""

import re
import subprocess
import sys
from importlib.metadata import version

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from code_performance import __version__

READ_ONLY = {"get_baseline", "list_baselines", "detect_language"}
RUNS_COMMANDS = {"measure", "compare", "measure_service"}


def _handshake():
    async def go():
        params = StdioServerParameters(command=sys.executable, args=["-m", "code_performance"])
        async with stdio_client(params) as (r, w), ClientSession(r, w) as session:
            return await session.initialize(), (await session.list_tools()).tools

    return anyio.run(go)


def test_handshake_reports_our_version_instructions_and_annotations():
    init, tools = _handshake()
    assert init.serverInfo.version == __version__  # not the MCP SDK's
    assert "measure" in init.instructions and "compare" in init.instructions
    by_name = {t.name: t for t in tools}
    assert set(by_name) == READ_ONLY | RUNS_COMMANDS | {"reset_baseline"}
    for name, tool in by_name.items():
        assert tool.annotations.title, name
        assert tool.annotations.readOnlyHint is (name in READ_ONLY), name
        assert tool.annotations.destructiveHint is (name not in READ_ONLY), name
        assert tool.annotations.openWorldHint is (name in RUNS_COMMANDS), name


def test_version_is_the_same_everywhere():
    assert version("code-performance") == __version__
    out = subprocess.run(
        [sys.executable, "-m", "code_performance", "--version"], capture_output=True, text=True
    )
    assert re.search(rf"\b{re.escape(__version__)}\b", out.stdout)
