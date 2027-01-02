#!/usr/bin/env python3

# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Find out what ``docker exec`` offers to a session, on a real Docker.

It answers the questions that the design of ``--docker`` depends on: whether its
streams carry binary data, what a killed client leaves behind, and whether an account
with the same numbers on both sides can share memory without any mount. Every fact is
printed; only a container that does not work at all is an error.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import mmap
import os
import secrets
import subprocess
import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests.xpra_provision_acceptance import SYSTEMS, base_image

AREA = 256 * 1024 * 1024
F_GET_SEALS = 1034
F_SEAL_SHRINK = 0x2
TIMEOUT = 600
# Creates the sealed area as the account and names its descriptor.
HOLDER = """
import fcntl, mmap, os, sys
token, size = sys.argv[1].encode(), int(sys.argv[2])
area = os.memfd_create("elsewindow-pixels", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
os.posix_fallocate(area, 0, size)
fcntl.fcntl(area, 1033, 0x1 | 0x2 | 0x4)
view = mmap.mmap(area, size)
view[:len(token)] = token
print(area, flush=True)
sys.stdin.readline()
print(bytes(view[-len(token):]).decode(errors="replace"), flush=True)
sys.stdin.read()
"""


class Box:
    def __init__(self, runtime: str, system: str) -> None:
        self.runtime = runtime
        self.system = system
        self.name = f"elsewindow-facts-{secrets.token_hex(4)}"

    def say(self, fact: str, value: object) -> None:
        print(f"{self.runtime}/{self.system}: {fact}: {value}", flush=True)

    def tool(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            (self.runtime, *arguments),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=TIMEOUT,
            check=False,
        )

    def root(self, script: str) -> str:
        done = self.tool("exec", "--user=0", self.name, "sh", "-euc", script)
        if done.returncode:
            raise RuntimeError(f"{script}: {done.stderr[-2000:]}")
        return done.stdout.strip()

    def enter(self, user: str, *command: str) -> list[str]:
        return [
            *(self.runtime, "exec", "--interactive", f"--user={user}", self.name),
            *command,
        ]

    def create(self) -> None:
        podman = ("--userns=auto:size=4096",) if self.runtime == "podman" else ()
        done = self.tool(
            *("run", "--detach", "--init", "--rm", f"--name={self.name}", *podman),
            *("--entrypoint=sleep", base_image(SYSTEMS[self.system], self.system)),
            "infinity",
        )
        if done.returncode:
            raise RuntimeError(done.stderr[-2000:])
        if podman:
            self.root(
                "echo 'APT::Sandbox::User \"root\";' > /etc/apt/apt.conf.d/99-rootless"
            )
        self.root(
            "apt-get update >/dev/null && DEBIAN_FRONTEND=noninteractive apt-get "
            "install --yes --no-install-recommends python3 >/dev/null 2>&1"
        )


def streams(box: Box) -> None:
    """Binary data both ways, the end of the input, separate errors, the status."""
    data = bytes(range(256)) * 4096 * 64  # 64 MiB with every byte value
    start = time.monotonic()
    done = subprocess.run(
        box.enter("0", "sh", "-c", "cat; echo problem >&2; exit 7"),
        input=data,
        capture_output=True,
        timeout=TIMEOUT,
        check=False,
    )
    seconds = time.monotonic() - start
    same = hashlib.sha256(done.stdout).digest() == hashlib.sha256(data).digest()
    box.say("binary echo of 64 MiB is exact", same)
    box.say("echo speed, MiB/s", round(64 / seconds))
    box.say("separate stderr", done.stderr)
    box.say("exit status 7 arrives as", done.returncode)
    start = time.monotonic()
    with subprocess.Popen(
        box.enter("0", "cat"), stdin=subprocess.PIPE, stdout=subprocess.PIPE
    ) as process:
        assert process.stdin is not None and process.stdout is not None
        os.write(process.stdin.fileno(), b"x")
        os.read(process.stdout.fileno(), 1)
        box.say("start of a channel, ms", round((time.monotonic() - start) * 1000))
        start = time.monotonic()
        for _ in range(200):
            os.write(process.stdin.fileno(), b"x")
            os.read(process.stdout.fileno(), 1)
        box.say("round trip, ms", round((time.monotonic() - start) * 5, 3))
        process.stdin.close()


