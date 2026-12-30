# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Opt-in sound: the local PulseAudio socket, offered to the remote application.

The application speaks the PulseAudio protocol to a Unix socket in a private remote
directory. The SSH master forwards it to a relay of this process, and the relay
connects to the local sound server. A container has no SSH: there a helper owns the
socket and carries its connections through one ``exec`` channel. Xpra's own audio stays
disabled. The remote host runs ``main`` of this module from the source it receives with
the other helpers.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import stat
import struct
import sys
import tempfile
import time
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any

VARIABLES = frozenset({"PULSE_SERVER", "PULSE_CLIENTCONFIG"})
SOCKET_NAME = "native"
CONFIG_NAME = "client.conf"
OWNER_NAME = "owner"
RELAY_NAME = "audio.sock"
# Shared memory cannot cross hosts, and a sound server started there is never wanted.
CLIENT_CONFIG = "enable-shm = no\nautospawn = no\n"
SESSION = re.compile(r"[a-f0-9]{32,64}")
TOKEN = re.compile(r"[a-f0-9]{32}")
SESSION_CHARACTERS = 32
# Linux limits a socket path to 107 bytes and a terminator.
MAX_SOCKET_PATH = 107
CONNECT_TIMEOUT = 5.0
CONNECT_RETRY = 0.01
# A forwarding without a working local end closes a new connection at once.
REFUSAL_SECONDS = 0.3
BLOCK = 64 * 1024
# One frame of the container channel: its kind, the connection, and a size.
FRAME = struct.Struct(">BII")
OPEN, DATA, CREDIT, CLOSE = range(4)
# What one connection may have on the way, so that a stalled one never blocks others.
WINDOW = 256 * 1024
MAX_CONNECTIONS = 128
# The local end may still be closing connections that the other one has forgotten.
MAX_LOCAL_CONNECTIONS = 2 * MAX_CONNECTIONS
CLEAR_FORWARDINGS = ("-o", "ClearAllForwardings=yes")


# Both hosts ------------------------------------------------------------------


def directory(runtime: str, session: str) -> Path:
    """Return the one place of a session, equal for each of its connections."""
    if SESSION.fullmatch(session) is None:
        raise ValueError("invalid audio session")
    return Path(runtime) / f"elsewindow-audio-{session[:SESSION_CHARACTERS]}"


def environment(place: Path) -> dict[str, str]:
    """Return what the application needs to find the forwarded sound server."""
    return {
        "PULSE_SERVER": f"unix:{place / SOCKET_NAME}",
        "PULSE_CLIENTCONFIG": str(place / CONFIG_NAME),
    }


async def connect(path: Path) -> socket.socket:
    """Connect to a Unix socket, waiting while the server's queue is full.

    PulseAudio lets five connections wait. The kernel answers EAGAIN to the next one, and
    asyncio would take that for a connection in progress, which it never is here.
    """
    connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        connection.setblocking(False)
        async with asyncio.timeout(CONNECT_TIMEOUT):
            while True:
                try:
                    connection.connect(str(path))
                    return connection
                except BlockingIOError:
                    await asyncio.sleep(CONNECT_RETRY)
    except BaseException:
        connection.close()
        raise


