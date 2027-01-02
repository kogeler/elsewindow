# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""The shared area of a container's pixels, with this machine as the container."""

from __future__ import annotations

import asyncio
import dataclasses
import mmap
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from elsewindow import cli, shared_memory
from elsewindow.config import XpraConfig
from elsewindow.container import (
    DOCKER,
    LXC,
    PODMAN,
    Account,
    ContainerMaster,
    ContainerSpec,
)
from elsewindow.session import XpraSession
from elsewindow.shared_memory import SharedMemoryError, SharedPixels
from tests.session_fixtures import install_programs, session_config

SIZE = 64 * 1024
# Runs the wanted shell here. A device is a directory with its two paths, and a hard
# link stands for the mount of its file.
RUNTIME = """#!/bin/sh
devices=$FAKE_HOME/devices
if test "$1" = config; then
    device=$devices/$5
    case $3 in
    list) ls "$devices"; exit;;
    get) cat "$device/$6"; exit;;
    add)
        printf '%s\\n' "$*" >> "$FAKE_HOME/added"
        test ! -e "$FAKE_HOME/refuse" || { echo "Error: not allowed" >&2; exit 1; }
        mkdir "$device"
        printf '%s' "${7#source=}" > "$device/source"
        printf '%s' "${8#path=}" > "$device/path"
        ln "${7#source=}" "${8#path=}"; exit;;
    remove)
        test ! -e "$FAKE_HOME/stuck" || { echo "Error: busy" >&2; exit 1; }
        test -e "$device" || exit 1
        rm -f "$(cat "$device/path")"; rm -r "$device"; exit;;
    esac
fi
while test "$1" != /bin/sh; do shift; done
exec "$@"
"""


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in ("devices", "places", "runtime", "inside"):
        (tmp_path / name).mkdir(mode=0o700)
    program = tmp_path / "runtime-program"
    program.write_text(RUNTIME, encoding="utf-8")
    program.chmod(0o755)
    monkeypatch.setenv("FAKE_HOME", str(tmp_path))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setattr(shared_memory, "AREA_SIZE", SIZE)
    monkeypatch.setattr(shared_memory, "PLACES", str(tmp_path / "places"))
    # Entering another account needs root.
    monkeypatch.setattr(ContainerMaster, "account_argv", lambda _self: ["env"])
    return tmp_path


def prepare(master: ContainerMaster, home: Path) -> ContainerMaster:
    master.program = home / "runtime-program"
    master.account = Account("app", 1000, 1000, str(home), "/bin/sh")
    master.xdg_runtime_dir = str(home / "inside")
    return master


def area(home: Path, runtime: str) -> SharedPixels:
    master = ContainerMaster(ContainerSpec(runtime, "box", "app"), connect_timeout=5)
    return SharedPixels(
        prepare(master, home), str(home / "inside/link"), str(home / "runtime")
    )


def remains(home: Path) -> list[str]:
    return [
        str(path.relative_to(home))
        for name in ("devices", "places", "runtime", "inside")
        for path in (home / name).iterdir()
    ]


def eventually(condition: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 15
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.05)


@pytest.mark.parametrize("runtime", [PODMAN, LXC])
def test_both_sides_see_the_same_memory_and_nothing_remains(
    runtime: str, home: Path
) -> None:
    async def run() -> None:
        pixels = area(home, runtime)
        await pixels.open()
        # Only the link of the account is left while the session lasts.
        assert remains(home) == ["inside/link"]
        paths = (pixels.client_path, pixels.link)
        files = [os.open(path, os.O_RDWR) for path in paths]
        try:
            with (
                mmap.mmap(files[0], 0) as client,
                mmap.mmap(files[1], 0) as server,
            ):
                assert len(client) == len(server) == SIZE
                server[:6] = b"pixels"
                client[-3:] = b"end"
                assert (client[:6], server[-3:]) == (b"pixels", b"end")
        finally:
            for file in files:
                os.close(file)
        assert await pixels.close() is None
        assert await pixels.close() is None

    asyncio.run(run())
    assert remains(home) == []


def test_podman_cannot_shorten_the_area(home: Path) -> None:
    async def run() -> None:
        pixels = area(home, PODMAN)
        try:
            await pixels.open()
            with pytest.raises(PermissionError):
                os.truncate(pixels.link, 0)
        finally:
            await pixels.close()

    asyncio.run(run())


