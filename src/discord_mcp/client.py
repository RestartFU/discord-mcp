"""Discord-only HTTP transport with verbatim credentials and bounded 429 retries."""

import asyncio
import base64
import json
import math
import os
import time
from typing import Any
from urllib.parse import quote, unquote

import httpx

API_ROOT = "https://discord.com/api/v10"


class DiscordError(RuntimeError):
    """A sanitized error suitable for returning through MCP."""


class DiscordClient:
    def __init__(self, token: str | None = None, *, transport=None, sleep=asyncio.sleep):
        self.token = token if token is not None else os.environ.get("DISCORD_TOKEN", "")
        if (
            not self.token
            or self.token != self.token.strip()
            or any(ord(c) < 32 or ord(c) > 126 for c in self.token)
        ):
            raise DiscordError(
                "Set DISCORD_TOKEN to a nonempty ASCII token without surrounding whitespace."
            )
        self.http = httpx.AsyncClient(
            headers={
                "Authorization": self.token,
                "User-Agent": "DiscordBot (https://github.com/RestartFU/discord-mcp, 0.1.0)",
            },
            timeout=30,
            follow_redirects=False,
            transport=transport,
        )
        self.sleep = sleep
        self.lock = asyncio.Lock()
        self.cooldown = 0.0

    async def close(self):
        await self.http.aclose()

    @staticmethod
    def validate_path(path: str):
        decoded = path
        for _ in range(5):
            previous = decoded
            decoded = unquote(decoded)
            if decoded == previous:
                break
        if (
            not decoded.startswith("/")
            or decoded.startswith("//")
            or any(c in decoded for c in ("?", "#", "\\", "%"))
            or any(ord(c) < 32 for c in decoded)
            or any(p in (".", "..") for p in decoded.split("/"))
        ):
            raise DiscordError(
                "Use an API-relative path such as /channels/123/messages; pass query separately."
            )

    def redact(self, value: Any) -> Any:
        if isinstance(value, str):
            return value.replace(self.token, "[REDACTED]")
        if isinstance(value, list):
            return [self.redact(v) for v in value]
        if isinstance(value, dict):
            return {self.redact(k): self.redact(v) for k, v in value.items()}
        return value

    async def request(
        self,
        method: str,
        path: str,
        *,
        query: dict | None = None,
        body: dict | None = None,
        reason: str | None = None,
        files: list[dict] | None = None,
    ) -> Any:
        self.validate_path(path)
        method = method.upper()
        if method not in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
            raise DiscordError("Unsupported HTTP method.")
        headers = {"X-Audit-Log-Reason": quote(reason, safe="")} if reason else {}
        params = {k: v for k, v in (query or {}).items() if v is not None}
        kwargs: dict[str, Any] = {"params": params, "headers": headers}
        if files:
            if len(files) > 10:
                raise DiscordError("At most 10 attachments per request.")
            upload = []
            total = 0
            for i, file in enumerate(files):
                try:
                    encoded = file["data_base64"]
                    if len(encoded) > 14_000_000:
                        raise ValueError()
                    data = base64.b64decode(encoded, validate=True)
                    total += len(data)
                    name = file["filename"]
                    if not isinstance(name, str) or not name or total > 10 * 1024 * 1024:
                        raise ValueError()
                except (KeyError, ValueError, TypeError):
                    raise DiscordError(
                        "Invalid attachment; use filename and data_base64, up to 10 MiB total."
                    ) from None
                upload.append(
                    (
                        f"files[{i}]",
                        (name, data, file.get("content_type", "application/octet-stream")),
                    )
                )
            kwargs.update(data={"payload_json": json.dumps(body or {})}, files=upload)
        elif body is not None:
            kwargs["json"] = body
        async with self.lock:
            if self.cooldown > time.monotonic():
                remaining = self.cooldown - time.monotonic()
                if remaining > 60:
                    raise DiscordError(
                        f"Discord rate limited requests; retry after {remaining:.1f} seconds."
                    )
                await self.sleep(remaining)
                self.cooldown = 0
            for attempt in range(4):
                try:
                    response = await self.http.request(method, API_ROOT + path, **kwargs)
                except httpx.HTTPError:
                    raise DiscordError(
                        "Discord request failed or timed out; result is unknown. Check state before retrying a write."
                    ) from None
                try:
                    result = response.json() if response.content else None
                except ValueError:
                    result = {"message": "Discord returned a non-JSON response."}
                if response.status_code == 429:
                    raw = result.get("retry_after") if isinstance(result, dict) else None
                    if raw is None:
                        raw = response.headers.get("Retry-After", 1)
                    try:
                        delay = float(raw)
                        if not math.isfinite(delay) or delay < 0:
                            raise ValueError()
                    except (ValueError, TypeError):
                        delay = 1.0
                    if delay > 60 or attempt == 3:
                        self.cooldown = time.monotonic() + delay
                        raise DiscordError(
                            f"Discord rate limited this request; retry after {delay:g} seconds."
                        )
                    await self.sleep(delay)
                    continue
                if not 200 <= response.status_code < 300:
                    safe = json.dumps(self.redact(result), ensure_ascii=False)[:2000]
                    raise DiscordError(f"Discord HTTP {response.status_code}: {safe}")
                if response.headers.get("X-RateLimit-Remaining") == "0":
                    try:
                        delay = float(response.headers.get("X-RateLimit-Reset-After", "0"))
                        if math.isfinite(delay) and delay > 0:
                            self.cooldown = time.monotonic() + delay
                    except ValueError:
                        pass
                return (
                    self.redact(result)
                    if result is not None
                    else {"ok": True, "status": response.status_code}
                )
