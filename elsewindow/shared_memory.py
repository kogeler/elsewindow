# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""One shared memory area for the pixels of a local container.

Xpra's server writes the pixels there and its client reads them, so they need neither
compression nor a pipe. Each connection has an area of its own. It is one open file
without a name: this process holds it here, and one small process of the account holds
it in the container. Each Xpra opens it through the holder of its own side.

Podman hands the open file over. LXD cannot, so the file is attached to the container
as a disk device for the moment in which the holder opens it, and detached at once.
"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import fcntl
import os
import re
import secrets
import shlex
import shutil
import tempfile
from collections.abc import Sequence
from pathlib import Path

from .container import CLOSE_TIMEOUT, PODMAN, ContainerMaster, stop_process

# Xpra drops an update that finds no room, so several 4K windows must fit at once.
AREA_SIZE = 256 * 1024 * 1024
FILE_NAME = "pixels"
# In the container. Only its root can write there.
PLACES = "/run/elsewindow"
DEVICE_PREFIX = "elsewindow-"
DEVICE_NAME = re.compile(rf"{DEVICE_PREFIX}[0-9a-f]{{32}}")
STEP_TIMEOUT = 20.0
MAX_ERROR = 512
# The bundled interpreter is built for an older C library and lacks these names of the
# kernel's interface, which every supported system has.
MFD_CLOEXEC = 0x1
MFD_ALLOW_SEALING = 0x2
F_ADD_SEALS = 1033
F_SEAL_SEAL = 0x1
F_SEAL_SHRINK = 0x2
F_SEAL_GROW = 0x4
# The account's process, whose descriptor 5 is the area. Xpra's server always opens
# the same link, so a persistent server finds the area of each new client.
HOLDER = """\
set -eu
own=/proc/$$/fd/5
test -w "$own"
ln -s "$own" "$1.$$"
mv -fT "$1.$$" "$1"
echo ready
cat >/dev/null || true
test "$(readlink "$1")" != "$own" || rm -f "$1"
"""
# The container's root in LXD. Nobody else can enter the place of the device, and the
# account gets the open file alone.
RECEIVER = """\
set -eu
umask 077
place=$1
tidy() {
    for _ in 1 2 3 4 5 6 7 8 9 10; do
        if rm -f "$place/%(file)s" 2>/dev/null; then break; fi
        sleep 0.5
    done
    rmdir "$place" 2>/dev/null || true
}
mkdir "$place"
trap tidy EXIT
echo waiting
read -r _
test -s "$place/%(file)s"
exec 5<>"$place/%(file)s"
echo opened
read -r _
tidy
trap - EXIT
"""
# Attaches the device and always detaches it. It has a session of its own, ignores
# signals and waits for the end of its input, so it also works after this process
# was killed. An absent source does not keep a container from starting.
GUARD = """\
trap '' HUP INT TERM PIPE
if error=$("$1" config device add "$2" "$3" disk "source=$4/%(file)s" \\
    "path=$5/%(file)s" required=false 2>&1 >/dev/null); then
    echo attached
    cat >/dev/null
    status=1
    for _ in 1 2 3 4 5; do
        if error=$("$1" config device remove "$2" "$3" 2>&1 >/dev/null); then
            status=0
            break
        fi
        sleep 1
    done
else
    status=2
    "$1" config device remove "$2" "$3" >/dev/null 2>&1
fi
rm -f "$4/%(file)s"
rmdir "$4"
if test "$status" != 0; then printf '%%s\\n' "$error" >&2; fi
exit "$status"
"""


class SharedMemoryError(RuntimeError):
    """Why this connection has no shared memory; the session works without it."""


def _printable(raw: bytes) -> str:
    text = " ".join(raw.decode("utf-8", errors="replace").split())
    return "".join(item for item in text if item.isprintable())[-MAX_ERROR:]


