# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Probe a live Xpra QUIC listener before authentication, like an outsider.

Run with the client's Xpra environment, which provides the system aioquic:
``quic_probe.py HOST PORT CAFILE SERVER_NAME``. It trusts only the pinned
certificate, requests Xpra's HTTP info scripts, then opens a WebTransport
session, and prints one JSON object describing every answer.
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

SCRIPTS = ("/Info", "/Sessions", "/Displays", "/Status")
MAX_DATAGRAM_FRAME_SIZE = 65536
TIMEOUT = 5.0


class Probe(QuicConnectionProtocol):
    def __init__(self, *arguments: Any, **options: Any) -> None:
        super().__init__(*arguments, **options)
        self.http = H3Connection(self._quic, enable_webtransport=True)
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
                answer["body"] = answer.get("body", 0) + len(http_event.data)
            else:
                continue
            if (
                http_event.stream_ended
                or "status" in answer
                and answer["status"] != "200"
            ):
                self._finish(http_event.stream_id)

    async def request(
        self, headers: list[tuple[bytes, bytes]], *, end: bool
    ) -> dict[str, Any]:
        if self.closed is not None:
            return {"closed": self.closed}
        stream_id = self._quic.get_next_available_stream_id()
        waiter = asyncio.get_running_loop().create_future()
        self.waiters[stream_id] = waiter
        self.http.send_headers(stream_id, headers, end_stream=end)
        self.transmit()
        try:
            return dict(await asyncio.wait_for(waiter, TIMEOUT))
        except TimeoutError:
            return {"timeout": True, **self.answers.get(stream_id, {})}


async def main(host: str, port: int, cafile: str, server_name: str) -> dict[str, Any]:
    # WebTransport needs HTTP/3 datagrams, which need QUIC datagrams; without
    # them the server refuses the HTTP/3 settings before any request.
    configuration = QuicConfiguration(
        alpn_protocols=H3_ALPN,
        is_client=True,
        server_name=server_name,
        max_datagram_frame_size=MAX_DATAGRAM_FRAME_SIZE,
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
        for path in SCRIPTS:
            report[path] = await probe.request(
                [
                    (b":method", b"GET"),
                    (b":scheme", b"https"),
                    (b":authority", authority),
                    (b":path", path.encode()),
                ],
                end=True,
            )
        report["webtransport"] = await probe.request(
            [
                (b":method", b"CONNECT"),
                (b":protocol", b"webtransport"),
                (b":scheme", b"https"),
                (b":authority", authority),
                (b":path", b"/"),
            ],
            end=False,
        )
    return report


if __name__ == "__main__":
    host, port, cafile, server_name = sys.argv[1:]
    try:
        result = asyncio.run(main(host, int(port), cafile, server_name))
    except (ConnectionError, OSError, TimeoutError) as error:
        result = {"connected": False, "error": type(error).__name__}
    print(json.dumps(result, sort_keys=True))