def alive(box: Box, marker: str) -> bool:
    script = (
        "import os\n"
        "for n in filter(str.isdigit, os.listdir('/proc')):\n"
        "    try: c = open(f'/proc/{n}/cmdline','rb').read()\n"
        "    except OSError: continue\n"
        f"    if int(n) != os.getpid() and b'{marker[:8]}' + b'{marker[8:]}' in c: print(n)\n"
    )
    done = box.tool("exec", "--user=0", box.name, "python3", "-c", script)
    return bool(done.stdout.strip())


def killed_client(box: Box) -> None:
    """What ends in the container when its client is killed."""
    for what, script in (
        ("a reader of its input", "cat >/dev/null"),
        ("a process that ignores its input", "sleep 300; true"),
    ):
        for how in ("SIGKILL", "SIGTERM"):
            marker = secrets.token_hex(12)
            with subprocess.Popen(
                box.enter("0", "sh", "-c", script, marker),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
            ) as process:
                deadline = time.monotonic() + 20
                while not alive(box, marker) and time.monotonic() < deadline:
                    time.sleep(0.1)
                started = alive(box, marker)
                # Only the client ends; this process still holds the other pipe ends.
                (process.kill if how == "SIGKILL" else process.terminate)()
                process.wait()
                start = time.monotonic()
                while alive(box, marker) and time.monotonic() - start < 10:
                    time.sleep(0.1)
                ended = not alive(box, marker)
                seconds = round(time.monotonic() - start, 1)
            box.say(
                f"client gets {how}, {what}",
                f"started={started} ended={ended} after {seconds} s",
            )


def find(token: str) -> list[int]:
    """Return the host's processes whose command line has the token."""
    found = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdecimal():
            continue
        try:
            command = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        # The client of the runtime has the token, too.
        if command.startswith(b"python3\0") and token.encode() in command:
            found.append(int(entry.name))
    return found


