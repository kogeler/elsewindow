# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Opt-in sound: the local PulseAudio socket, offered through the owned SSH master.

The application speaks the PulseAudio protocol to a Unix socket in a private remote
directory. The master forwards it to a relay of this process, and the relay connects
to the local sound server. Xpra's own audio stays disabled. The remote host runs
``main`` of this module from the source it receives with the other helpers.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import stat
import struct
import tempfile
import time
from collections.abc import Mapping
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
# A forwarding without a working local end closes a new connection at once.
REFUSAL_SECONDS = 0.3
BLOCK = 64 * 1024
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


def answers(path: Path, patience: float = REFUSAL_SECONDS) -> bool:
    """Whether a server accepts a connection here and keeps it."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(CONNECT_TIMEOUT)
        try:
            connection.connect(str(path))
            connection.settimeout(patience)
            return connection.recv(1) != b""
        except TimeoutError:
            return True  # it waits for the client to speak first
        except OSError:
            return False


# The local host --------------------------------------------------------------


def local_server(variables: Mapping[str, str]) -> tuple[Path, bool]:
    """Find the local sound server; the flag tells of a server that is no socket."""
    named = re.sub(r"^\{[^{}]*\}", "", variables.get("PULSE_SERVER", "").strip())
    named = named.removeprefix("unix:")
    ignored = bool(named) and not named.startswith("/")
    if named.startswith("/"):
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
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
            server.setblocking(False)
            async with asyncio.timeout(CONNECT_TIMEOUT):
                await loop.sock_connect(server, str(self.server))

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
    credentials = struct.pack("3i", os.getpid(), os.getuid(), os.getgid())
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


def main(arguments: list[str]) -> int:
    """Run one remote audio operation and print one JSON reply."""
    try:
        action, session, *values = arguments
        place = directory(runtime_directory(), session)
        result: dict[str, Any] = {}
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
