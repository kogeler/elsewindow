# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""One shared memory area for the pixels of a local container.

Xpra's server writes the pixels there and its client reads them, so they need neither
compression nor a pipe. Each connection has an area of its own. It is one open file
without a name: this process holds it here, and one small process of the account holds
it in the container. Each Xpra opens it through the holder of its own side.

Podman hands the open file over. Docker cannot, but there an account with the numbers of
this user can create the file, which this process then opens through the holder. LXD has
other numbers, so the file is attached to the container as a disk device for the moment in
which the holder opens it, and detached at once.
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
import stat
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path

from .container import (
    CLOSE_TIMEOUT,
    COMMAND_TIMEOUT,
    DOCKER,
    PODMAN,
    ContainerMaster,
    stop_process,
)
from .container_lifecycle import Guard

# Xpra drops an update that finds no room, so several 4K windows must fit at once.
AREA_SIZE = 256 * 1024 * 1024
FILE_NAME = "pixels"
DIRECTORY_PREFIX = "elsewindow-shared-"
# Older than any file that its session has not locked yet.
STALE_SECONDS = 60.0
# In the container. Only its root can write there.
PLACES = "/run/elsewindow"
DEVICE_PREFIX = "elsewindow-"
DEVICE_NAME = re.compile(rf"{DEVICE_PREFIX}[0-9a-f]{{32}}")
DETACH_TIMEOUT = 20.0
# The fork's release 8.0-r44916-8 is the first whose server handles a full area.
FIRST_REVISION = (44916, 8)
MAX_ERROR = 512
# The bundled interpreter is built for an older C library and lacks these names of the
# kernel's interface, which every supported system has.
MFD_CLOEXEC = 0x1
MFD_ALLOW_SEALING = 0x2
F_ADD_SEALS = 1033
F_GET_SEALS = 1034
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
# Creates the area in Docker's container and becomes its holder. The container pays for
# the memory, and beyond its limit the kernel would end processes of the application.
CREATOR = """\
import fcntl, mmap, os, sys
size, token, holder, link = int(sys.argv[1]), sys.argv[2].encode(), *sys.argv[3:5]
def number(name):
    try:
        with open(f"/sys/fs/cgroup/{name}") as stream:
            return int(stream.read())
    except (OSError, ValueError):
        return None
limit, used = number("memory.max"), number("memory.current")
if limit is not None and limit - (used or 0) < 2 * size:
    raise SystemExit("its memory limit leaves no room")
area = os.memfd_create("elsewindow-pixels", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
os.posix_fallocate(area, 0, size)
fcntl.fcntl(area, %(add_seals)d, %(seals)d)
with mmap.mmap(area, size) as view:
    view[: len(token)] = token
os.dup2(area, 5)
os.execv("/bin/sh", ("sh", "-c", holder, "sh", link, token.decode()))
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


def release_reason(versions: Sequence[str]) -> str | None:
    """Return why these releases of Xpra must not share memory.

    Before this release a window could keep an old picture after its client had hung.
    """
    for version in versions:
        found = re.search(r"-r([0-9]+)-([0-9]+)$", version)
        if found is None or tuple(map(int, found.groups())) < FIRST_REVISION:
            return (
                f"Xpra {version} can leave old pictures in a window with it; "
                "--xpra-upgrade updates both sides"
            )
    return None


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


def _open_sealed(place: Path, token: str) -> int | None:
    """Open memory with this word at its start, and nothing else.

    A file can have any name, so its kind is known before it is really opened.
    """
    found = os.open(place, os.O_PATH | os.O_CLOEXEC)
    try:
        if not stat.S_ISREG(os.fstat(found).st_mode):
            return None
        descriptor = os.open(
            f"/proc/self/fd/{found}", os.O_RDWR | os.O_CLOEXEC | os.O_NONBLOCK
        )
    finally:
        os.close(found)
    wanted = F_SEAL_SHRINK | F_SEAL_GROW
    try:
        # Only memory has seals; any other file is an error here.
        if (
            fcntl.fcntl(descriptor, F_GET_SEALS) & wanted == wanted
            and os.fstat(descriptor).st_size == AREA_SIZE
            and os.pread(descriptor, len(token), 0) == token.encode()
        ):
            os.pwrite(descriptor, bytes(len(token)), 0)
            return descriptor
    except OSError:
        os.close(descriptor)
        raise
    os.close(descriptor)
    return None


def _adopt(token: str, container: str) -> int:
    """Find the holder among this machine's processes and open its area.

    The container is not trusted: the process must belong to this user and to exactly
    this container, and its file must be memory that nobody can shorten.
    """
    last = token.encode() + b"\0"
    for entry in Path("/proc").iterdir():
        if not entry.name.isdecimal():
            continue
        try:
            if (
                entry.stat().st_uid != os.getuid()
                or not (entry / "cmdline").read_bytes().endswith(last)
                or container not in (entry / "cgroup").read_text()
            ):
                continue
            place = entry / "fd/5"
            if not os.readlink(place).startswith("/memfd:"):
                continue
            descriptor = _open_sealed(place, token)
        except OSError:
            continue
        if descriptor is not None:
            return descriptor
    raise SharedMemoryError(
        "this machine does not show the memory of the container, for example because "
        "Docker runs in a virtual machine or with other user numbers"
    )


class SharedPixels:
    """The area of one connection, from its creation to its end."""

    def __init__(
        self, container: ContainerMaster, link: str, directory: str | None
    ) -> None:
        self.container = container
        self.link = link
        # The private directory of this user, for the file that LXD needs.
        self.private = directory
        self.descriptor: int | None = None
        self._holder: asyncio.subprocess.Process | None = None
        self._guard: Guard | None = None
        self._device = ""
        self._directory: Path | None = None

    @property
    def client_path(self) -> str:
        """Return what the local Xpra opens while this process lives."""
        return f"/proc/{os.getpid()}/fd/{self.descriptor}"

    async def open(self) -> None:
        """Bring the area to both sides, or explain why that is impossible."""
        try:
            async with asyncio.timeout(COMMAND_TIMEOUT):
                runtime = self.container.spec.runtime
                if runtime == PODMAN:
                    await self._hand_over()
                elif runtime == DOCKER:
                    await self._take_over()
                    return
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

    async def _take_over(self) -> None:
        """Open the area that an account with this user's numbers created inside."""
        account = self.container.account
        assert account is not None
        if (account.uid, account.gid) != (os.getuid(), os.getgid()):
            raise SharedMemoryError(
                f"the account {account.name} of the container has the numbers "
                f"{account.uid}:{account.gid}, and only {os.getuid()}:{os.getgid()} can "
                "share memory with you"
            )
        token = secrets.token_hex(16)
        creator = CREATOR % {
            "add_seals": F_ADD_SEALS,
            "seals": F_SEAL_SHRINK | F_SEAL_GROW | F_SEAL_SEAL,
        }
        self._holder = await self._start(
            self.container.command_argv(
                shlex.join(
                    (
                        *("python3", "-I", "-c", creator),
                        *(str(AREA_SIZE), token, HOLDER, self.link),
                    )
                )
            )
        )
        await self._expect(b"ready")
        self.descriptor = _adopt(token, self.container.target)

    async def _attach(self) -> None:
        if self.private is None:
            raise SharedMemoryError("XDG_RUNTIME_DIR is not a private directory")
        await self._remove_abandoned()
        token = secrets.token_hex(16)
        place = f"{PLACES}/shared-{token}"
        names = {"file": FILE_NAME}
        self._directory = Path(
            tempfile.mkdtemp(prefix=DIRECTORY_PREFIX, dir=self.private)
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
        self._guard = Guard(
            (
                *("/bin/sh", "-c", GUARD % names, "elsewindow"),
                str(self.container.program),
                self.container.name,
                self._device,
                str(self._directory),
                place,
            ),
            # It keeps the lock if this process is killed.
            self.descriptor,
            errors=True,
        )
        if await self._guard.readline() != b"attached\n":
            reason = _printable(await self._guard.errors())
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
        """Remove the devices and files of sessions that died together with their guard."""
        device = ("config", "device")
        name = self.container.name
        for entry in (await self._lxc(*device, "list", name) or "").splitlines():
            if DEVICE_NAME.fullmatch(entry) is None:
                continue
            source = await self._lxc(*device, "get", name, entry, "source")
            path = Path(source or "")
            if (
                path.name != FILE_NAME
                or not path.parent.name.startswith(DIRECTORY_PREFIX)
                or not _abandoned(str(path))
            ):
                continue
            await self._lxc(*device, "remove", name, entry)
            shutil.rmtree(path.parent, ignore_errors=True)
        # A session that was killed before its guard ran has left only the file.
        assert self.private is not None
        for path in Path(self.private).glob(f"{DIRECTORY_PREFIX}*"):
            with contextlib.suppress(OSError):
                if (
                    time.time() - path.lstat().st_mtime > STALE_SECONDS
                    and (path / FILE_NAME).exists()
                    and _abandoned(str(path / FILE_NAME))
                ):
                    shutil.rmtree(path, ignore_errors=True)

    async def _detach(self) -> str | None:
        """End the guard, which removes the device and the name of the file."""
        guard = self._guard
        if guard is None:
            if self._directory is not None:
                shutil.rmtree(self._directory, ignore_errors=True)
            return None
        guard.finish()
        command = f"lxc config device remove {self.container.name} {self._device}"
        try:
            # It goes on by itself if this is not enough, so it is never killed.
            async with asyncio.timeout(DETACH_TIMEOUT):
                reason = _printable(await guard.errors())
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