def share(box: Box, uid: int, gid: int, label: str) -> None:
    """Open the container's own memory from the host."""
    token = secrets.token_hex(16)
    with subprocess.Popen(
        box.enter(f"{uid}:{gid}", "python3", "-c", HOLDER, token, str(AREA)),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as process:
        assert process.stdin is not None and process.stdout is not None
        number = process.stdout.readline().strip()
        found = find(token)
        outcome = f"descriptor {number}, {len(found)} processes on the host"
        for item in found:
            for entry in ("cgroup", "attr/current"):
                with contextlib.suppress(OSError):
                    box.say(entry, Path(f"/proc/{item}/{entry}").read_text().strip())
        try:
            area = os.open(f"/proc/{found[0]}/fd/{number}", os.O_RDWR | os.O_CLOEXEC)
        except (OSError, IndexError) as error:
            box.say(f"memory, {label}", f"{outcome}; refused: {error}")
            process.stdin.close()
            return
        try:
            sealed = bool(fcntl.fcntl(area, F_GET_SEALS) & F_SEAL_SHRINK)
            size = os.fstat(area).st_size
            try:
                os.ftruncate(area, 4096)
                shortened = "possible"
            except OSError as error:
                shortened = f"refused ({error.strerror})"
            with mmap.mmap(area, size) as view:
                right = bytes(view[: len(token)]) == token.encode()
                view[-len(token) :] = token.encode()
                process.stdin.write("\n")
                process.stdin.flush()
                back = process.stdout.readline().strip() == token
                process.stdin.close()
                process.wait(20)
                after = bytes(view[: len(token)]) == token.encode()
            # As Xpra opens it again through the process that holds it here.
            os.close(os.open(f"/proc/{os.getpid()}/fd/{area}", os.O_RDWR))
        finally:
            os.close(area)
        box.say(
            f"memory, {label}",
            f"{outcome}; size ok={size == AREA}, sealed={sealed}, shortening "
            f"{shortened}, read={right}, written back={back}, outlives holder={after}",
        )


def account(box: Box) -> None:
    uid, gid = os.getuid(), os.getgid()
    box.root(
        f"groupadd --gid {gid} app && useradd --create-home --uid {uid} --gid {gid} app"
    )
    box.say("account with the host's numbers", box.root("id app"))
    share(box, uid, gid, "same UID and GID")
    share(box, uid, gid + 1, "same UID, other GID")
    share(box, uid + 1, gid, "other UID, same GID")


def ending(box: Box) -> None:
    with subprocess.Popen(
        box.enter("0", "cat"), stdin=subprocess.PIPE, stdout=subprocess.PIPE
    ) as process:
        assert process.stdin is not None and process.stdout is not None
        process.stdin.write(b"x")
        process.stdin.flush()
        process.stdout.read(1)
        start = time.monotonic()
        box.tool("stop", box.name)
        box.say("stop, seconds", round(time.monotonic() - start, 1))
        box.say("a channel of a stopped container ends with", process.wait(20))
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if box.tool("container", "inspect", box.name).returncode:
            break
        time.sleep(0.2)
    missing = box.tool("container", "inspect", box.name)
    box.say("removed by --rm", bool(missing.returncode))
    box.say("an absent container", missing.stderr.strip())


def shape(box: Box, name: str) -> str:
    fields = (
        "{{.Id}} status={{.State.Status}} pid={{.State.Pid}} "
        "started={{.State.StartedAt}} rm={{.HostConfig.AutoRemove}} "
        "init={{.HostConfig.Init}} restart={{.HostConfig.RestartPolicy.Name}} "
        "user={{.Config.User}} image={{.Config.Image}} entry={{.Config.Entrypoint}} "
        "command={{.Config.Cmd}} labels={{json .Config.Labels}} "
        "mounts={{json .Mounts}} tmpfs={{json .HostConfig.Tmpfs}}"
    )
    done = box.tool("container", "inspect", "--format", fields, name)
    return (done.stdout or done.stderr).strip()


def creation(box: Box) -> None:
    """How a container is created, compared, started and removed."""
    image = base_image(SYSTEMS[box.system], box.system)
    name = f"{box.name}-made"
    ours = ("create", "--rm", f"--name={name}", "--init", "--entrypoint=sleep")
    tail = ("--label=elsewindow.check=1", "--", image, "infinity")
    try:
        done = box.tool(
            *ours, "--memory=256m", "--tmpfs=/run", "--env=PYTHONHOME=/x", *tail
        )
        box.say("create with a separator", (done.returncode, done.stdout, done.stderr))
        box.say("created", shape(box, name))
        box.say("taken name", box.tool(*ours, *tail).stderr)
        box.say("removal before the start", box.tool("rm", name))
        # An option without its value takes the next word, which is our label.
        done = box.tool(*ours, "--volume", *tail)
        box.say("missing value", (done.returncode, done.stderr))
        box.say("with a missing value", shape(box, name))
        box.tool("rm", "--force", name)
        box.tool(*ours, *tail)
        done = box.tool("start", name)
        box.say("start", (done.returncode, done.stdout, done.stderr))
        box.say("started", shape(box, name))
        start = time.monotonic()
        done = box.tool("stop", "--time=10", name)
        box.say(
            "stop", (done.returncode, done.stderr, round(time.monotonic() - start, 1))
        )
        box.say("after the stop", shape(box, name))
        box.say("stop of an absent one", box.tool("stop", name).stderr)
        box.tool("create", f"--name={name}", "--entrypoint=true", "--", image)
        box.tool("start", name)
        time.sleep(1)
        box.say("ended at once", shape(box, name))
        box.say("exec in a stopped one", box.tool("exec", name, "true").stderr)
    finally:
        box.tool("rm", "--force", name)


LXD_IMAGES = {"debian-13": "images:debian/13", "ubuntu-26.04": "ubuntu:26.04"}


def lxd(box: Box) -> None:
    """The same questions for LXD, which starts a complete system."""
    image, name = LXD_IMAGES[box.system], box.name
    token = "--config=user.elsewindow.check=1"

    def query(path: str = "") -> dict[str, object]:
        done = box.tool("query", f"/1.0/instances/{name}{path}")
        return (
            dict(json.loads(done.stdout))
            if not done.returncode
            else {"error": done.stderr}
        )

    def timed(fact: str, *command: str) -> None:
        start = time.monotonic()
        done = box.tool(*command)
        seconds = round(time.monotonic() - start, 1)
        box.say(
            fact,
            (done.returncode, done.stdout[-600:], done.stderr[-600:], f"{seconds} s"),
        )

    def inside(fact: str, script: str) -> None:
        timed(fact, "exec", "--mode=non-interactive", name, "--", "sh", "-c", script)

    try:
        timed("absent", "query", f"/1.0/instances/{name}")
        timed(
            "init",
            "init",
            "--ephemeral",
            "--config=limits.memory=1GiB",
            token,
            "--",
            image,
            name,
        )
        box.say("created", query())
        box.say("state before the start", query("/state"))
        timed("taken name", "init", token, "--", image, name)
        timed("removal before the start", "delete", name)
        timed(
            "missing value",
            "init",
            "--ephemeral",
            "--profile",
            token,
            "--",
            image,
            name,
        )
        box.say("with a missing value", query())
        box.tool("delete", "--force", name)
        box.tool("init", "--ephemeral", token, "--", image, name)
        timed("start", "start", name)
        inside("accounts at once", "getent passwd | tail -n 3; ls /run/systemd/system")
        box.say(
            "pid",
            {key: query("/state").get(key) for key in ("pid", "started_at", "status")},
        )
        box.say(
            "keys",
            {key: query().get(key) for key in ("created_at", "last_used_at", "config")},
        )
        inside("system", "systemctl is-system-running --wait")
        inside("cloud-init", "command -v cloud-init && cloud-init status --wait")
        inside(
            "network",
            "systemctl is-active network-online.target; getent hosts deb.debian.org",
        )
        inside("accounts later", "getent passwd | tail -n 3")
        timed("exec environment", "exec", name, "--env", "A=b", "--", "env")
        timed("stop", "stop", "--timeout=30", name)
        box.say("after the stop", query())
        timed("stop of an absent one", "stop", name)
        box.tool("init", token, "--", image, name)
        timed("stop of a stopped one", "stop", name)
        timed("second start", "start", name)
        timed("forced stop", "stop", "--force", name)
        box.say("stopped", query("/state"))
    finally:
        box.tool("delete", "--force", name)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--runtime", choices=("docker", "podman", "lxc"), default="docker"
    )
    runtime = parser.parse_args().runtime
    about = Box(runtime, "host")
    commands: list[tuple[str, ...]] = [("version",)]
    if runtime == "docker":
        commands += [
            ("context", "inspect", "--format", "{{.Name}} {{.Endpoints.docker.Host}}"),
            ("info", "--format", "{{.OperatingSystem}} {{.SecurityOptions}}"),
        ]
    for command in commands:
        done = about.tool(*command)
        about.say(" ".join(command), (done.stdout + done.stderr).strip())
    about.say("account", f"{os.getuid()}:{os.getgid()}")
    steps: tuple[Callable[[Box], None], ...] = (
        streams,
        killed_client,
        account,
        creation,
        ending,
    )

    def examine(system: str) -> bool:
        box = Box(runtime, system)
        try:
            if runtime == "lxc":
                lxd(box)
                return True
            box.create()
            for step in steps:
                step(box)
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            box.say("FAILED", error)
            return False
        finally:
            if runtime != "lxc":
                box.tool("rm", "--force", box.name)
        return True

    with ThreadPoolExecutor() as pool:
        return int(not all(list(pool.map(examine, SYSTEMS))))


if __name__ == "__main__":
    raise SystemExit(main())