async def connect_streams(
    path: Path,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    return await asyncio.open_unix_connection(sock=await connect(path))


def answers(path: Path, patience: float = REFUSAL_SECONDS) -> bool:
    """Whether a server accepts a connection here and keeps it."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        # A blocking call waits for a place in a full queue; this limits the wait.
        limit = struct.pack("ll", int(CONNECT_TIMEOUT), 0)
        connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDTIMEO, limit)
        try:
            connection.connect(str(path))
            connection.settimeout(patience)
            return connection.recv(1) != b""
        except TimeoutError:
            return True  # it waits for the client to speak first
        except OSError:
            return False


class _Connection:
    """One application connection, as either end of the channel sees it."""

    def __init__(self) -> None:
        self.credit = WINDOW
        self.ready = asyncio.Event()
        self.ready.set()
        self.arrived: asyncio.Queue[bytes | None] = asyncio.Queue()
        self.unread = 0
        self.task: asyncio.Task[None] | None = None


class Multiplexer:
    """Carry many socket connections over one pair of binary streams.

    Both ends run this class: the one in the container accepts connections, and the one
    with ``connect`` opens a local socket for each of them. Every size is checked, since
    the other end is not trusted to keep the limits.
    """

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        connect: Callable[
            [], Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]]
        ]
        | None = None,
    ) -> None:
        self._reader = reader
        self._writer = writer
        self._connect = connect
        self._sending = asyncio.Lock()
        self._connections: dict[int, _Connection] = {}
        self._last = 0

    async def _send(self, kind: int, number: int, size: int, data: bytes = b"") -> None:
        async with self._sending:
            self._writer.write(FRAME.pack(kind, number, size) + data)
            await self._writer.drain()

    async def accept(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """Carry one connection of an application until either side ends it."""
        if len(self._connections) >= MAX_CONNECTIONS:
            writer.close()
            return
        self._last += 1
        number, connection = self._last, _Connection()
        self._connections[number] = connection
        connection.task = asyncio.current_task()
        try:
            await self._send(OPEN, number, 0)
            await self._pump(number, connection, reader, writer)
        except (OSError, asyncio.CancelledError):
            writer.close()  # only the end of the whole channel cancels
        finally:
            self._connections.pop(number, None)

    async def _open(self, number: int, connection: _Connection) -> None:
        assert self._connect is not None
        try:
            try:
                reader, writer = await self._connect()
            except OSError:
                await self._send(CLOSE, number, 0)
                return
            await self._pump(number, connection, reader, writer)
        except OSError:
            pass  # the channel itself is gone, and run() ends
        finally:
            self._connections.pop(number, None)

    async def _pump(
        self,
        number: int,
        connection: _Connection,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        async def outward() -> None:
            while True:
                await connection.ready.wait()
                data = await reader.read(min(BLOCK, connection.credit))
                if not data:
                    return
                connection.credit -= len(data)
                if not connection.credit:
                    connection.ready.clear()
                await self._send(DATA, number, len(data), data)

        async def inward() -> None:
            while (data := await connection.arrived.get()) is not None:
                writer.write(data)
                await writer.drain()
                connection.unread -= len(data)
                await self._send(CREDIT, number, len(data))

        sending = asyncio.create_task(outward())
        receiving = asyncio.create_task(inward())
        try:
            await asyncio.wait(
                {sending, receiving}, return_when=asyncio.FIRST_COMPLETED
            )
            # Only the other end's own CLOSE finishes the receiving side without an error.
            if not receiving.done() or receiving.exception() is not None:
                await self._send(CLOSE, number, 0)
        finally:
            for pump in (sending, receiving):
                pump.cancel()
            await asyncio.gather(sending, receiving, return_exceptions=True)
            writer.close()

    async def run(self) -> None:
        """Serve the channel until it ends; raise ``ValueError`` on a wrong frame."""
        try:
            while True:
                try:
                    header = await self._reader.readexactly(FRAME.size)
                    kind, number, size = FRAME.unpack(header)
                    if kind == DATA and size > BLOCK:
                        raise ValueError("an oversized audio frame")
                    data = await self._reader.readexactly(size) if kind == DATA else b""
                except asyncio.IncompleteReadError:
                    return
                self._receive(kind, number, size, data)
        except OSError:
            return
        finally:
            tasks = [item.task for item in self._connections.values() if item.task]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    def _receive(self, kind: int, number: int, size: int, data: bytes) -> None:
        if kind == OPEN and self._connect is not None and number > self._last:
            if len(self._connections) >= MAX_LOCAL_CONNECTIONS:
                raise ValueError("too many audio connections")
            self._last = number
            connection = self._connections[number] = _Connection()
            connection.task = asyncio.create_task(self._open(number, connection))
            return
        if kind not in {DATA, CREDIT, CLOSE} or not 0 < number <= self._last:
            raise ValueError("an invalid audio frame")
        found = self._connections.get(number)
        if found is None:
            return  # it ended here while this frame was on its way
        if kind == CLOSE:
            found.arrived.put_nowait(None)
        elif kind == DATA:
            found.unread += size
            if not size or found.unread > WINDOW:
                raise ValueError("an audio connection exceeds its window")
            found.arrived.put_nowait(data)
        else:
            found.credit += size
            if not size or found.credit > WINDOW:
                raise ValueError("an invalid audio credit")
            found.ready.set()


# The local host --------------------------------------------------------------


def local_server(variables: Mapping[str, str]) -> tuple[Path, bool]:
    """Find the local sound server; the flag tells of a server that is no socket."""
    # It can list several servers, each with the machine that it is meant for.
    listed = [
        re.sub(r"^\{[^{}]*\}", "", item).removeprefix("unix:")
        for item in variables.get("PULSE_SERVER", "").split()
    ]
    named = next((item for item in listed if item.startswith("/")), None)
    ignored = bool(listed) and named is None
    if named is not None:
        path = Path(named)
    else:
        runtime = variables.get("XDG_RUNTIME_DIR", "")
        if not runtime.startswith("/"):
            raise ValueError(
                "there is no local sound server: neither PULSE_SERVER names a Unix "
                "socket nor is XDG_RUNTIME_DIR set"
            )
        path = Path(runtime) / "pulse" / SOCKET_NAME
    try:
        found = stat.S_ISSOCK(path.stat().st_mode)
    except OSError:
        found = False
    if not found or not answers(path, 0.05):
        raise ValueError(
            f"no local PipeWire or PulseAudio server answers at {path}; start one, or "
            "name its Unix socket in PULSE_SERVER"
        )
    return path, ignored


def control_argv(
    transport: list[str], destination: str, operation: str, remote: str, local: Path
) -> list[str]:
    """Build one forwarding request for the running master.

    ``ClearAllForwardings`` would drop this request silently, so only this command goes
    without it. No configuration file may be read then: ssh would also request every
    forwarding that the operator's own configuration names for the host.
    """
    argv = list(transport)
    for index in range(1, len(argv) - 1):
        if tuple(argv[index : index + 2]) == CLEAR_FORWARDINGS:
            del argv[index : index + 2]
            break
    else:
        raise ValueError("the SSH transport options changed")
    if operation not in {"forward", "cancel"} or any(
        "ClearAllForwardings" in item for item in argv
    ):
        raise ValueError("invalid SSH forwarding request")
    return [
        argv[0],
        "-F",
        "none",
        *argv[1:],
        "-O",
        operation,
        "-R",
        f"{_forward_path(remote)}:{_forward_path(str(local))}",
        "--",
        destination,
    ]


def _forward_path(path: str) -> str:
    """Quote a path for ``ssh -R``, which expands tokens and splits at colons."""
    if not path.startswith("/") or "${" in path or not path.isprintable():
        raise ValueError("the audio socket has an unusable path")
    return path.replace("\\", "\\\\").replace(":", "\\:").replace("%", "%%")


class AudioRelay:
    """Connect the master's end of the forwarding to the local sound server.

    PulseAudio identifies a client by the credentials of its first message. Its own
    library attaches them, ssh does not, and the kernel adds them only once the server
    has asked for them, shortly after it accepted. Data that arrives earlier would be
    refused now and then. The relay attaches them as the library does.
    """

    def __init__(self, server: Path) -> None:
        self.server = server
        self.path: Path | None = None
        # Set once a connection has come all the way to the sound server.
        self.reached = asyncio.Event()
        self._listener: asyncio.Server | None = None
        self._connections: set[asyncio.Task[None]] = set()

    async def start(self, private_directory: Path) -> Path:
        path = private_directory / RELAY_NAME
        self._listener = await asyncio.start_unix_server(self._accept, path)
        self.path = path
        path.chmod(0o600)
        return path

    async def _accept(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        if len(self._connections) >= MAX_LOCAL_CONNECTIONS:
            writer.close()
            return
        task = asyncio.current_task()
        assert task is not None
        self._connections.add(task)
        try:
            await self._serve(reader, writer)
        except (OSError, TimeoutError):
            pass  # either end is gone; the application sees a closed connection
        except asyncio.CancelledError:
            pass  # only close() cancels, and it waits for this task
        finally:
            self._connections.discard(task)
            writer.close()

    async def _serve(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        loop = asyncio.get_running_loop()
        with await connect(self.server) as server:
            self.reached.set()

            async def outward() -> None:
                while data := await reader.read(BLOCK):
                    await send_with_credentials(server, data)

            async def inward() -> None:
                while data := await loop.sock_recv(server, BLOCK):
                    writer.write(data)
                    await writer.drain()

            pumps = {asyncio.create_task(outward()), asyncio.create_task(inward())}
            try:
                done, _pending = await asyncio.wait(
                    pumps, return_when=asyncio.FIRST_COMPLETED
                )
                for pump in done:
                    pump.result()
            finally:
                for pump in pumps:
                    pump.cancel()
                await asyncio.gather(*pumps, return_exceptions=True)

    async def close(self) -> None:
        if self._listener is not None:
            self._listener.close()
        for task in tuple(self._connections):
            task.cancel()
        await asyncio.gather(*self._connections, return_exceptions=True)
        if self.path is not None:
            self.path.unlink(missing_ok=True)


async def send_with_credentials(connection: socket.socket, data: bytes) -> None:
    """Send everything, naming this process as the sender like libpulse does."""
    loop = asyncio.get_running_loop()
    credentials = struct.pack("iII", os.getpid(), os.getuid(), os.getgid())
    ancillary = [(socket.SOL_SOCKET, socket.SCM_CREDENTIALS, credentials)]
    view = memoryview(data)
    while view:
        try:
            sent = connection.sendmsg([view], ancillary)
        except BlockingIOError:
            writable = asyncio.Event()
            loop.add_writer(connection, writable.set)
            try:
                await writable.wait()
            finally:
                loop.remove_writer(connection)
            continue
        view = view[sent:]


# The remote host -------------------------------------------------------------


def runtime_directory() -> str:
    return os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"


def _owned(place: Path) -> bool:
    details = place.lstat()
    return (
        stat.S_ISDIR(details.st_mode)
        and details.st_uid == os.getuid()
        and not details.st_mode & 0o077
    )


def _write(place: Path, name: str, content: str) -> None:
    descriptor, temporary = tempfile.mkstemp(prefix=".audio-", dir=place)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(content)
        os.replace(temporary, place / name)
    except BaseException:
        with suppress(FileNotFoundError):
            os.unlink(temporary)
        raise


def prepare(place: Path, token: str) -> None:
    """Make room for a new forwarding and record which connection owns it.

    sshd never removes the socket of an ended forwarding, and refuses to bind over it.
    """
    if TOKEN.fullmatch(token) is None:
        raise ValueError("invalid audio owner")
    if len(os.fsencode(place / SOCKET_NAME)) > MAX_SOCKET_PATH:
        raise ValueError("the remote runtime directory has a too long path")
    with suppress(FileExistsError):
        place.mkdir(mode=0o700)
    if not _owned(place):
        raise ValueError("the remote audio directory is not private")
    _write(place, OWNER_NAME, token)
    _write(place, CONFIG_NAME, CLIENT_CONFIG)
    (place / SOCKET_NAME).unlink(missing_ok=True)


def listening(place: Path) -> bool:
    """Whether the socket is there: ssh reports success without creating one."""
    path = place / SOCKET_NAME
    try:
        details = path.lstat()
    except FileNotFoundError:
        return False
    return (
        _owned(place)
        and stat.S_ISSOCK(details.st_mode)
        and details.st_uid == os.getuid()
        and answers(path)
    )


def release(place: Path, token: str, *, everything: bool) -> None:
    """Remove a connection's own socket, unless a newer connection replaced it."""
    try:
        if not _owned(place) or (place / OWNER_NAME).read_text() != token:
            return
    except FileNotFoundError:
        return
    if everything:
        discard(place)
        return
    (place / SOCKET_NAME).unlink(missing_ok=True)


def discard(place: Path) -> None:
    """Remove the files of an ended session, and nothing that it did not create."""
    try:
        if not _owned(place):
            return
        for name in (SOCKET_NAME, CONFIG_NAME, OWNER_NAME):
            (place / name).unlink(missing_ok=True)
        place.rmdir()
    except OSError:
        pass  # already gone, or somebody else's file keeps the directory


async def serve(place: Path, token: str) -> None:
    """Own the socket of a container's session and carry its connections.

    The channel is this process's standard input and output. It ends with Elsewindow, and
    then the socket is removed, too.
    """
    prepare(place, token)
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=BLOCK)
    await loop.connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer
    )
    transport, protocol = await loop.connect_write_pipe(
        lambda: asyncio.StreamReaderProtocol(asyncio.StreamReader()), sys.stdout.buffer
    )
    writer = asyncio.StreamWriter(transport, protocol, None, loop)
    channel = Multiplexer(reader, writer)
    path = place / SOCKET_NAME
    listener = await asyncio.start_unix_server(channel.accept, path)
    try:
        path.chmod(0o600)
        writer.write(json.dumps({"directory": str(place)}).encode() + b"\n")
        await writer.drain()
        await channel.run()
    finally:
        listener.close()
        release(place, token, everything=False)


def main(arguments: list[str]) -> int:
    """Run one remote audio operation and print one JSON reply."""
    try:
        action, session, *values = arguments
        place = directory(runtime_directory(), session)
        result: dict[str, Any] = {}
        if action == "serve" and len(values) == 1:
            asyncio.run(serve(place, values[0]))
            return 0
        if action == "prepare" and len(values) == 1:
            prepare(place, values[0])
            result = {"directory": str(place)}
        elif action == "check" and not values:
            deadline = time.monotonic() + CONNECT_TIMEOUT
            while not (found := listening(place)) and time.monotonic() < deadline:
                time.sleep(0.1)
            result = {"listening": found}
        elif action in {"release", "discard"} and len(values) == 1:
            release(place, values[0], everything=action == "discard")
        else:
            raise ValueError("invalid audio operation")
    except (OSError, ValueError, UnicodeDecodeError):
        print(json.dumps({"error": "audio_failed"}), flush=True)
        return 1
    print(json.dumps(result), flush=True)
    return 0
