#!/usr/bin/env python3

# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Run applications of bare local containers through the built Elsewindow.

The client is this machine itself, because Podman, Docker or LXD is a part of the tested
path. Each supported system gets one new container with nothing prepared but an
account. Elsewindow brings its Python, its libraries and Xpra, shows a real window
on a private display and has to leave nothing behind.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import secrets
import signal
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path
from shutil import which
from typing import Final

ROOT: Final = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from elsewindow import xpra_host
from tests.live_support.audio import (
    SoundServer,
    verify_connections,
    verify_playback,
)
from tests.live_support.host_screen import HostScreen
from tests.live_support.process import LiveFailure, run_process
from tests.xpra_provision_acceptance import SYSTEMS, base_image, drive, require
from tools.xpra_test_release import pinned_release_name

PODMAN: Final = "podman"
DOCKER: Final = "docker"
LXC: Final = "lxc"
ACCOUNT: Final = "app"
# Free in both images; Podman's container names it as its own user from the start.
ACCOUNT_ID: Final = "1001"
HOME: Final = f"/home/{ACCOUNT}"
RAN: Final = "/tmp/elsewindow-container-ran"
COLOUR: Final = (18, 171, 156)
LXD_IMAGES: Final = {
    "debian-13": "images:debian/13",
    "ubuntu-26.04": "ubuntu:26.04",
}
STEP_TIMEOUT: Final = 60.0
# A window of one colour, which a click closes.
WINDOW: Final = f"""
import gi
gi.require_version("Gtk", "3.0")
from gi.repository import GdkPixbuf, GLib, Gtk
pixels = GLib.Bytes.new(bytes({COLOUR!r}) * (400 * 300))
picture = GdkPixbuf.Pixbuf.new_from_bytes(
    pixels, GdkPixbuf.Colorspace.RGB, False, 8, 400, 300, 1200)
window, area = Gtk.Window(title="elsewindow-container"), Gtk.EventBox()
area.add(Gtk.Image.new_from_pixbuf(picture))
def clicked(*_event):
    with open("{RAN}", "w") as stream:
        stream.write("clicked")
    Gtk.main_quit()
area.connect("button-press-event", clicked)
window.add(area)
window.connect("destroy", Gtk.main_quit)
window.show_all()
Gtk.main()
"""
OTHER: Final = (96, 96, 18)
FINAL: Final = (171, 18, 96)
# A 4K window that changes completely and as often as it can, then keeps one picture.
LARGE: Final = f"""
import time
import gi
gi.require_version("Gtk", "3.0")
from gi.repository import GdkPixbuf, GLib, Gtk
width, height = 3840, 2160
def picture(colour):
    return GdkPixbuf.Pixbuf.new_from_bytes(GLib.Bytes.new(bytes(colour) * (width * height)),
        GdkPixbuf.Colorspace.RGB, False, 8, width, height, width * 3)
pictures = [picture({COLOUR!r}), picture({OTHER!r})]
last = picture({FINAL!r})
window, image = Gtk.Window(title="elsewindow-large"), Gtk.Image()
window.set_decorated(False)
window.add(image)
window.connect("destroy", Gtk.main_quit)
end = time.monotonic() + 10
count = 0
def draw():
    global count
    count += 1
    if time.monotonic() > end:
        image.set_from_pixbuf(last)
        with open("{RAN}", "w") as stream:
            stream.write(str(count))
        return False
    image.set_from_pixbuf(pictures[count % 2])
    return True
draw()
window.show_all()
GLib.timeout_add(20, draw)
Gtk.main()
"""
# What Xpra's client says once both peers have verified the area.
SHARED: Final = "enabled fast read mmap transfers"
# Every process of a session names Xpra or the application in its command line.
PROCESSES: Final = """
import os
for name in filter(str.isdigit, os.listdir("/proc")):
    try:
        with open(f"/proc/{name}/cmdline", "rb") as stream:
            command = stream.read().replace(b"\\0", b" ").decode(errors="replace")
    except OSError:
        continue
    if int(name) != os.getpid() and ("elsewindow" in command or "xpra" in command):
        print(name, command[:120])
"""


