import argparse
import asyncio
import os
import socket
import subprocess
import sys
import time

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from discord_mcp import server
from discord_mcp.server import MAX_HTTP_BODY, http_address

KEY = "k" * 32


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture
def url():
    port = free_port()
    process = subprocess.Popen(
        [sys.executable, "-m", "discord_mcp.server", "--http", f"127.0.0.1:{port}"],
        env={**os.environ, "DISCORD_TOKEN": "offline-test-token", "DISCORD_MCP_KEY": KEY},
    )
    try:
        for _ in range(200):
            assert process.poll() is None
            try:
                socket.create_connection(("127.0.0.1", port)).close()
                break
            except OSError:
                time.sleep(0.05)
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        process.terminate()
        process.wait(10)


async def use(url):
    async with (
        httpx.AsyncClient(headers={"Authorization": f"Bearer {KEY}"}) as http,
        streamable_http_client(url, http_client=http) as (read, write, _),
        ClientSession(read, write) as session,
    ):
        assert (await session.initialize()).serverInfo.name == "discord-mcp"
        assert len((await session.list_tools()).tools) >= 30
        result = await session.call_tool(
            "discord_request", {"method": "GET", "path": "https://evil.test"}
        )
        assert result.isError


async def test_many_clients_share_one_server(url):
    await asyncio.gather(*(use(url) for _ in range(8)))


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"}, {"Authorization": KEY}])
async def test_rejects_a_missing_or_wrong_key(url, headers):
    async with httpx.AsyncClient() as client:
        assert (await client.post(url, headers=headers, json={})).status_code == 401


async def test_accepts_the_largest_upload_and_rejects_more(url):
    headers = {
        "Authorization": f"Bearer {KEY}",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    encoded_upload = b"x" * (10 * 1024 * 1024 * 4 // 3 + 64 * 1024)
    async with httpx.AsyncClient(timeout=30) as client:
        accepted = await client.post(url, headers=headers, content=encoded_upload)
        assert accepted.status_code == 400
        refused = await client.post(url, headers=headers, content=b"x" * (MAX_HTTP_BODY + 1))
        assert refused.status_code == 413


async def test_http_requests_reuse_one_discord_client(monkeypatch):
    shared = object()
    monkeypatch.setattr(server, "_shared_client", shared)
    async with server.lifespan(None) as first, server.lifespan(None) as second:
        assert first is second is shared


@pytest.mark.parametrize("key", ["", "short", "k" * 32 + " ", "é" * 32])
def test_http_needs_a_strong_key(key):
    result = subprocess.run(
        [sys.executable, "-m", "discord_mcp.server", "--http", "127.0.0.1:1"],
        env={**os.environ, "DISCORD_TOKEN": "offline-test-token", "DISCORD_MCP_KEY": key},
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 2
    assert "DISCORD_MCP_KEY" in result.stderr


def test_http_address():
    assert http_address("127.0.0.1:8765") == ("127.0.0.1", 8765)
    assert http_address("[::1]:8765") == ("::1", 8765)
    for value in ("8765", ":8765", "127.0.0.1", "127.0.0.1:0", "127.0.0.1:70000"):
        with pytest.raises(argparse.ArgumentTypeError):
            http_address(value)
