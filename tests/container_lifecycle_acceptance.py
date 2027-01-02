#!/usr/bin/env python3

# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Create, start, stop and remove real containers, without Xpra and without a screen.

It drives the production container code on the runtime of this machine, once on each
supported system. ``container_acceptance.py`` shows the same with real windows.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Coroutine
from contextlib import suppress
from pathlib import Path
from typing import Any, Final, Self

ROOT: Final = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ssh_wrapper.errors import SSHError

from elsewindow import container
from elsewindow.container import DOCKER, LXC, PODMAN, ContainerMaster, ContainerSpec
from elsewindow.container_guard import MARK
from elsewindow.container_options import create_argv, new_marks, random_name
from tests.live_support.process import LiveFailure
from tests.xpra_provision_acceptance import SYSTEMS, base_image, require

LXD_IMAGES: Final = {
    "debian-13": "images:debian/13",
    "ubuntu-26.04": "ubuntu:26.04",
}
TIMEOUT: Final = 120.0
# Rootless containers get a bounded range of user numbers here.
PODMAN_OPTIONS: Final = ("--userns=auto:size=4096",)
# An image that nothing else uses, so that its download can be interrupted.
UNUSED_IMAGE: Final = "images:debian/13/cloud"
# The operator refuses to create only this account.
REFUSED: Final = "somebody"
# A program that is killed once its session has come up.
KILLED: Final = """
import asyncio, json, os, signal, sys
from elsewindow import container
from elsewindow.container import ContainerMaster, ContainerSpec
async def yes(_prompt):
    return True
container.confirm = yes
spec = json.loads(sys.argv[1])
spec["options"] = tuple(spec.get("options", ()))
async def run():
    master = ContainerMaster(ContainerSpec(**spec), connect_timeout=60)
    await master.start()
    master.application_started()
    print("ready", flush=True)
    os.kill(os.getpid(), signal.SIGKILL)
asyncio.run(run())
"""


class Place:
    """One runtime with one image, and every container that this test made there."""

    def __init__(self, runtime: str, system: str) -> None:
        self.runtime = runtime
        self.system = system
        self.names: list[str] = []
        self.options = PODMAN_OPTIONS if runtime == PODMAN else ()
        self.image = (
            LXD_IMAGES[system]
            if runtime == LXC
            else base_image(SYSTEMS[system], system)
        )

    def say(self, message: str) -> None:
        print(f"lifecycle: {self.runtime}/{self.system}: {message}", flush=True)

    def name(self) -> str:
        self.names.append(random_name())
        return self.names[-1]

    def tool(self, *arguments: str, check: bool = True) -> str:
        done = subprocess.run(
            (self.runtime, *arguments),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=TIMEOUT * 3,
            check=False,
        )
        if check and done.returncode:
            raise LiveFailure(f"{arguments}: {done.stderr[-2000:]}")
        return done.stdout.strip()

    def status(self, name: str) -> str:
        """Return ``running``, ``stopped``, or nothing for an absent container."""
        if self.runtime == LXC:
            lines = self.tool("list", "--format=csv", "--columns=ns").splitlines()
            states = dict(line.split(",")[:2] for line in lines)
            return states.get(name, "").lower()
        shown = self.tool(
            *("container", "inspect", "--format", "{{.State.Status}}", name),
            check=False,
        )
        return shown if shown in {"", "running"} else "stopped"

    def start(self, name: str) -> None:
        self.tool("start", name)

    def stop(self, name: str) -> None:
        self.tool("stop", name)

    def root(self, name: str, script: str) -> str:
        enter = (name, "--") if self.runtime == LXC else ("--user=0", name)
        return self.tool("exec", *enter, "sh", "-euc", script)

    def remove_all(self) -> None:
        command = ("delete", "--force") if self.runtime == LXC else ("rm", "--force")
        for name in self.names:
            self.tool(*command, name, check=False)


def wait(ready: Callable[[], bool], what: str) -> None:
    deadline = time.monotonic() + TIMEOUT
    while not ready():
        require(time.monotonic() < deadline, f"timeout: {what}")
        time.sleep(0.3)


class Session:
    """What a session does with its container, and what it says about that."""

    def __init__(
        self,
        place: Place,
        name: str | None,
        *,
        create: bool = False,
        remove: bool = False,
        options: tuple[str, ...] = (),
        user: str | None = None,
        persistent: bool = False,
    ) -> None:
        self.said: list[str] = []
        self.warned: list[str] = []
        self.master = ContainerMaster(
            ContainerSpec(
                place.runtime,
                name,
                user,
                image=place.image if create else None,
                remove=remove,
                options=(*place.options, *options) if create else (),
            ),
            connect_timeout=60,
            persistent=persistent,
            say=self.said.append,
            warn=self.warned.append,
        )

    async def __aenter__(self) -> Self:
        try:
            await self.master.start()
        except BaseException:
            await self.master.close()
            raise
        return self

    async def __aexit__(self, *_error: object) -> None:
        await self.master.close()
        require(not self.warned, f"the end was not clean: {self.warned}")

    def ended(self, word: str) -> None:
        require(self.said[-1].startswith(word), f"no '{word}': {self.said}")

    async def run(self, program: str) -> str:
        """Run a program as the account."""
        status, stdout, stderr = await self.master._tool(
            *self.master.command_argv(program)
        )
        require(status == 0, f"{program}: {stderr.decode(errors='replace')}")
        return stdout.decode().strip()