def docker(home: Path, monkeypatch: pytest.MonkeyPatch) -> SharedPixels:
    """Docker's stand-in runs the account's processes here, in this process's group."""
    container = Path("/proc/self/cgroup").read_text().strip()
    pixels = area(home, DOCKER)
    pixels.container.target = container
    pixels.container.account = Account(
        "app", os.getuid(), os.getgid(), str(home), "/bin/sh"
    )
    monkeypatch.setattr(
        pixels.container, "command_argv", lambda program: ["/bin/sh", "-c", program]
    )
    return pixels


def test_docker_shares_the_memory_that_its_account_creates(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        pixels = docker(home, monkeypatch)
        await pixels.open()
        assert remains(home) == ["inside/link"]
        files = [os.open(path, os.O_RDWR) for path in (pixels.client_path, pixels.link)]
        try:
            with (
                mmap.mmap(files[0], 0) as client,
                mmap.mmap(files[1], 0) as server,
            ):
                assert len(client) == len(server) == SIZE
                assert client[:64] == bytes(64)
                server[:6] = b"pixels"
                assert client[:6] == b"pixels"
        finally:
            for file in files:
                os.close(file)
        with pytest.raises(PermissionError):
            os.truncate(pixels.client_path, 0)
        assert await pixels.close() is None

    asyncio.run(run())
    assert remains(home) == []


@pytest.mark.parametrize(
    ("change", "text"),
    [("account", "can share memory with you"), ("container", "does not show")],
)
def test_docker_trusts_only_the_account_in_its_own_container(
    change: str, text: str, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        pixels = docker(home, monkeypatch)
        if change == "account":
            other = Account("app", os.getuid() + 1, os.getgid(), str(home), "/bin/sh")
            pixels.container.account = other
        else:
            pixels.container.target = "ab" * 32
        with pytest.raises(SharedMemoryError, match=text):
            await pixels.open()
        await pixels.close()

    asyncio.run(run())
    assert remains(home) == []


def test_lxd_gets_one_optional_file_in_a_private_place(home: Path) -> None:
    async def run() -> None:
        pixels = area(home, LXC)
        await pixels.open()
        await pixels.close()

    asyncio.run(run())
    command = (home / "added").read_text().split()
    assert command[:4] == ["config", "device", "add", "box"]
    assert "required=false" in command
    source = next(item for item in command if item.startswith("source="))
    assert source.startswith(f"source={home}/runtime/") and source.endswith("/pixels")


def test_a_newer_client_takes_the_link_and_keeps_it(home: Path) -> None:
    async def run() -> None:
        older, newer = area(home, PODMAN), area(home, PODMAN)
        await older.open()
        await newer.open()
        target = os.readlink(newer.link)
        await older.close()
        assert os.readlink(newer.link) == target
        await newer.close()

    asyncio.run(run())
    assert remains(home) == []


def test_a_refused_device_is_explained(home: Path) -> None:
    (home / "refuse").touch()

    async def run() -> None:
        pixels = area(home, LXC)
        with pytest.raises(SharedMemoryError, match="Error: not allowed"):
            await pixels.open()
        assert await pixels.close() is None

    asyncio.run(run())
    eventually(lambda: remains(home) == [])


def test_a_device_that_stays_comes_with_its_command(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (home / "stuck").touch()
    monkeypatch.setattr(
        shared_memory, "GUARD", shared_memory.GUARD.replace("sleep 1", ":")
    )

    async def run() -> None:
        pixels = area(home, LXC)
        with pytest.raises(
            SharedMemoryError, match="busy.*lxc config device remove box elsewindow-"
        ):
            await pixels.open()
        await pixels.close()

    asyncio.run(run())
    left = list((home / "devices").iterdir())
    assert len(left) == 1

    # The next session removes it, but not the devices of anybody else.
    (home / "stuck").unlink()
    foreign = home / "devices/disk"
    foreign.mkdir()
    (foreign / "source").write_text("/srv/data")
    asyncio.run(run_once(area(home, LXC)))
    assert list((home / "devices").iterdir()) == [foreign]


async def run_once(pixels: SharedPixels) -> None:
    await pixels.open()
    await pixels.close()


def test_the_device_of_a_live_session_stays(home: Path) -> None:
    directory = home / "runtime/elsewindow-shared-other"
    directory.mkdir()
    descriptor = shared_memory._named_area(directory)
    device = home / f"devices/{shared_memory.DEVICE_PREFIX}{'0' * 32}"
    device.mkdir()
    (device / "source").write_text(str(directory / "pixels"))
    try:
        asyncio.run(run_once(area(home, LXC)))
        assert device.exists() and directory.exists()
    finally:
        os.close(descriptor)
    asyncio.run(run_once(area(home, LXC)))
    assert remains(home) == []


def test_a_killed_program_still_detaches_the_device(home: Path) -> None:
    """Kill it at the worst moment: the device is attached and nobody confirmed."""
    script = f"""
import asyncio, os, signal
from pathlib import Path
from elsewindow import shared_memory
from elsewindow.container import ContainerMaster
from tests.test_shared_memory import area
home = Path({str(home)!r})
shared_memory.AREA_SIZE = {SIZE}
shared_memory.PLACES = str(home / "places")
ContainerMaster.account_argv = lambda _self: ["env"]
class Killed(shared_memory.SharedPixels):
    async def _continue(self, answer):
        assert list((home / "devices").iterdir())
        os.killpg(0, signal.SIGKILL)
pixels = area(home, "lxc")
pixels.__class__ = Killed
asyncio.run(pixels.open())
"""
    completed = subprocess.run(
        [sys.executable, "-c", script], start_new_session=True, timeout=30, check=False
    )
    assert completed.returncode == -signal.SIGKILL
    assert (home / "added").exists()
    eventually(lambda: remains(home) == [])


def test_a_container_that_does_not_answer_is_given_up(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shared_memory, "STEP_TIMEOUT", 0.5)
    monkeypatch.setattr(shared_memory, "HOLDER", "exec sleep 60")
    monkeypatch.setattr(shared_memory, "CLOSE_TIMEOUT", 0.1)

    async def run() -> None:
        pixels = area(home, PODMAN)
        with pytest.raises(SharedMemoryError, match="in time"):
            await pixels.open()
        await pixels.close()

    asyncio.run(run())


def container_session(tmp_path: Path, home: Path, **changes: object) -> XpraSession:
    session = XpraSession(
        dataclasses.replace(
            session_config(tmp_path),
            connection=ContainerSpec(LXC, "box", "app"),
            **changes,
        )
    )
    assert session.container is not None
    prepare(session.container, home)
    session._wrapper = home / "wrapper"
    session._remote_display = "wayland-0"
    return session


def mapped(argv: tuple[str, ...] | list[str]) -> list[str]:
    return [item for item in argv if item.startswith("--mmap")]


def test_a_session_offers_the_area_to_both_peers(tmp_path: Path, home: Path) -> None:
    session = container_session(tmp_path, home)
    server = mapped(session.server_argv())
    assert server == [f"--mmap={home}/inside/elsewindow-pixels-{session.session_id}"]

    async def run() -> None:
        assert mapped(session.attach_argv()) == []
        await session._open_shared_memory()
        (client,) = mapped(session.attach_argv())
        assert os.path.samefile(
            client.removeprefix("--mmap="), server[0].removeprefix("--mmap=")
        )
        await session._close_shared_memory()

    try:
        asyncio.run(run())
    finally:
        session.journal.close()
    assert remains(home) == []


@pytest.mark.parametrize("refused", [True, False])
def test_a_session_works_without_the_area(
    refused: bool, tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = container_session(tmp_path, home, shared_memory=refused)
    messages: list[str] = []
    monkeypatch.setattr(
        session.journal, "emit", lambda _level, text, **_fields: messages.append(text)
    )
    (home / "refuse").touch()
    try:
        asyncio.run(session._open_shared_memory())
        assert mapped(session.attach_argv()) == []
        # A later client of the same persistent server may have one.
        assert mapped(session.server_argv())
    finally:
        session.journal.close()
    assert [("not allowed" in text) for text in messages] == [True] * refused
    eventually(lambda: remains(home) == [])


def test_an_ssh_session_never_shares_memory(tmp_path: Path) -> None:
    session = XpraSession(session_config(tmp_path))
    try:
        asyncio.run(session._open_shared_memory())
        assert session._pixels is None and mapped(session.server_argv()) == []
    finally:
        session.journal.close()


@pytest.mark.parametrize(
    ("argv", "environment", "expected"),
    [
        ((), {}, True),
        (("--no-shared-memory",), {}, False),
        ((), {"ELSEWINDOW_SHARED_MEMORY": "no"}, False),
        (("--shared-memory",), {"ELSEWINDOW_SHARED_MEMORY": "no"}, True),
    ],
)
def test_the_command_line_controls_shared_memory(
    argv: tuple[str, ...],
    environment: dict[str, str],
    expected: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_programs(tmp_path, monkeypatch)
    args, _explicit = cli.parse_arguments(
        cli.build_parser(), [*argv, "--lxc=box", "--", "xterm"], environment
    )
    assert XpraConfig.from_namespace(args).shared_memory is expected
