# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Probe a live Xpra QUIC listener before authentication, like an outsider.

Run with the interpreter of the client's unpacked Xpra, which has aioquic:
``quic_probe.py HOST PORT CAFILE SERVER_NAME``. It trusts only the pinned
certificate, requests every Xpra HTTP page and info script over HTTP/3, and prints one
JSON object with each answer's status and the start of its body.

Then it asks for WebTransport sessions, which Xpra accepts before the login: on
later streams of the same connection, after the end of one of them, and on
further connections. It never logs in.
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
# One connection may hold two sessions; a further request needs an answer too.
SESSIONS = 3
CONNECTIONS = 20
BODY_PREFIX = 64


class Probe(QuicConnectionProtocol):
    def __init__(self, *arguments: Any, **options: Any) -> None:
        super().__init__(*arguments, **options)
        self.http = H3Connection(self._quic, enable_webtransport=True)
        self.answers: dict[int, dict[str, Any]] = {}
        self.waiters: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self.sessions: set[int] = set()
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
            # The answer to a session request leaves its stream open.
            if http_event.stream_ended or http_event.stream_id in self.sessions:
                self._finish(http_event.stream_id)

    async def _answer(self, stream_id: int) -> dict[str, Any]:
        waiter = asyncio.get_running_loop().create_future()
        self.waiters[stream_id] = waiter
        self.transmit()
        try:
            return dict(await asyncio.wait_for(waiter, TIMEOUT))
        except TimeoutError:
            return {"timeout": True, **self.answers.get(stream_id, {})}

    async def get(self, authority: bytes, path: str) -> dict[str, Any]:
        if self.closed is not None:
            return {"closed": self.closed}
        stream_id = self._quic.get_next_available_stream_id()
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
        return await self._answer(stream_id)

    async def open_session(self, authority: bytes) -> tuple[int, str]:
        """Request one WebTransport session; return its stream and status."""
        if self.closed is not None:
            return -1, "closed"
        stream_id = self._quic.get_next_available_stream_id()
        self.sessions.add(stream_id)
        self.http.send_headers(
            stream_id,
            [
                (b":method", b"CONNECT"),
                (b":protocol", b"webtransport"),
                (b":scheme", b"https"),
                (b":authority", authority),
                (b":path", b"/"),
            ],
        )
        answer = await self._answer(stream_id)
        return stream_id, str(answer.get("status", "none"))

    async def end_session(self, stream_id: int) -> bool:
        """End one session; report whether the server ended its stream too."""
        if self.closed is not None:
            return False
        self.sessions.discard(stream_id)
        self.http.send_data(stream_id, b"", end_stream=True)
        answer = await self._answer(stream_id)
        return "timeout" not in answer and "closed" not in answer


async def webtransport(probe: Probe, authority: bytes) -> dict[str, Any]:
    opened = [await probe.open_session(authority) for _ in range(SESSIONS)]
    ended = await probe.end_session(opened[0][0])
    _stream, again = await probe.open_session(authority)
    return {
        "statuses": [status for _stream, status in opened],
        "ended": ended,
        "again": again,
    }


async def main(host: str, port: int, cafile: str, server_name: str) -> dict[str, Any]:
    configuration = QuicConfiguration(
        alpn_protocols=H3_ALPN,
        is_client=True,
        server_name=server_name,
        # HTTP/3 datagrams are a condition of WebTransport.
        max_datagram_frame_size=65536,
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
        report["webtransport"] = await webtransport(probe, authority)
    unanswered = 0
    for _ in range(CONNECTIONS):
        async with connect(
            host, port, configuration=configuration, create_protocol=Probe
        ) as probe:
            assert isinstance(probe, Probe)
            await probe.get(authority, "/")
            stream_id, status = await probe.open_session(authority)
            if status != "200" or not await probe.end_session(stream_id):
                unanswered += 1
    report["unanswered"] = unanswered
    return report


if __name__ == "__main__":
    host, port, cafile, server_name = sys.argv[1:]
    try:
        result = asyncio.run(main(host, int(port), cafile, server_name))
    except (ConnectionError, OSError, TimeoutError) as error:
        result = {"connected": False, "error": type(error).__name__}
    print(json.dumps(result, sort_keys=True))