async def refused(session: Session, code: str) -> str:
    try:
        async with session:
            pass
    except SSHError as error:
        require(error.code == code, f"{error.code}: {error.message}")
        return str(error.message)
    raise LiveFailure(f"a session that must end with {code} started")


async def new_containers(place: Place) -> None:
    place.say("a temporary container gets its options and an account, and disappears")
    lxc = place.runtime == LXC
    options = (
        ("--config=limits.memory=1GiB", "--config=environment.FACT=from creation")
        if lxc
        else ("--memory=1g", "--env=FACT=from creation")
    )
    name = place.name()
    session = Session(place, name, create=True, remove=True, options=options)
    async with session:
        account = session.master.account
        require(account is not None and account.name == "app", f"{account}")
        seen = await session.run('id -un; echo "$FACT"; cat /sys/fs/cgroup/memory.max')
        require(seen.split("\n") == ["app", "from creation", str(1 << 30)], seen)
        numbers = await session.run("id -u; id -g")
        own = f"{os.getuid()}\n{os.getgid()}"
        require(place.runtime != DOCKER or numbers == own, f"other numbers: {numbers}")
        await session.master.require_application("sleep", {})
        try:
            await session.master.require_application("no-such-program", {})
        except SSHError as error:
            require(error.code == "application_missing", error.code)
        else:
            raise LiveFailure("a missing application was not noticed")
        session.master.application_started()
    require(not place.status(name), "a temporary container stayed")
    session.ended("removed")

    place.say("a container without a name stays stopped and can start again")
    names = []
    for _attempt in range(2):
        session = Session(place, None, create=True)
        async with session:
            place.names.append(session.master.name)
            names.append(session.master.name)
            await session.run('echo data > "$HOME/data"')
            session.master.application_started()
        require(place.status(names[-1]) == "stopped", "it did not stop")
        require(names[-1] in session.said[-1], f"it was not named: {session.said}")
        session.ended("stopped")
    require(names[0] != names[1], "two starts shared one container")
    session = Session(place, names[0])
    async with session:
        require(await session.run('cat "$HOME/data"') == "data", "its data are lost")
    require(place.status(names[0]) == "stopped", "it did not stop again")

    place.say("a taken name is refused")
    for remove in (False, True):
        await refused(
            Session(place, names[0], create=True, remove=remove), "container_exists"
        )
    require(place.status(names[0]) == "stopped", "the refused container changed")

    place.say("a start without an application leaves nothing")
    name = place.name()
    async with Session(place, name, create=True):
        require(place.status(name) == "running", "it does not run")
    require(not place.status(name), "an unused container stayed")


async def wrong_options(place: Place) -> None:
    place.say("an option without its value or with a wrong place creates nothing")
    lxc = place.runtime == LXC
    for option in ("--profile",) if lxc else ("--volume", "--volume=/etc:/run:ro"):
        name = place.name()
        await refused(
            Session(place, name, create=True, options=(option,)),
            "container_create_failed",
        )
        require(not place.status(name), f"{option} left a container")


async def existing_container(place: Place) -> None:
    name = place.name()
    plain = (
        ("init", place.image, name)
        if place.runtime == LXC
        else (
            "create",
            *place.options,
            "--init",
            f"--name={name}",
            place.image,
            "sleep",
            "infinity",
        )
    )
    place.tool(*plain)

    place.say("a refused account changes nothing")
    await refused(Session(place, name, user=REFUSED), "container_account_missing")
    require(place.status(name) == "stopped", "a refused session left it running")
    place.start(name)
    place.root(name, f"! getent passwd {REFUSED}; ! test -e /run/elsewindow")

    place.say("a container that ran before stays untouched")
    async with Session(place, name):
        pass
    require(place.status(name) == "running", "a foreign container was stopped")
    async with Session(place, name, persistent=True):
        pass
    place.stop(name)
    await refused(
        Session(place, name, persistent=True), "container_persistence_refused"
    )

    place.say("the container stops after its last session")
    first, second = Session(place, name), Session(place, name)
    async with Together(first, second):
        require(place.status(name) == "running", "it stopped under a session")
    wait(lambda: place.status(name) == "stopped", "the stop after the last session")


