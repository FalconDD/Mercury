"""Run against the installed wheel in a disposable home after --install-skills."""
import asyncio
import tempfile
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mercury.bridges import Bridges
from mercury.host import MercuryHost


async def smoke(root):
    gateway = Bridges(MercuryHost(), root)
    async with await gateway.start():
        settings = gateway.mcp.summary()
        params = StdioServerParameters(command=settings["command"], args=settings["args"])
        async with stdio_client(params) as streams, ClientSession(*streams) as client:
            await client.initialize()
            assert [t.name for t in (await client.list_tools()).tools] == ["recall"]
            gateway.mcp.configure({"permissions": ["skills"]})
            listed = await client.call_tool("list_skills", {})
            assert not listed.isError
            for name in ("mind-reading", "lantern-line-dispatch"):
                assert name in listed.content[0].text
                result = await client.call_tool("read_skill", {"name": name})
                assert not result.isError and name in result.content[0].text
            gateway.mcp.configure({"permissions": []})
            assert (await client.call_tool("list_skills", {})).isError


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        asyncio.run(asyncio.wait_for(smoke(Path(directory)), 30))
