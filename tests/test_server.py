import os
import sys
from types import SimpleNamespace

import httpx
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from discord_mcp.client import DiscordClient
from discord_mcp.server import read_messages, send_message


async def test_stdio_handshake_and_schema():
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "discord_mcp.server"],
        env={**os.environ, "DISCORD_TOKEN": "offline-test-token"},
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        initialized = await session.initialize()
        assert initialized.serverInfo.name == "discord-mcp"
        tools = {tool.name: tool for tool in (await session.list_tools()).tools}
        assert len(tools) >= 30
        assert tools["read_messages"].annotations.readOnlyHint is True
        assert tools["delete_channel"].annotations.destructiveHint is True
        assert "ctx" not in tools["send_message"].inputSchema["properties"]
        result = await session.call_tool(
            "discord_request", {"method": "GET", "path": "https://evil.test"}
        )
        assert result.isError
        invalid = await session.call_tool("read_messages", {"channel_id": "../evil", "limit": 500})
        assert invalid.isError


async def test_history_query_and_safe_reply():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=[])

    client = DiscordClient("secret", transport=httpx.MockTransport(handler))
    ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=client))
    try:
        await read_messages(ctx, "123", before="456")
        assert requests[0].url.params["before"] == "456"
        assert "after" not in requests[0].url.params
        with pytest.raises(ValueError):
            await read_messages(ctx, "123", before="456", after="789")
        await send_message(ctx, "123", "hello", reply_to="456")
        import json

        body = json.loads(requests[-1].content)
        assert body["allowed_mentions"] == {"parse": [], "replied_user": False}
        assert body["message_reference"]["message_id"] == "456"
    finally:
        await client.close()