def _reserve(descriptor: int) -> None:
    """Take the whole area now: a page that is missing later would kill Xpra."""
    os.posix_fallocate(descriptor, 0, AREA_SIZE)


def _anonymous_area() -> int:
    library = ctypes.CDLL(None, use_errno=True)
    descriptor = int(
        library.memfd_create(b"elsewindow-pixels", MFD_CLOEXEC | MFD_ALLOW_SEALING)
    )
    if descriptor < 0:
        number = ctypes.get_errno()
        raise OSError(number, os.strerror(number))
    try:
        _reserve(descriptor)
        # The container cannot shorten the area under the client.
        fcntl.fcntl(descriptor, F_ADD_SEALS, F_SEAL_SHRINK | F_SEAL_GROW | F_SEAL_SEAL)
    except OSError:
        os.close(descriptor)
        raise
    return descriptor


def _named_area(directory: Path) -> int:
    descriptor = os.open(
        directory / FILE_NAME, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600
    )
    try:
        # Tells other sessions that the device of this file is in use.
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _reserve(descriptor)
        # The container's accounts are other users here. Its directory is private, and
        # so is the place of the device, so only an open file leads to it.
        os.fchmod(descriptor, 0o666)  # nosec B103
    except OSError:
        os.close(descriptor)
        raise
    return descriptor


def _abandoned(source: str) -> bool:
    """Whether no process can need the device of this file any more."""
    try:
        descriptor = os.open(source, os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW)
    except FileNotFoundError:
        return True
    except OSError:
        return False  # the file of another account
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    finally:
        os.close(descriptor)
    return True


