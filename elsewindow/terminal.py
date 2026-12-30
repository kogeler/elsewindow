# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Explicit consent from the controlling terminal."""

from __future__ import annotations

import asyncio
import os


def open_terminal() -> int:
    """Open the controlling terminal; raise ``OSError`` without one."""
    return os.open("/dev/tty", os.O_RDWR | os.O_NONBLOCK | os.O_CLOEXEC)


async def confirm(prompt: str) -> bool | None:
    """Return the answer, or None when no terminal can give one.

    Reading never blocks cancellation, and standard input stays untouched.
    """
    try:
        descriptor = open_terminal()
    except OSError:
        return None
    loop = asyncio.get_running_loop()
    answer: asyncio.Future[bytes] = loop.create_future()
    pending = bytearray()

    def readable() -> None:
        try:
            chunk = os.read(descriptor, 128)
        except BlockingIOError:
            return
        except OSError:
            chunk = b""
        pending.extend(chunk)
        if not chunk or b"\n" in pending or len(pending) >= 128:
            loop.remove_reader(descriptor)
            if not answer.done():
                answer.set_result(bytes(pending))

    try:
        os.write(descriptor, prompt.encode())
        loop.add_reader(descriptor, readable)
        return (await answer).strip().lower() in {b"y", b"yes"}
    finally:
        loop.remove_reader(descriptor)
        os.close(descriptor)
