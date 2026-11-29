"""Minimal HTTP health endpoint (no extra dependencies).

``GET /health`` returns 200 with a small JSON body while the bot is running
and the database answers; 503 otherwise. Bind it to 127.0.0.1 unless a
container orchestrator needs to reach it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable

log = logging.getLogger(__name__)
Probe = Callable[[], Awaitable[dict]]


class HealthServer:
    def __init__(self, probe: Probe, host: str = "127.0.0.1", port: int = 8080):
        self.probe = probe
        self.host = host
        self.port = port
        self.started = time.monotonic()
        self._server: asyncio.base_events.Server | None = None

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            line = await asyncio.wait_for(reader.readline(), timeout=5)
            parts = line.decode("latin-1").split()
            path = parts[1] if len(parts) >= 2 else "/"
            # drain headers
            while True:
                header = await asyncio.wait_for(reader.readline(), timeout=5)
                if header in (b"\r\n", b"\n", b""):
                    break
            body: dict
            if path.split("?")[0] not in ("/", "/health", "/healthz"):
                status, body = 404, {"error": "not found"}
            else:
                try:
                    body = await asyncio.wait_for(self.probe(), timeout=5)
                    body["uptime_s"] = int(time.monotonic() - self.started)
                    status = 200 if body.get("ok") else 503
                except Exception as exc:  # health must answer even when broken
                    status, body = 503, {"ok": False, "error": type(exc).__name__}
            payload = json.dumps(body).encode()
            reason = {200: "OK", 404: "Not Found", 503: "Service Unavailable"}[status]
            writer.write(
                f"HTTP/1.1 {status} {reason}\r\nContent-Type: application/json\r\n"
                f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n".encode() + payload
            )
            await writer.drain()
        except (TimeoutError, ConnectionError):
            pass
        finally:
            writer.close()

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, self.host, self.port)
        self.port = self._server.sockets[0].getsockname()[1]  # resolves port 0 in tests
        log.info("health endpoint on http://%s:%d/health", self.host, self.port)

    async def stop(self) -> None:
        if self._server:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
