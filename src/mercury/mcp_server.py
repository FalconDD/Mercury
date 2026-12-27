"""Mercury MCP stdio transport. The harness never gets the operator session."""

import asyncio
import json
import sys
from pathlib import Path

from .bridges import request


async def serve(root):
    from mcp.server import Server
    from mcp.server.stdio import stdio_server
    from mcp.types import TextContent, Tool

    server = Server("mercury")

    async def rpc(action, **params):
        try:
            result = await asyncio.to_thread(request, dict(action=action, **params), root=root, timeout=660)
        except (ValueError, OSError):
            raise ValueError("Mercury gateway unavailable. Check Options and the gateway service.") from None
        if "error" in result:
            raise ValueError(result["error"])
        return result

    @server.list_tools()
    async def tools():
        return [Tool(**item) for item in (await rpc("mcp_list"))["tools"]]

    @server.call_tool()
    async def call(name, arguments):
        data = await rpc("mcp_call", name=name, arguments=arguments)
        return [TextContent(type="text", text=json.dumps(data, ensure_ascii=False))]

    async with stdio_server() as (reader, writer):
        await server.run(reader, writer, server.create_initialization_options())


def main():
    asyncio.run(serve(Path(sys.argv[1]) if len(sys.argv) > 1 else None))


if __name__ == "__main__":
    main()
