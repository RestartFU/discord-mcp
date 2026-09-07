import base64

import httpx
import pytest

from discord_mcp.client import DiscordClient, DiscordError


@pytest.mark.parametrize("token", ["raw-secret", "Bot supplied-explicitly", "Bearer explicit"])
async def test_verbatim_authorization(token):
    def handler(request):
        assert request.headers["Authorization"] == token
        assert str(request.url) == "https://discord.com/api/v10/users/@me"
        return httpx.Response(200, json={"id": "123"})

    client = DiscordClient(token, transport=httpx.MockTransport(handler))
    try:
        assert await client.request("GET", "/users/@me") == {"id": "123"}
    finally:
        await client.close()


@pytest.mark.parametrize(
    "path",
    [
        "https://evil.test",
        "//evil.test",
        "/../x",
        "/%2e%2e/x",
        "/%252e%252e/x",
        "/x?token=a",
        "/x#foo",
        "/\\evil.test",
    ],
)
async def test_rejects_unsafe_paths(path):
    client = DiscordClient(
        "secret", transport=httpx.MockTransport(lambda r: pytest.fail("Network called"))
    )
    try:
        with pytest.raises(DiscordError):
            await client.request("GET", path)
    finally:
        await client.close()


async def test_rate_limit_then_success():
    calls = []
    sleeps = []

    def handler(request):
        calls.append(request)
        return (
            httpx.Response(429, json={"retry_after": 0.25, "global": True})
            if len(calls) == 1
            else httpx.Response(204)
        )

    async def sleep(seconds):
        sleeps.append(seconds)

    client = DiscordClient("secret", transport=httpx.MockTransport(handler), sleep=sleep)
    try:
        assert await client.request("DELETE", "/channels/123/messages/456") == {
            "ok": True,
            "status": 204,
        }
        assert sleeps == [0.25]
        assert len(calls) == 2
    finally:
        await client.close()


async def test_long_rate_limit_is_remembered():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(429, json={"retry_after": 120})

    client = DiscordClient("secret", transport=httpx.MockTransport(handler))
    try:
        for _ in range(2):
            with pytest.raises(DiscordError, match="rate limited"):
                await client.request("GET", "/users/@me")
        assert len(calls) == 1
    finally:
        await client.close()


@pytest.mark.parametrize("status", [401, 403, 500, 302])
async def test_errors_redact_token_and_do_not_retry(status):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(
            status, json={"message": "secret-token"}, headers={"Location": "https://evil.test"}
        )

    client = DiscordClient("secret-token", transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(DiscordError) as error:
            await client.request("POST", "/channels/123/messages", body={"content": "hello"})
        assert "secret-token" not in str(error.value)
        assert len(calls) == 1
    finally:
        await client.close()


async def test_multipart_and_encoded_custom_emoji():
    def handler(request):
        if request.method == "POST":
            assert "multipart/form-data" in request.headers["Content-Type"]
            assert b"files[0]" in request.content
            assert b"hello attachment" in request.content
            assert b"payload_json" in request.content
        else:
            assert "wave%3A123" in str(request.url)
        return httpx.Response(204)

    client = DiscordClient("secret", transport=httpx.MockTransport(handler))
    try:
        await client.request(
            "POST",
            "/channels/123/messages",
            body={"content": "hello"},
            files=[
                {
                    "filename": "hello.txt",
                    "data_base64": base64.b64encode(b"hello attachment").decode(),
                }
            ],
        )
        await client.request("PUT", "/channels/123/messages/456/reactions/wave%3A123/@me")
    finally:
        await client.close()


async def test_retry_budget():
    calls = []

    async def sleep(_):
        pass

    def handler(request):
        calls.append(request)
        return httpx.Response(429, json={"retry_after": 0})

    client = DiscordClient("secret", transport=httpx.MockTransport(handler), sleep=sleep)
    try:
        with pytest.raises(DiscordError):
            await client.request("GET", "/users/@me")
        assert len(calls) == 4
    finally:
        await client.close()