class Box:
    """One container of either runtime, with the same few operations."""

    def __init__(self, runtime: str, system: str) -> None:
        self.runtime = runtime
        self.system = system
        self.name = f"elsewindow-accept-{secrets.token_hex(4)}"
        # Docker shares memory only with an account that has this user's numbers.
        own = runtime == DOCKER
        self.uid = str(os.getuid()) if own else ACCOUNT_ID
        self.gid = str(os.getgid()) if own else ACCOUNT_ID
        self.image = f"localhost/{self.name}"

    def tool(self, *arguments: str, check: bool = True) -> str:
        completed = run_process([self.runtime, *arguments], capture_output=True)
        if check and completed.returncode:
            raise LiveFailure(
                f"{self.runtime} {arguments[0]} failed: "
                f"{completed.stderr.decode(errors='replace')[-2048:]}"
            )
        return completed.stdout.decode(errors="replace").strip()

    def create(self) -> None:
        if self.runtime != LXC:
            podman = (
                "--userns=auto:size=4096",
                "--systemd=false",
                # Podman would otherwise add an entry of its own for this number.
                "--passwd=false",
            )
            self.tool(
                *("run", "--detach", "--pull=missing", f"--name={self.name}"),
                *(podman if self.runtime == PODMAN else ()),
                "--init",
                f"--user={self.uid}",
                "--pids-limit=2048",
                "--memory=2g",
                base_image(SYSTEMS[self.system], self.system),
                "sleep",
                "infinity",
            )
            # APT's own account does not exist in the bounded user namespace.
            self.root(
                "echo 'APT::Sandbox::User \"root\";' > /etc/apt/apt.conf.d/99-rootless"
            )
        else:
            self.tool("launch", LXD_IMAGES[self.system], self.name)
            self.root("systemctl is-system-running --wait || true")
            wait(
                lambda: bool(
                    self.root("getent ahostsv4 deb.debian.org || true", check=False)
                ),
                "the network of the container",
            )
        self.root(
            f"groupadd --gid {self.gid} {ACCOUNT}; useradd --create-home "
            f"--shell /bin/bash --uid {self.uid} --gid {self.gid} {ACCOUNT}"
        )
        # As after mounting a socket of the host there: it belongs to root.
        self.root(f"mkdir -p /run/user/$(id -u {ACCOUNT})")

    def root(self, script: str, *, check: bool = True) -> str:
        return self.tool("exec", *self.as_root(), "sh", "-euc", script, check=check)

    def as_root(self) -> tuple[str, ...]:
        return (self.name, "--") if self.runtime == LXC else ("--user=0", self.name)

    async def _run_mux(
        self, remote_program: str, timeout: float = 60.0, data: bytes | None = None
    ) -> tuple[int, bytes, bytes]:
        """Run a program as the account, for the shared sound checks."""
        enter = (
            ("--interactive", f"--user={ACCOUNT}", self.name)
            if self.runtime != LXC
            else (
                self.name,
                *("--", "setpriv", f"--reuid={ACCOUNT}", f"--regid={ACCOUNT}"),
                *("--init-groups", "env", f"HOME={HOME}"),
            )
        )
        process = await asyncio.create_subprocess_exec(
            *(self.runtime, "exec", *enter, "sh", "-c", remote_program),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            output, errors = await asyncio.wait_for(
                process.communicate(data or b""), timeout
            )
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        return process.returncode or 0, output, errors

    def processes(self) -> str:
        return self.tool("exec", *self.as_root(), "python3", "-I", "-c", PROCESSES)

    def stop(self) -> None:
        # Podman can report an error of its own bookkeeping although it stopped.
        options = ("--time=2",) if self.runtime != LXC else ("--force",)
        self.tool("stop", *options, self.name, check=False)

    def remove(self) -> None:
        command = "delete" if self.runtime == LXC else "rm"
        self.tool(command, "--force", self.name, check=False)
        images = ("image", "delete") if self.runtime == LXC else ("rmi", "--force")
        self.tool(*images, self.image_name(), check=False)

    def image_name(self) -> str:
        """Return the image of this container, as the operator names it."""
        return self.name if self.runtime == LXC else self.image

    def publish(self) -> None:
        """Make an image with the account, the packages and Xpra of this container."""
        if self.runtime == LXC:
            self.tool(
                *("publish", self.name, f"--alias={self.name}", "--compression=none")
            )
        else:
            self.tool("commit", self.name, self.image)

    def status(self, name: str) -> str:
        """Return ``running``, ``stopped``, or nothing for an absent container."""
        if self.runtime == LXC:
            lines = self.tool("list", "--format=csv", "--columns=ns").splitlines()
            return dict(line.split(",")[:2] for line in lines).get(name, "").lower()
        shown = self.tool(
            *("container", "inspect", "--format", "{{.State.Status}}", name),
            check=False,
        )
        return shown if shown in {"", "running"} else "stopped"


def wait(ready: Callable[[], bool], what: str, timeout: float = STEP_TIMEOUT) -> None:
    deadline = time.monotonic() + timeout
    while not ready():
        require(time.monotonic() < deadline, f"timeout: {what}")
        time.sleep(0.2)


class Acceptance:
    """The operator's side: the standalone Elsewindow on a private display."""

    def __init__(
        self, box: Box, standalone: Path, screen: HostScreen, directory: Path
    ) -> None:
        self.box = box
        self.standalone = standalone.resolve()
        self.screen = screen
        self.directory = directory
        self.environment = {
            name: value
            for name, value in os.environ.items()
            if name != "WAYLAND_DISPLAY" and not name.startswith("ELSEWINDOW_")
        } | {"DISPLAY": screen.display}

    def say(self, message: str) -> None:
        print(
            f"container: {self.box.runtime}/{self.box.system}: {message}",
            file=sys.stderr,
            flush=True,
        )

    def command(
        self, *options: str, application: Sequence[str], name: str | None = None
    ) -> list[str]:
        return [
            str(self.standalone),
            f"--{self.box.runtime}={self.box.name if name is None else name}",
            f"--client-xpra-dir={self.directory}",
            *options,
            "--",
            *application,
        ]

    def run(
        self,
        *options: str,
        application: Sequence[str],
        answers: Sequence[bytes] = (),
        until: bytes | None = None,
    ) -> tuple[int, str]:
        """Run in a terminal of its own, where Elsewindow can ask."""
        return drive(
            [
                "setsid",
                "--ctty",
                "--wait",
                "env",
                f"DISPLAY={self.screen.display}",
                "--unset=WAYLAND_DISPLAY",
                *self.command(*options, application=application),
            ],
            answers,
            until=until,
        )

    def refused(self, *options: str, name: str | None = None) -> str:
        completed = run_process(
            self.command(*options, application=("true",), name=name),
            capture_output=True,
            env=self.environment,
            start_new_session=True,
        )
        output = str(completed.stderr.decode(errors="replace"))
        require(completed.returncode == 1, f"the start was not refused:\n{output}")
        return output

    def background(
        self,
        log: Path,
        *application: str,
        options: Sequence[str] = (),
        environment: Mapping[str, str] | None = None,
        name: str | None = None,
    ) -> subprocess.Popen[bytes]:
        with log.open("wb") as stream:
            return subprocess.Popen(
                self.command(
                    f"--user={ACCOUNT}",
                    "--log-level=info",
                    *options,
                    application=application,
                    name=name,
                ),
                stdin=subprocess.DEVNULL,
                stdout=stream,
                stderr=stream,
                env=self.environment | dict(environment or {}),
                start_new_session=True,
            )

    def window(
        self, log: Path, *options: str, name: str | None = None
    ) -> subprocess.Popen[bytes]:
        """Start the window and return once its pixels are on the screen."""
        process = self.background(
            log, "python3", "-c", WINDOW, options=options, name=name
        )
        try:
            wait(
                lambda: (
                    process.poll() is not None or self.screen.find(COLOUR) is not None
                ),
                "the window did not appear",
            )
            require(process.poll() is None, "the session ended without a window")
        except LiveFailure as error:
            kill(process)
            raise LiveFailure(f"{error}:\n{tail(log)}") from error
        return process

    def nothing_left(self) -> None:
        deadline = time.monotonic() + STEP_TIMEOUT
        while left := self.box.processes():
            require(time.monotonic() < deadline, f"processes remained:\n{left}")
            time.sleep(0.5)
        wait(lambda: not self.shared(), f"shared memory remained: {self.shared()}")

    def shared(self) -> list[str]:
        """Return every trace of shared memory outside open files."""
        found = self.box.root(
            "ls -d /run/elsewindow/shared-* /run/elsewindow/*/elsewindow-pixels-* "
            "/run/user/*/elsewindow-pixels-* 2>/dev/null || true"
        ).split()
        if self.box.runtime == LXC:
            devices = self.box.tool("config", "device", "list", self.box.name)
            found += [name for name in devices.split() if "elsewindow-" in name]
        return found

    @staticmethod
    def xpra_client(process: subprocess.Popen[bytes]) -> list[int]:
        """Return the attached Xpra, which is a child of this Elsewindow."""
        found = []
        for path in Path("/proc").glob("[0-9]*"):
            try:
                command = (path / "cmdline").read_bytes()
                parent = (path / "stat").read_text().rpartition(")")[2].split()[1]
            except OSError:
                continue
            # Xpra rewrites its command line with spaces.
            words = command.replace(b"\0", b" ").split(b" ")
            if b"attach" in words and int(parent) == process.pid:
                found.append(int(path.name))
        return found

    def last_picture(self) -> bool:
        """Whether the last picture is there and nothing of the earlier ones."""
        seen = self.screen.colours()
        return FINAL in seen and not {COLOUR, OTHER} & set(seen)

    def large_window(
        self, log: Path, *, stall: bool, shared: bool, debug: bool = False
    ) -> bool:
        """Show quick changes of a 4K window; return whether the last one arrived."""
        self.box.root(f"rm -f {RAN}")
        options = (
            *(() if shared else ("--no-shared-memory",)),
            *(("--log-level=debug",) if debug else ()),
        )
        process = self.background(log, "python3", "-c", LARGE, options=options)
        clients: list[int] = []
        try:
            wait(
                lambda: (
                    process.poll() is not None or self.screen.find(COLOUR) is not None
                ),
                "the large window did not appear",
            )
            clients = self.xpra_client(process)
            require(bool(clients), "the attached Xpra was not found")
            # Lost updates, second by second.
            full = []
            started = time.monotonic()
            stopped = False
            while not (drawn := self.box.root(f"cat {RAN}", check=False)):
                elapsed = time.monotonic() - started
                require(elapsed < STEP_TIMEOUT, "the updates did not end")
                if stall and not stopped and elapsed > 6:
                    # Until after the last change, which nothing would repair.
                    stopped = True
                    for client in clients:
                        os.kill(client, signal.SIGSTOP)
                time.sleep(1)
                full.append(read(log).count("mmap area is full"))
            if stall:
                require(stopped, "the updates ended too early")
                time.sleep(1)
                for client in clients:
                    os.kill(client, signal.SIGCONT)
            started = time.monotonic()
            resumed = log.stat().st_size
            try:
                wait(self.last_picture, "incomplete", 40)
                complete = True
            except LiveFailure:
                complete = False
            elapsed = time.monotonic() - started
            full.append(read(log).count("mmap area is full"))
            require((SHARED in read(log)) is shared, "the wrong way of the pixels")
            warnings = Counter(
                re.sub(r"[0-9]+", "N", line.partition("] ")[2])
                for line in read(log).splitlines()
                if "elsewindow-xpra-" in line and re.search("Warning|Error", line)
            )
            if debug and not complete:
                with log.open("rb") as stream:
                    stream.seek(resumed)
                    evidence(stream.read().decode(errors="replace"))
            self.say(
                f"4K window, {'shared memory' if shared else 'pipes'}, "
                f"{'stalled' if stall else 'running'} client: {drawn} pictures, lost "
                f"updates by second {full}, last picture "
                f"{'complete' if complete else 'INCOMPLETE'} after {elapsed:.1f} s: "
                f"{self.screen.colours()}; {warnings.most_common(12)}"
            )
        except LiveFailure as error:
            raise LiveFailure(f"{error}:\n{tail(log)}") from error
        finally:
            kill(process)
            for client in clients:  # a stopped one could not notice that
                with suppress(ProcessLookupError):
                    os.kill(client, signal.SIGCONT)
        self.nothing_left()
        return complete

    def shared_memory(self, log: Path) -> list[str]:
        self.say("a 4K window shows its last picture, also after its client stalled")
        problems = []
        for shared, stall in ((True, False), (True, True), (False, True)):
            if self.large_window(log, stall=stall, shared=shared):
                continue
            problems.append(
                f"the last picture is incomplete (shared={shared}, stalled={stall})"
            )
            # Again with every message of Xpra, until one run shows the reason.
            any(
                not self.large_window(log, stall=stall, shared=shared, debug=True)
                for _attempt in range(3)
            )

        self.say("a session works without shared memory")
        kill(self.window(log, "--no-shared-memory"))
        require(
            SHARED not in read(log),
            "the option did not disable shared memory",
        )
        self.nothing_left()

        if self.box.runtime == LXC:
            self.say("the device of a lost session is removed, and no other")
            lost = f"elsewindow-{'0' * 32}"
            for name, source in (
                (lost, "/nonexistent/elsewindow-shared-lost/pixels"),
                ("other", "/etc/hostname"),
            ):
                self.box.tool(
                    *("config", "device", "add", self.box.name, name, "disk"),
                    *(f"source={source}", f"path=/mnt/{name}", "required=false"),
                )
            kill(self.window(log))
            self.nothing_left()
            devices = self.box.tool("config", "device", "list", self.box.name).split()
            require("other" in devices, f"a foreign device was removed: {devices}")
            self.box.tool("config", "device", "remove", self.box.name, "other")
        return problems

    def accept(self) -> None:
        user = f"--user={ACCOUNT}"
        upgrade = f"--xpra-upgrade={pinned_release_name()}"
        log = self.directory / "session.log"

        self.say("another container and another account are refused")
        output = self.refused(user, name="elsewindow-accept-absent")
        require("container_unavailable" in output, output)
        output = self.refused("--user=nobody-here")
        require("container_account_missing" in output, output)
        output = self.refused("--user=root")
        require("container_account_required" in output and "--user" in output, output)

        self.say("the first start brings everything a bare container lacks")
        python = self.box.root("command -v python3 || true")
        if not python:
            output = self.refused(user)
            require("has no python3" in output, output)
        script = f'echo "$(id -un) $HOME $XDG_RUNTIME_DIR" > {RAN}'
        status, output = self.run(
            user,
            upgrade,
            application=("/bin/sh", "-c", script),
            answers=(b"y",) if python else (b"y", b"y"),
        )
        require(status == 0, f"the first session failed ({status}):\n{output[-6000:]}")
        uid = self.box.root(f"id -u {ACCOUNT}")
        require(
            self.box.root(f"cat {RAN}") == f"{ACCOUNT} {HOME} /run/elsewindow/{uid}",
            "the application ran in another environment",
        )
        self.nothing_left()
        self.box.root(f"chmod 0755 /run/elsewindow/{uid}")

        self.say("a window appears and takes a click")
        self.box.root(f"rm -f {RAN}")
        process = self.window(log)
        require(SHARED in read(log), f"the pixels used no shared memory:\n{tail(log)}")
        spot = self.screen.find(COLOUR)
        assert spot is not None
        self.screen.click(*spot)
        try:
            status = process.wait(STEP_TIMEOUT)
        except subprocess.TimeoutExpired:
            kill(process)
            raise LiveFailure(f"the click had no effect:\n{tail(log)}") from None
        require(status == 0, f"the window session failed ({status}):\n{tail(log)}")
        require(self.box.root(f"cat {RAN}") == "clicked", "the click got lost")
        self.nothing_left()
        require(
            self.box.root(f"stat --format=%a /run/elsewindow/{uid}") == "700",
            "the runtime directory did not become private again",
        )

        problems = self.shared_memory(log)

        self.say("an application that gives up at once is explained")
        # The container names its own account, or root, which means this account.
        _status, output = self.run(application=("/bin/sh", "-c", "exit 3"))
        require("has a Wayland display and no X11" in output, output[-6000:])

        self.persistence(user)
        asyncio.run(self.sound(log, persistent=False))
        if self.box.runtime == LXC:
            # Its containers have a user manager, and their linger is enabled by now.
            asyncio.run(self.sound(log, persistent=True))

        self.say("a killed client leaves nothing in the container")
        kill(self.window(log))
        self.nothing_left()

        self.say("the session ends with its container")
        process = self.window(log)
        self.box.stop()
        try:
            status = process.wait(STEP_TIMEOUT)
        except subprocess.TimeoutExpired:
            kill(process)
            raise LiveFailure(f"the client did not notice:\n{tail(log)}") from None
        require(
            status == 1 and "stopped or closed the session" in tail(log),
            f"the lost container was not reported ({status}):\n{tail(log)}",
        )
        self.lifecycle(log)
        # Last, so that the other results are known too.
        require(not problems, "; ".join(problems))

    def lifecycle(self, log: Path) -> None:
        """Show a window of a stopped container, and of one that did not exist."""
        box = self.box
        self.say("a stopped container is started, and stopped after a killed client")
        require(box.status(box.name) == "stopped", "the container still runs")
        kill(self.window(log))
        wait(lambda: box.status(box.name) == "stopped", "the stop of the container")

        self.say("a prepared image shows its window without a question and disappears")
        box.publish()
        name = f"{box.name}-new"
        process = self.window(log, f"--image={box.image_name()}", "--rm", name=name)
        try:
            require(SHARED in read(log), f"no shared memory:\n{tail(log)}")
            require(box.status(name) == "running", "the new container does not run")
            process.terminate()
            process.wait(STEP_TIMEOUT)
            require(not box.status(name), f"the container stayed:\n{tail(log)}")
        finally:
            kill(process)

    async def sound(self, log: Path, *, persistent: bool) -> None:
        """Hear exactly what an application plays, also after a lost client."""
        self.box.root(
            "DEBIAN_FRONTEND=noninteractive apt-get install --yes "
            "--no-install-recommends pulseaudio-utils"
        )
        application = (
            "/bin/sh",
            "-c",
            f'echo "$PULSE_SERVER $PULSE_CLIENTCONFIG $$" > {RAN}; exec sleep 3600',
        )
        self.say("sound arrives unchanged" + persistent * ", also after a lost client")
        seen = []
        for attempt in range(1 + persistent):
            async with SoundServer("pulseaudio") as server:
                if not attempt:
                    self.box.root(f"rm -f {RAN}")
                process = self.background(
                    log,
                    *application,
                    options=("--audio", *(("--persistent",) if persistent else ())),
                    environment={"PULSE_SERVER": f"unix:{server.socket}"},
                )
                try:
                    wait(
                        lambda process=process: (
                            process.poll() is not None
                            or "Xpra client attached" in log.read_text(errors="replace")
                            and bool(self.box.root(f"cat {RAN}", check=False))
                        ),
                        "the application with sound",
                    )
                    place, config, pid = self.box.root(f"cat {RAN}").split()
                    seen.append((place, config, pid))
                    sound = {"PULSE_SERVER": place, "PULSE_CLIENTCONFIG": config}
                    await verify_playback(self.box, server, sound)
                    await verify_connections(self.box, sound)
                    if persistent and not attempt:
                        kill(process)
                        socket = place.removeprefix("unix:")
                        self.box.root(
                            f"for i in $(seq 50); do test -e {socket} || exit 0; "
                            "sleep 0.2; done; exit 1"
                        )
                        continue
                    self.box.root(f"kill {pid}")
                    status = process.wait(STEP_TIMEOUT)
                    require(status == 0, f"the session failed ({status})")
                except (LiveFailure, RuntimeError, ValueError, OSError) as error:
                    raise LiveFailure(f"{error}:\n{tail(log)}") from error
                finally:
                    kill(process)
        require(len(set(seen)) == 1, f"the application or its socket changed: {seen}")
        self.nothing_left()
        config = seen[0][1]
        require(
            not self.box.root(f"ls -d $(dirname {config}) 2>/dev/null || true"),
            "the sound directory remained",
        )

    def persistence(self, user: str) -> None:
        application = ("/bin/sh", "-c", f"echo $$ > {RAN}; exec sleep 3600")
        options = (user, "--persistent", "--log-level=info")
        if self.box.runtime != LXC:
            self.say("without a user manager a persistent session becomes ordinary")
            _status, output = self.run(
                *options, application=application, until=b"Xpra client attached"
            )
            require("Persistence disabled" in output, output[-6000:])
            self.nothing_left()
            return
        self.say("a persistent application survives its client")
        seen = []
        for answers in ((b"y",), ()):
            _status, output = self.run(
                *options,
                application=application,
                answers=answers,
                until=b"Xpra client attached",
            )
            require("Persistence disabled" not in output, output[-6000:])
            wait(
                lambda: bool(self.box.root(f"cat {RAN}", check=False)),
                "the persistent application",
            )
            seen.append(self.box.root(f"cat {RAN}"))
        require(seen[0] == seen[1], f"the application started again: {seen}")
        self.box.root(f"kill {seen[0]}")
        self.nothing_left()


def kill(process: subprocess.Popen[bytes]) -> None:
    """Kill only Elsewindow itself, as a crash would."""
    if process.poll() is None:
        process.send_signal(signal.SIGKILL)
        process.wait()


def read(log: Path) -> str:
    return log.read_text(encoding="utf-8", errors="replace")


def evidence(text: str) -> None:
    """Print what both Xpra said about updates, from the start and the end."""
    lines = [
        re.sub(r"\[session=[0-9a-f]+\] ", "", line)[:300]
        for line in text.splitlines()
        if re.search(
            "elsewindow-xpra-.*(delayed|backlog| ack|mmap|damage|draw|paint|"
            "Warning|Error|cancel|suspend)",
            line,
        )
    ]
    shown = lines if len(lines) <= 400 else [*lines[:250], "...", *lines[-150:]]
    print("container: evidence:\n" + "\n".join(shown), file=sys.stderr, flush=True)


def tail(log: Path) -> str:
    text = read(log)
    return re.sub(r"[A-Za-z0-9+/=]{200,}", "<payload>", text)[-6000:]


def accept(runtime: str, system: str, standalone: Path) -> None:
    box = Box(runtime, system)
    # Below the home directory: a snap of LXD has a /tmp of its own.
    cache = Path.home() / ".cache"
    cache.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="elsewindow-", dir=cache) as directory:
        try:
            box.create()
            with HostScreen() as screen:
                Acceptance(box, standalone, screen, Path(directory)).accept()
        except (LiveFailure, OSError, subprocess.SubprocessError) as error:
            raise LiveFailure(f"{runtime}/{system}: {error}") from error
        finally:
            box.remove()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", choices=(PODMAN, DOCKER, LXC), required=True)
    parser.add_argument("--standalone", type=Path, required=True)
    arguments = parser.parse_args()
    state = xpra_host.state("client", "~/.local/bin")
    lacking = [*state["missing"], *state["optional"]]
    lacking += [name for name in ("Xvfb", "pulseaudio", "pacat") if not which(name)]
    if arguments.runtime == PODMAN and not which("catatonit"):
        lacking.append("catatonit")  # for the first process of a new container
    if lacking:
        print(
            "container: this machine is the client and lacks: " + " ".join(lacking),
            file=sys.stderr,
        )
        return 2
    failures = []
    with ThreadPoolExecutor(max_workers=len(SYSTEMS)) as executor:
        runs = [
            executor.submit(accept, arguments.runtime, system, arguments.standalone)
            for system in SYSTEMS
        ]
        for run in runs:
            try:
                run.result()
            except LiveFailure as error:
                failures.append(str(error))
    for failure in failures:
        print(f"container: failed: {failure}", file=sys.stderr)
    if not failures:
        print(f"container: {arguments.runtime}: every step passed", file=sys.stderr)
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