class SharedPixels:
    """The area of one connection, from its creation to its end."""

    def __init__(
        self, container: ContainerMaster, link: str, runtime: str | None
    ) -> None:
        self.container = container
        self.link = link
        self.runtime = runtime
        self.descriptor: int | None = None
        self._holder: asyncio.subprocess.Process | None = None
        self._guard: asyncio.subprocess.Process | None = None
        self._device = ""
        self._directory: Path | None = None

    @property
    def client_path(self) -> str:
        """Return what the local Xpra opens while this process lives."""
        return f"/proc/{os.getpid()}/fd/{self.descriptor}"

    async def open(self) -> None:
        """Bring the area to both sides, or explain why that is impossible."""
        try:
            async with asyncio.timeout(STEP_TIMEOUT):
                if self.container.spec.runtime == PODMAN:
                    await self._hand_over()
                else:
                    await self._attach()
                await self._expect(b"ready")
        except TimeoutError:
            raise SharedMemoryError("the container did not answer in time") from None
        except OSError as error:
            raise SharedMemoryError(
                f"cannot create the area: {error.strerror}"
            ) from None

    async def _hand_over(self) -> None:
        self.descriptor = _anonymous_area()
        self._holder = await self._start(
            self.container.descriptor_argv(
                self.descriptor, f"set -- {shlex.quote(self.link)}\n{HOLDER}"
            ),
            self.descriptor,
        )

    async def _attach(self) -> None:
        if self.runtime is None:
            raise SharedMemoryError("XDG_RUNTIME_DIR is not a private directory")
        await self._remove_abandoned()
        token = secrets.token_hex(16)
        place = f"{PLACES}/shared-{token}"
        names = {"file": FILE_NAME}
        self._directory = Path(
            tempfile.mkdtemp(prefix="elsewindow-shared-", dir=self.runtime)
        )
        self.descriptor = _named_area(self._directory)
        holder = shlex.join(
            [*self.container.account_argv(), "/bin/sh", "-c", HOLDER, "sh", self.link]
        )
        self._holder = await self._start(
            self.container.root_argv(
                f"set -- {place}\n{RECEIVER % names}exec {holder}\n"
            )
        )
        await self._expect(b"waiting")
        self._device = f"{DEVICE_PREFIX}{token}"
        self._guard = await self._start(
            (
                *("/bin/sh", "-c", GUARD % names, "elsewindow"),
                str(self.container.program),
                self.container.spec.name,
                self._device,
                str(self._directory),
                place,
            ),
            # It keeps the lock if this process is killed.
            self.descriptor,
        )
        assert self._guard.stdout is not None and self._guard.stderr is not None
        if await self._guard.stdout.readline() != b"attached\n":
            reason = _printable(await self._guard.stderr.read())
            raise SharedMemoryError(f"LXD did not attach the area: {reason}")
        await self._continue(b"opened")
        # Both sides have the open file, so its name and the device can go at once.
        if (warning := await self._detach()) is not None:
            raise SharedMemoryError(warning)
        self._send()

    async def _start(
        self, argv: Sequence[str], *descriptors: int
    ) -> asyncio.subprocess.Process:
        return await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            pass_fds=descriptors,
            start_new_session=True,
        )

    def _send(self) -> None:
        assert self._holder is not None and self._holder.stdin is not None
        self._holder.stdin.write(b"\n")

    async def _continue(self, answer: bytes) -> None:
        self._send()
        await self._expect(answer)

    async def _expect(self, answer: bytes) -> None:
        holder = self._holder
        assert holder is not None and holder.stdout is not None
        assert holder.stderr is not None
        if await holder.stdout.readline() != answer + b"\n":
            if holder.stdin is not None:
                holder.stdin.close()
            reason = _printable(await holder.stderr.read(4096))
            raise SharedMemoryError(
                "the container cannot open the area" + (reason and f": {reason}")
            )

    async def _lxc(self, *arguments: str) -> str | None:
        """Return the output of one LXD command, or nothing if it failed."""
        process = await asyncio.create_subprocess_exec(
            str(self.container.program),
            *arguments,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            stdout, _stderr = await process.communicate()
        finally:
            await stop_process(process)
        return None if process.returncode else stdout.decode(errors="replace").strip()

    async def _remove_abandoned(self) -> None:
        """Remove the devices of sessions whose guard was killed or lost its power."""
        device = ("config", "device")
        name = self.container.spec.name
        for entry in (await self._lxc(*device, "list", name) or "").splitlines():
            if DEVICE_NAME.fullmatch(entry) is None:
                continue
            source = await self._lxc(*device, "get", name, entry, "source")
            path = Path(source or "")
            if (
                path.name != FILE_NAME
                or not path.parent.name.startswith("elsewindow-shared-")
                or not _abandoned(str(path))
            ):
                continue
            await self._lxc(*device, "remove", name, entry)
            shutil.rmtree(path.parent, ignore_errors=True)

    async def _detach(self) -> str | None:
        """End the guard, which removes the device and the name of the file."""
        guard = self._guard
        if guard is None:
            if self._directory is not None:
                shutil.rmtree(self._directory, ignore_errors=True)
            return None
        assert guard.stdin is not None and guard.stderr is not None
        guard.stdin.close()
        command = f"lxc config device remove {self.container.spec.name} {self._device}"
        try:
            # It goes on by itself if this is not enough, so it is never killed.
            async with asyncio.timeout(STEP_TIMEOUT):
                reason = _printable(await guard.stderr.read())
                status = await guard.wait()
        except TimeoutError:
            self._guard = None
            return f"LXD has not detached the area yet; if it stays, run: {command}"
        self._guard = None
        if status == 1:
            return f"LXD did not detach the area ({reason}); run: {command}"
        return None

    async def close(self) -> str | None:
        """Release the area on both sides; return what the operator has to do."""
        # The device goes first: the container cannot remove the place before.
        warning = await self._detach()
        holder = self._holder
        if holder is not None:
            self._holder = None
            if holder.stdin is not None:
                holder.stdin.close()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(holder.wait(), CLOSE_TIMEOUT)
            await stop_process(holder)
        if self.descriptor is not None:
            os.close(self.descriptor)
            self.descriptor = None
        return warning
