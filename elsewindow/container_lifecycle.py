# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""The session's side of the guard that owns a container's start and end."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import subprocess
import sys
import zlib
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from importlib.resources import files
from typing import Any

from ssh_wrapper.errors import SSHError

from .container_options import create_argv, new_marks, random_name

LOCK_FILE = "elsewindow-containers.lock"
LOADER = (
    "import base64,sys,zlib;"
    "__source__=zlib.decompress(base64.b64decode(sys.argv[1])).decode();"
    "__module__=type(sys)('elsewindow_guard');"
    "sys.modules['elsewindow_guard']=__module__;"
    "exec(compile(__source__,'<elsewindow-guard>','exec'),__module__.__dict__);"
    "raise SystemExit(__module__.main(sys.argv[2:]))"
)
MAX_LINE = 64 * 1024
# Longer than the guard allows itself for a stop, by force at last.
END_TIMEOUT = 900.0


def private_runtime() -> str | None:
    """Return the runtime directory if only this user can reach into it."""
    runtime = os.environ.get("XDG_RUNTIME_DIR", "")
    try:
        info = os.lstat(runtime) if os.path.isabs(runtime) else None
    except OSError:
        info = None
    if info is None or info.st_uid != os.getuid() or info.st_mode & 0o077:
        return None
    return runtime


@dataclass(frozen=True, slots=True)
class Entered:
    """The running container, and what was done for that."""

    identity: str
    name: str
    user: str
    created: bool
    started: bool
    # Another session started it, and will stop it.
    borrowed: bool


class Guard:
    """A process that outlives this one if necessary.

    asyncio kills the children it knows when its loop ends, so it does not know this one.
    """

    def __init__(
        self,
        argv: Sequence[str],
        *descriptors: int,
        errors: bool = False,
    ) -> None:
        self._process = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE if errors else None,
            pass_fds=descriptors,
            start_new_session=True,
        )
        self._readers: dict[str, asyncio.StreamReader] = {}

    async def _reader(self, name: str) -> asyncio.StreamReader:
        if name not in self._readers:
            reader = asyncio.StreamReader(limit=MAX_LINE)
            await asyncio.get_running_loop().connect_read_pipe(
                lambda: asyncio.StreamReaderProtocol(reader),
                getattr(self._process, name),
            )
            self._readers[name] = reader
        return self._readers[name]

    async def readline(self) -> bytes:
        return await (await self._reader("stdout")).readline()

    async def errors(self) -> bytes:
        return await (await self._reader("stderr")).read()

    def write(self, data: bytes) -> None:
        """Send a few words, which always fit into the pipe of a live process."""
        assert self._process.stdin is not None
        with suppress(OSError, ValueError):
            self._process.stdin.write(data)
            self._process.stdin.flush()

    def finish(self) -> None:
        """Close its input, which tells it to clean up and to end."""
        assert self._process.stdin is not None
        with suppress(OSError):
            self._process.stdin.close()

    async def wait(self) -> int:
        while (status := self._process.poll()) is None:
            await asyncio.sleep(0.02)
        return status


class ContainerLifecycle:
    """One guard, from the first look at the container to its stop."""

    def __init__(self, runtime: str, program: str, *, persistent: bool) -> None:
        self.runtime = runtime
        self.program = program
        self.persistent = persistent
        self.entered: Entered | None = None
        self._guard: Guard | None = None

    @staticmethod
    def new_name(name: str | None) -> str:
        return name or random_name()

    async def use(self, name: str) -> Entered:
        """Join a running container, or start a stopped one."""
        return await self._begin(name, {})

    async def create(
        self, name: str, image: str, options: Sequence[str], *, remove: bool
    ) -> Entered:
        """Create and start a container that does not exist yet."""
        marks = new_marks(name, os.getuid(), temporary=remove)
        command = create_argv(self.runtime, self.program, image, options, marks)
        return await self._begin(name, {"create": command, "marks": marks})

    async def _begin(self, name: str, more: Mapping[str, Any]) -> Entered:
        runtime = private_runtime()
        request = {
            "runtime": self.runtime,
            "program": self.program,
            "name": name,
            "locks": None if runtime is None else f"{runtime}/{LOCK_FILE}",
            "persistent": self.persistent,
            **more,
        }
        source = files("elsewindow").joinpath("container_guard.py").read_bytes()
        # Its standard error is this one: a creation shows its progress there.
        self._guard = Guard(
            (
                *(sys.executable, "-I", "-c", LOADER),
                base64.b64encode(zlib.compress(source)).decode(),
            )
        )
        self._guard.write(json.dumps(request).encode() + b"\n")
        answer = await self._read()
        if "error" in answer:
            raise SSHError(str(answer["error"]), str(answer["message"]))
        try:
            self.entered = Entered(**answer)
        except TypeError:
            raise SSHError(
                "container_failed", "the guard of the container ended early"
            ) from None
        return self.entered

    async def _read(self) -> dict[str, Any]:
        assert self._guard is not None
        try:
            answer = json.loads(await self._guard.readline())
        except ValueError:
            return {}
        return answer if isinstance(answer, dict) else {}

    def keep(self) -> None:
        """Keep a new container: from now on the operator has something there."""
        if self._guard is not None:
            self._guard.write(b"keep\n")

    async def close(self, waiting: Callable[[], None]) -> tuple[str, str]:
        """Let the guard finish; return what became of the container.

        It goes on by itself while another session uses the container.
        """
        guard = self._guard
        if guard is None:
            return "untouched", ""
        guard.finish()
        try:
            async with asyncio.timeout(END_TIMEOUT):
                while answer := await self._read():
                    if "waiting" in answer:
                        waiting()
                        return "waiting", ""
                    # An answer of an interrupted start can come before the last one.
                    if "end" in answer:
                        await guard.wait()
                        return str(answer["end"]), str(answer.get("reason", ""))
        except TimeoutError:
            return "failed", "no answer in time"
        finally:
            self._guard = None
        return "failed", "its guard ended early"
