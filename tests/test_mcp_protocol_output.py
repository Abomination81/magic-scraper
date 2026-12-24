"""Tools may print progress. The stdio stream must contain JSON-RPC only."""

import json
import sys

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


@pytest.mark.parametrize("module", ["keychain", "mcp"])
async def test_tool_prints_do_not_corrupt_the_stdio_protocol(module, tmp_path, caplog):
    program = f"""
from magic_scraper.{module} import mcp

@mcp.tool()
def noisy() -> str:
    print("diagnostic message", flush=True)
    return "response"

mcp.run()
"""
    server = StdioServerParameters(command=sys.executable, args=["-c", program])
    messages = tmp_path / "stderr"
    with messages.open("w") as errlog:
        async with stdio_client(server, errlog=errlog) as (reader, writer):
            async with ClientSession(reader, writer) as client:
                await client.initialize()
                response = await client.call_tool("noisy", {})
                assert not response.isError
                assert "response" in json.dumps(response.model_dump(mode="json"))
                assert await client.list_tools()
    assert "diagnostic message" in messages.read_text()
    assert "Failed to parse JSONRPC" not in caplog.text