async def killed_sessions(place: Place) -> None:
    place.say("a killed Elsewindow leaves its container as it was")
    lxc = place.runtime == LXC
    existing = place.name()
    plain = (
        ("init", place.image, existing)
        if lxc
        else (
            "create",
            *place.options,
            "--init",
            f"--name={existing}",
            place.image,
            "sleep",
            "99999",
        )
    )
    place.tool(*plain)
    temporary = place.name()
    for spec, left in (
        ({"name": existing}, "stopped"),
        (
            {
                "name": temporary,
                "image": place.image,
                "remove": True,
                "options": place.options,
            },
            "",
        ),
    ):
        # A killed program leaves its private directory behind.
        directory = tempfile.mkdtemp(prefix="elsewindow-lifecycle-")
        # Podman enters it with the numbers of the container's users.
        Path(directory).chmod(0o755)
        done = await asyncio.to_thread(
            subprocess.run,
            (
                sys.executable,
                "-c",
                KILLED,
                json.dumps({"runtime": place.runtime} | spec),
            ),
            cwd=ROOT,
            env=os.environ | {"TMPDIR": directory},
            stdout=subprocess.PIPE,
            start_new_session=True,
            timeout=TIMEOUT * 3,
            check=False,
        )
        shutil.rmtree(directory)
        require(
            done.returncode == -signal.SIGKILL and done.stdout == b"ready\n",
            f"the session did not come up: {done}",
        )
        name = str(spec["name"])
        wait(lambda name=name, left=left: place.status(name) == left, f"{spec}: {left}")


async def interrupted_download(place: Place) -> None:
    """LXD's server downloads by itself, also after its client has ended."""
    place.say("a download that is interrupted creates nothing later")
    name = place.name()
    spec = {"runtime": LXC, "name": name, "image": UNUSED_IMAGE}
    with tempfile.TemporaryDirectory(prefix="elsewindow-lifecycle-") as directory:
        process = await asyncio.create_subprocess_exec(
            *(sys.executable, "-c", KILLED, json.dumps(spec)),
            cwd=ROOT,
            env=os.environ | {"TMPDIR": directory},
            stdout=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )
        # LXD downloads the image within this operation. Others may run at any time.
        wait(
            lambda: (
                "Creating instance" in place.tool("operation", "list", "--format=csv")
            ),
            "the creation that downloads the image",
        )
        early = process.returncode is None and not place.status(name)
        process.kill()
        await process.wait()
    require(early, "the image was there already, so nothing was interrupted")
    await asyncio.sleep(45)
    require(not place.status(name), "the container appeared after the interruption")


async def leftovers(place: Place) -> None:
    place.say("the next creation removes what a crash of the machine left")
    left = place.name()
    marks = new_marks(left, os.getuid(), temporary=True)
    command = create_argv(
        place.runtime, place.runtime, place.image, place.options, marks
    )
    place.tool(*command[1:])
    await refused(Session(place, left), "container_unavailable")
    require(place.status(left) == "stopped", "a temporary container was touched")
    name = place.name()
    async with Session(place, name, create=True, remove=True):
        pass
    require(not place.status(left), f"the container marked with {MARK} stayed")


class Together:
    """Two sessions, of which the one that started the container ends first."""

    def __init__(self, owner: Session, guest: Session) -> None:
        self.owner = owner
        self.guest = guest

    async def __aenter__(self) -> None:
        await self.owner.__aenter__()
        try:
            await self.guest.__aenter__()
        finally:
            await self.owner.__aexit__()

    async def __aexit__(self, *_error: object) -> None:
        await self.guest.__aexit__()


async def accept(place: Place) -> None:
    # Independent of each other, but one after another: LXD's first starts are heavy.
    for step in (
        new_containers,
        wrong_options,
        existing_container,
        killed_sessions,
    ):
        started = time.monotonic()
        await step(place)
        place.say(f"{step.__name__}: {time.monotonic() - started:.0f} s")


def run(place: Place, steps: Callable[[Place], Coroutine[Any, Any, None]]) -> None:
    try:
        asyncio.run(steps(place))
    except (LiveFailure, SSHError, OSError, subprocess.SubprocessError) as error:
        raise LiveFailure(f"{place.runtime}/{place.system}: {error}") from error
    finally:
        place.remove_all()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", choices=(PODMAN, DOCKER, LXC), required=True)
    runtime = parser.parse_args().runtime

    async def confirm(prompt: str) -> bool:
        return REFUSED not in prompt

    container.confirm = confirm
    with suppress(KeyError):
        del os.environ["FACT"]
    failures = []
    steps = [(system, accept) for system in SYSTEMS]
    if runtime == LXC:
        steps.append(("debian-13", interrupted_download))
    # Last: any creation of the same user removes what this step leaves on purpose.
    steps += [(system, leftovers) for system in SYSTEMS]
    # One after another: they share the runtime, so a heavy step of one would hold up
    # another at a different place each time.
    for system, step in steps:
        try:
            run(Place(runtime, system), step)
        except LiveFailure as error:
            failures.append(str(error))
    for failure in failures:
        print(f"lifecycle: failed: {failure}", file=sys.stderr)
    if not failures:
        print(f"lifecycle: {runtime}: every step passed")
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
