# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Probe a live Xpra QUIC listener before authentication, like an outsider.

Run with the interpreter of the client's unpacked Xpra, which has aioquic:
``quic_probe.py HOST PORT CAFILE SERVER_NAME``. It trusts only the pinned
certificate, requests every Xpra HTTP page and info script over HTTP/3, and prints one
JSON object with each answer's status and the start of its body.

It sends no WebTransport request: the maintained fork's WebTransport handling
fails on such requests from unauthenticated peers, a documented limitation.
"""

from __future__ import annotations

import asyncio
import json
import sys
from typing import Any

from aioquic.asyncio import connect
from aioquic.asyncio.protocol import QuicConnectionProtocol
from aioquic.h3.connection import H3_ALPN, H3Connection
from aioquic.h3.events import DataReceived, HeadersReceived
from aioquic.quic.configuration import QuicConfiguration
from aioquic.quic.events import ConnectionTerminated, QuicEvent, StreamReset

# The HTML client, and every script Xpra can serve: info, sessions, displays,
# status and menus.
PATHS = (
    "/",
    "/index.html",
    "/Info",
    "/Sessions",
    "/Displays",
    "/Status",
    "/Menu",
    "/MenuIcon",
    "/DesktopMenu",
    "/DesktopMenuIcon",
)
TIMEOUT = 5.0
BODY_PREFIX = 64


class Probe(QuicConnectionProtocol):
    def __init__(self, *arguments: Any, **options: Any) -> None:
        super().__init__(*arguments, **options)
        self.http = H3Connection(self._quic)
        self.answers: dict[int, dict[str, Any]] = {}
        self.waiters: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self.closed: int | None = None

    def _finish(self, stream_id: int) -> None:
        waiter = self.waiters.get(stream_id)
        if waiter is not None and not waiter.done():
            waiter.set_result(self.answers.setdefault(stream_id, {}))

    def quic_event_received(self, event: QuicEvent) -> None:
        if isinstance(event, ConnectionTerminated):
            self.closed = event.error_code
            for stream_id in self.waiters:
                self.answers.setdefault(stream_id, {})["closed"] = event.error_code
                self._finish(stream_id)
            return
        if isinstance(event, StreamReset):
            self.answers.setdefault(event.stream_id, {})["reset"] = event.error_code
            self._finish(event.stream_id)
        for http_event in self.http.handle_event(event):
            if isinstance(http_event, HeadersReceived):
                answer = self.answers.setdefault(http_event.stream_id, {})
                answer["status"] = (
                    dict(http_event.headers).get(b":status", b"").decode()
                )
            elif isinstance(http_event, DataReceived):
                answer = self.answers.setdefault(http_event.stream_id, {})
                body = answer.get("body", "") + http_event.data.decode(
                    "utf-8", errors="replace"
                )
                answer["body"] = body[:BODY_PREFIX]
            else:
                continue
            if http_event.stream_ended:
                self._finish(http_event.stream_id)

    async def get(self, authority: bytes, path: str) -> dict[str, Any]:
        if self.closed is not None:
            return {"closed": self.closed}
        stream_id = self._quic.get_next_available_stream_id()
        waiter = asyncio.get_running_loop().create_future()
        self.waiters[stream_id] = waiter
        self.http.send_headers(
            stream_id,
            [
                (b":method", b"GET"),
                (b":scheme", b"https"),
                (b":authority", authority),
                (b":path", path.encode()),
            ],
            end_stream=True,
        )
        self.transmit()
        try:
            return dict(await asyncio.wait_for(waiter, TIMEOUT))
        except TimeoutError:
            return {"timeout": True, **self.answers.get(stream_id, {})}


async def main(host: str, port: int, cafile: str, server_name: str) -> dict[str, Any]:
    configuration = QuicConfiguration(
        alpn_protocols=H3_ALPN, is_client=True, server_name=server_name
    )
    configuration.load_verify_locations(cafile)
    authority = f"{server_name}:{port}".encode()
    report: dict[str, Any] = {"connected": False}
    async with connect(
        host, port, configuration=configuration, create_protocol=Probe
    ) as probe:
        assert isinstance(probe, Probe)
        await probe.wait_connected()
        report["connected"] = True
        for path in PATHS:
            report[path] = await probe.get(authority, path)
    return report


if __name__ == "__main__":
    host, port, cafile, server_name = sys.argv[1:]
    try:
        result = asyncio.run(main(host, int(port), cafile, server_name))
    except (ConnectionError, OSError, TimeoutError) as error:
        result = {"connected": False, "error": type(error).__name__}
    print(json.dumps(result, sort_keys=True))
