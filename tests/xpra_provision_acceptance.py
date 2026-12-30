#!/usr/bin/env python3

# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Let Elsewindow provide everything on two fresh hosts, in both directions.

One Debian and one Ubuntu container start with neither Xpra nor its libraries.
The built standalone Elsewindow then runs in a pseudoterminal, as an operator
runs it, and uses the real sudo, APT, SSH and downloads.
"""

from __future__ import annotations

import argparse
import errno
import ipaddress
import os
import pty
import re
import secrets
import selectors
import socket
import subprocess
import sys
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath
from typing import Final

ROOT: Final = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from elsewindow import xpra_host, xpra_release
from tests.live_support.process import (
    OWNER_LABEL,
    RUN_LABEL,
    LiveFailure,
    LiveResources,
    checked,
    podman_exec,
    run_process,
)
from tests.live_support.topology import unique_name, wait_for_sshd
from tools import container_payload
from tools.build_standalone import standalone_architecture
from tools.xpra_test_release import pinned_release_name

CONTAINERFILE: Final = ROOT / "containers/provision-host/Containerfile"
# The live images own the digest-pinned bases.
SYSTEMS: Final = {
    "debian-13": ROOT / "containers/toolbox/Containerfile",
    "ubuntu-26.04": ROOT / "containers/live-target/Containerfile",
}
BUILD_INPUTS: Final = (
    CONTAINERFILE,
    *(
        ROOT / "containers/live-target" / name
        for name in ("install-base.sh", "entrypoint.sh", "sshd.conf", "sshd.service")
    ),
)
ACCOUNT: Final = "xpra-test"
HOME: Final = f"/home/{ACCOUNT}"
RUNTIME: Final = "/run/user/1001"
ELSEWINDOW: Final = f"{HOME}/elsewindow"
XPRA: Final = f"{HOME}/.local/bin/xpra"
BACKUP: Final = f"{HOME}/backup-xpra"
RAN: Final = "/tmp/elsewindow-provision-ran"
# Every question of Elsewindow, and sudo's own one on either distribution.
PROMPT: Final = b"[y/N] "
PASSWORD_PROMPT: Final = re.compile(rb"password[^\r\n]*: ?", re.IGNORECASE)
COMMAND_TIMEOUT: Final = 1800
MAX_OUTPUT: Final = 8 * 1024 * 1024
CONFINEMENT: Final = (
    "--pull=never",
    "--userns=auto:size=4096",
    "--cap-add=AUDIT_WRITE,NET_ADMIN",
    "--ipc=private",
    "--pid=private",
    "--uts=private",
    "--cgroupns=private",
    "--systemd=always",
    "--pids-limit=4096",
    "--memory=4g",
    "--memory-swap=4g",
    "--log-driver=k8s-file",
    "--tmpfs=/tmp:rw,nosuid,nodev,size=512m,mode=1777",
)


# Shows which address of GitHub a host uses and whether it answers. An error of
# Elsewindow alone does not tell the network of the containers from GitHub's.
NETWORK_PROBE = """
import socket, time
for path in ("/etc/hosts", "/etc/resolv.conf"):
    with open(path) as lines:
        for line in lines:
            if "github" in line or line.startswith("nameserver"):
                print(f"{path}: {line.strip()}")
for name in ("api.github.com", "github.com"):
    try:
        found = socket.getaddrinfo(name, 443, type=socket.SOCK_STREAM)
    except OSError as error:
        print(f"{name}: {error}")
        continue
    for family, kind, protocol, _name, address in found:
        started = time.monotonic()
        try:
            with socket.socket(family, kind, protocol) as connection:
                connection.settimeout(5)
                connection.connect(address)
            result = "connected"
        except OSError as error:
            result = str(error)
        print(f"{name}: {address[0]} {result} in {time.monotonic() - started:.3f} s")
"""


def public_resolvers() -> tuple[str, ...]:
    """Return options that replace a resolver whose answers hold only on this machine.

    Some GitHub runners resolve the API to a proxy on their own loopback address,
    which means the container itself inside one.
    """
    try:
        found = socket.getaddrinfo("api.github.com", 443, type=socket.SOCK_STREAM)
    except OSError:
        return ()
    if any(ipaddress.ip_address(item[4][0]).is_loopback for item in found):
        say("this machine resolves GitHub to itself; the hosts use public resolvers")
        return ("--dns=1.1.1.1", "--dns=8.8.8.8")
    return ()


def say(message: str) -> None:
    print(f"provision: {message}", file=sys.stderr, flush=True)


def require(condition: bool, message: str) -> None:
    if not condition:
        raise LiveFailure(message)


def base_image(containerfile: Path, system: str) -> str:
    """Return the digest-pinned base that the live image of a system owns."""
    name, _separator, version = system.partition("-")
    pinned = re.findall(
        rf"^FROM (docker\.io/library/{name}:{re.escape(version)}@sha256:[0-9a-f]{{64}})\b",
        containerfile.read_text(encoding="utf-8"),
        re.MULTILINE,
    )
    require(len(pinned) == 1, f"no single pinned base image for {system}")
    return str(pinned[0])


def build_image(podman: str, system: str) -> str:
    """Build one bare host; Podman's own layer cache makes repetitions short."""
    process = subprocess.Popen(
        (
            podman,
            "build",
            "--quiet",
            "--pull=missing",
            "--build-arg",
            f"BASE_IMAGE={base_image(SYSTEMS[system], system)}",
            "--tag",
            f"localhost/elsewindow-provision-host:{system}",
            "--file",
            CONTAINERFILE.relative_to(ROOT).as_posix(),
            "-",
        ),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=ROOT,
    )
    assert process.stdin is not None
    try:
        container_payload.write_archive(
            process.stdin,
            [
                container_payload.PayloadEntry(
                    path, PurePosixPath(path.relative_to(ROOT).as_posix())
                )
                for path in BUILD_INPUTS
            ],
        )
    except OSError:
        pass  # the build's own message names the reason
    process.stdin.close()
    process.stdin = None
    stdout, stderr = process.communicate(timeout=COMMAND_TIMEOUT)
    require(
        process.returncode == 0,
        f"building the {system} host failed: {stderr.decode(errors='replace')[-4096:]}",
    )
    return stdout.decode().split()[-1]


def drive(
    arguments: Sequence[str],
    answers: Sequence[bytes],
    *,
    password: str = "",
    until: bytes | None = None,
) -> tuple[int, str]:
    """Run one command in a pseudoterminal and answer each prompt in order.

    Sudo gets the password whenever it asks for one.

    With ``until``, interrupt the command like Ctrl-C once this text appears.
    """
    master, slave = pty.openpty()
    process = subprocess.Popen(
        tuple(arguments), stdin=slave, stdout=slave, stderr=slave, close_fds=True
    )
    os.close(slave)
    output = bytearray()
    searched = asked = 0
    remaining = list(answers)
    deadline = time.monotonic() + COMMAND_TIMEOUT
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(master, selectors.EVENT_READ)
            while selector.get_map():
                require(time.monotonic() < deadline, "Elsewindow did not finish")
                for key, _mask in selector.select(1.0):
                    try:
                        block = os.read(key.fd, 65536)
                    except OSError as error:
                        if error.errno != errno.EIO:
                            raise
                        block = b""
                    if not block:
                        selector.unregister(key.fileobj)
                        continue
                    output.extend(block)
                    require(len(output) <= MAX_OUTPUT, "the output is too long")
                    while (found := output.find(PROMPT, searched)) >= 0:
                        searched = found + len(PROMPT)
                        require(bool(remaining), "an unexpected question was asked")
                        os.write(master, remaining.pop(0) + b"\n")
                    while found_password := PASSWORD_PROMPT.search(output, asked):
                        asked = found_password.end()
                        os.write(master, password.encode() + b"\n")
                    if until is not None and until in output:
                        until = None
                        os.write(master, b"\x03")
        status = process.wait(timeout=60)
    except BaseException:
        process.kill()
        process.wait()
        tail = output[-4096:].decode(errors="replace")
        print(f"provision: the last output was:\n{tail}", file=sys.stderr)
        raise
    finally:
        os.close(master)
    text = output.decode(errors="replace").replace("\r\n", "\n")
    require(not remaining, f"an expected question was not asked:\n{text[-4096:]}")
    require(until is None, f"the session did not start:\n{text[-4096:]}")
    return status, text


class Hosts:
    """Two fresh hosts; either one can be the client."""

    def __init__(self, resources: LiveResources, standalone: Path) -> None:
        self.resources = resources
        self.standalone = standalone
        self.names: dict[str, str] = {}
        self.password = secrets.token_hex(16)

    def start(self, images: dict[str, str]) -> None:
        network = unique_name("elsewindow-e2e-net")
        self.resources.network_name = network
        # Unlike the live matrix, these hosts have to reach APT and GitHub.
        checked(
            [
                self.resources.podman,
                "network",
                "create",
                "--label",
                f"{RUN_LABEL}={network}",
                "--label",
                f"{OWNER_LABEL}=live-network",
                *public_resolvers(),
                network,
            ],
            "creating the network",
        )
        for system, owner in (("debian-13", "client"), ("ubuntu-26.04", "target")):
            name = unique_name(f"elsewindow-{owner}")
            setattr(self.resources, f"{owner}_name", name)
            self.names[system] = name
            checked(
                [
                    self.resources.podman,
                    "run",
                    "--detach",
                    "--name",
                    name,
                    "--label",
                    f"{RUN_LABEL}={name}",
                    "--label",
                    f"{OWNER_LABEL}=live-{owner}",
                    "--network",
                    network,
                    "--network-alias",
                    system,
                    *CONFINEMENT,
                    images[system],
                ],
                f"starting the {system} host",
            )
        for system in self.names:
            wait_for_sshd(self.resources, self.names[system], 22)
            self.root(system, "loginctl", "enable-linger", ACCOUNT)
            self.root(
                system,
                "sh",
                "-c",
                'umask 077; echo "$1" > /etc/elsewindow-password',
                "host",
                self.password,
            )
            self.shell(system, "ssh-keygen -q -t ed25519 -N '' -f ~/.ssh/id_ed25519")
            self.shell(
                system,
                'cat > "$1"; chmod 0755 "$1"',
                ELSEWINDOW,
                input_data=self.standalone.read_bytes(),
            )
            # An old system package must neither be used nor get in the way.
            self.root(
                system,
                "sh",
                "-c",
                "printf '#!/bin/sh\\nexit 99\\n' > /usr/bin/xpra; chmod 755 /usr/bin/xpra",
            )
            checked(
                [
                    *self.account(system, "--detach"),
                    "Xvfb",
                    ":99",
                    "-screen",
                    "0",
                    "1280x720x24",
                ],
                f"starting the display of the {system} host",
            )
        for system, other in (tuple(self.names), tuple(reversed(self.names))):
            public = self.shell(system, "cat ~/.ssh/id_ed25519.pub")
            self.shell(other, "cat > ~/.ssh/authorized_keys", input_data=public)
            host_key = self.root(other, "cat", "/etc/ssh/ssh_host_ed25519_key.pub")
            self.shell(
                system,
                "cat > ~/.ssh/known_hosts",
                input_data=other.encode() + b" " + host_key,
            )

    def account(self, system: str, *options: str) -> list[str]:
        environment = {
            "HOME": HOME,
            "USER": ACCOUNT,
            "LANG": "C.UTF-8",
            "DISPLAY": ":99",
            "XDG_RUNTIME_DIR": RUNTIME,
            "TERM": "dumb",
        }
        return [
            self.resources.podman,
            "exec",
            *options,
            "--user",
            ACCOUNT,
            *(
                item
                for name in environment
                for item in ("--env", f"{name}={environment[name]}")
            ),
            # By name only: the value never appears in a command line.
            *(("--env", "GITHUB_TOKEN") if os.environ.get("GITHUB_TOKEN") else ()),
            self.names[system],
        ]

    def root(self, system: str, *arguments: str) -> bytes:
        return podman_exec(
            self.resources,
            self.names[system],
            *arguments,
            purpose=f"preparing the {system} host",
        )

    def shell(
        self, system: str, script: str, *arguments: str, input_data: bytes | None = None
    ) -> bytes:
        options = () if input_data is None else ("--interactive",)
        completed = checked(
            [*self.account(system, *options), "sh", "-euc", script, "host", *arguments],
            f"running a step on the {system} host",
            input_data=input_data,
        )
        assert isinstance(completed.stdout, bytes)
        return completed.stdout

    def run(
        self,
        client: str,
        server: str,
        *options: str,
        answers: Sequence[bytes] = (),
        application: tuple[str, ...] = ("/bin/sh", "-c", f"date >> {RAN}"),
        until: bytes | None = None,
    ) -> tuple[int, str]:
        return drive(
            [
                *self.account(client, "--interactive", "--tty"),
                *self.command(server, *options, application=application),
            ],
            answers,
            password=self.password,
            until=until,
        )

    @staticmethod
    def command(
        server: str, *options: str, application: tuple[str, ...]
    ) -> tuple[str, ...]:
        target = (f"--host={server}", f"--user={ACCOUNT}")
        return (ELSEWINDOW, *target, *options, "--", *application)

    def run_without_terminal(
        self, client: str, server: str, *options: str
    ) -> tuple[int, str]:
        completed = run_process(
            [
                *self.account(client),
                *self.command(server, *options, application=("true",)),
            ],
            capture_output=True,
        )
        return completed.returncode, completed.stderr.decode(errors="replace")

    def persistent(
        self, client: str, server: str, marker: str, *options: str, **changes: object
    ) -> tuple[str, str]:
        """Attach to one persistent session, leave it, and return its process."""
        _status, output = self.run(
            client,
            server,
            "--persistent",
            "--log-level=info",
            *options,
            application=("/bin/sh", "-c", f"echo $$ > {marker}; exec sleep 3600"),
            until=b"Xpra client attached",
            **changes,  # type: ignore[arg-type]
        )
        pid = self.shell(server, f"cat {marker}").decode().strip()
        self.shell(server, 'kill -0 "$1"', pid)
        return pid, output

    def session(
        self, client: str, server: str, *options: str, **changes: object
    ) -> str:
        """Run one application to its end; only an attached client starts it."""
        self.shell(server, f"rm -f {RAN}")
        status, output = self.run(client, server, *options, **changes)  # type: ignore[arg-type]
        require(status == 0, f"the session failed ({status}):\n{output[-6000:]}")
        self.shell(server, f"test -s {RAN}")
        return output

    def report_network(self) -> None:
        """Print how this machine and both hosts reach GitHub; judge nothing."""
        probes = {"this machine": [sys.executable, "-I", "-c", NETWORK_PROBE]}
        for system in self.names:
            probes[system] = [
                *self.account(system),
                "python3",
                "-I",
                "-c",
                NETWORK_PROBE,
            ]
        for place, command in probes.items():
            completed = run_process(command, capture_output=True)
            text = (completed.stdout + completed.stderr).decode(errors="replace")
            say(f"network of {place}:\n{text.rstrip()}")

    def digest(self, system: str, path: str = XPRA) -> str:
        return self.shell(system, 'sha256sum "$1"', path).decode().split()[0]

    def identity(self, system: str) -> bytes:
        return self.shell(system, 'stat --format="%i %Y %s" "$1"', XPRA)

    def packages(self, system: str) -> bytes:
        return self.root(system, "dpkg-query", "--show")

    def seed(self, system: str, directory: str = f"{HOME}/.local/bin") -> None:
        """Prepare the pinned build, as an interrupted earlier start leaves it."""
        self.shell(
            system,
            'mkdir -p "$1"; cp "$2" "$1/$3"; chmod 0700 "$1/$3"',
            directory,
            BACKUP,
            xpra_host.STAGED_NAME,
        )


def accept(
    hosts: Hosts,
    pinned: xpra_release.ForkRelease,
    newest: xpra_release.ForkRelease,
    older: xpra_release.ForkRelease | None,
) -> None:
    debian, ubuntu = hosts.names
    architecture = standalone_architecture()
    expected = {
        system: pinned.executable(system, architecture).sha256 for system in hosts.names
    }
    upgrade = f"--xpra-upgrade={pinned.version}"

    say("a system without a build is refused")
    hosts.root(ubuntu, "sh", "-c", "mv /etc/os-release /etc/os-release.kept")
    hosts.root(
        ubuntu, "sh", "-c", "printf 'ID=debian\\nVERSION_ID=12\\n' > /etc/os-release"
    )
    status, output = hosts.run(debian, ubuntu, upgrade)
    hosts.root(ubuntu, "mv", "/etc/os-release.kept", "/etc/os-release")
    require(
        status == 1 and "xpra_unsupported_system" in output,
        f"the unsupported system was not refused:\n{output[-4096:]}",
    )

    say("without a terminal nothing is installed")
    status, output = hosts.run_without_terminal(debian, ubuntu, upgrade)
    require(
        status == 1 and "needs an answer from a terminal" in output,
        f"the start without a terminal was not refused:\n{output[-4096:]}",
    )

    say("declining the packages changes nothing")
    before = {system: hosts.packages(system) for system in hosts.names}
    status, output = hosts.run(debian, ubuntu, upgrade, answers=(b"n",))
    require(
        status == 1 and "apt-get install --no-install-recommends" in output,
        f"declining did not end with the package list:\n{output[-4096:]}",
    )
    require(
        before == {system: hosts.packages(system) for system in hosts.names},
        "declining changed the packages",
    )

    say("a server without sudo is refused with its package list")
    hosts.root(ubuntu, "chmod", "0700", "/usr/bin/sudo")
    status, output = hosts.run(debian, ubuntu, upgrade)
    hosts.root(ubuntu, "chmod", "4755", "/usr/bin/sudo")
    require(
        status == 1 and "there is no sudo" in output and "libgles2" in output,
        f"the server without sudo was not refused:\n{output[-4096:]}",
    )
    for system, label in ((debian, "local"), (ubuntu, "remote")):
        say(f"an account of {system} without the right to use sudo is told at once")
        hosts.root(system, "gpasswd", "--delete", ACCOUNT, "sudo")
        status, output = hosts.run(debian, ubuntu, upgrade)
        hosts.root(system, "gpasswd", "--add", ACCOUNT, "sudo")
        require(
            status == 1
            and f"Xpra cannot run on the {label} host" in output
            and "this account may not use sudo there" in output
            and "[y/N]" not in output,
            f"the account without rights was asked:\n{output[-4096:]}",
        )
    for system in hosts.names:
        hosts.shell(system, f"test ! -e {XPRA}")

    say("an interrupted download replaces nothing and leaves no part behind")
    hosts.run(debian, ubuntu, upgrade, answers=(b"y", b"y"), until=b"; downloading ")
    for system in hosts.names:
        # A preparation that was complete already may stay for the next start.
        hosts.shell(
            system,
            f"test ! -e {XPRA}; cd {HOME}/.local/bin 2>/dev/null || exit 0; "
            'for try in $(seq 60); do test -e "$1" || exit 0; '
            'echo "$2  $1" | sha256sum --check --status && exit 0; sleep 1; done; '
            "exit 1",
            xpra_host.STAGED_NAME,
            expected[system],
        )

    say("two starts at once provide the pinned release, each host by its own download")
    hosts.shell(ubuntu, f"rm -f {RAN}")
    with ThreadPoolExecutor(max_workers=2) as executor:
        starts = [executor.submit(hosts.run, debian, ubuntu, upgrade) for _ in range(2)]
        for start in starts:
            status, output = start.result()
            require(status == 0, f"a parallel start failed:\n{output[-6000:]}")
    hosts.shell(ubuntu, f'test "$(wc -l < {RAN})" = 2')
    for system in hosts.names:
        require(hosts.digest(system) == expected[system], f"{system} has another Xpra")
        hosts.shell(system, f"cp {XPRA} {BACKUP}")

    say("equal releases stay untouched")
    identities = {system: hosts.identity(system) for system in hosts.names}
    output = hosts.session(debian, ubuntu)
    require("installing Xpra" not in output, "an equal release was installed again")

    say(f"{debian} serves {ubuntu}")
    # Of the client's packages only optional ones are missing here, and those are
    # no reason to ask while both hosts have the same Xpra.
    hosts.session(ubuntu, debian, answers=(b"y",))
    require(
        identities == {system: hosts.identity(system) for system in hosts.names},
        "an equal release was replaced",
    )

    say("a damaged server build is replaced and its persistent session stops")
    marker = "/tmp/elsewindow-provision-persistent"
    pid, _output = hosts.persistent(ubuntu, debian, marker)
    hosts.shell(debian, f"echo damage > {XPRA}")
    hosts.seed(debian)
    # An installation offers the client its optional packages too.
    output = hosts.session(ubuntu, debian, upgrade, answers=(b"y",))
    require(
        "stopped the persistent sessions" in output and " sh" in output,
        f"the stopped session was not named:\n{output[-4096:]}",
    )
    hosts.shell(debian, '! kill -0 "$1" 2>/dev/null', pid)
    require(hosts.digest(debian) == expected[debian], "the damaged build remained")
    require(hosts.identity(ubuntu) == identities[ubuntu], "the good build was replaced")

    if older is None:
        say("the fork keeps no older release; different releases stay untested")
    else:
        say("a persistent session on an older release ends only with consent")
        old = ("--server-xpra-dir=~/older/bin",)
        hosts.session(
            ubuntu,
            debian,
            f"--xpra-upgrade={older.version}",
            "--client-xpra-dir=~/older/bin",
            *old,
        )
        marker = "/tmp/elsewindow-provision-older"
        pid, _output = hosts.persistent(
            ubuntu, debian, marker, *old, "--client-xpra-dir=~/older/bin"
        )
        again, output = hosts.persistent(ubuntu, debian, marker, *old, answers=(b"n",))
        require(
            again == pid and "not guaranteed to work" in output,
            f"the older session was not resumed:\n{output[-4096:]}",
        )
        old_file = f"{HOME}/older/bin/xpra"
        old_digest = older.executable(debian, architecture).sha256
        require(hosts.digest(debian, old_file) == old_digest, "it was replaced")
        hosts.session(ubuntu, debian, *old, answers=(b"y",))
        hosts.shell(debian, '! kill -0 "$1" 2>/dev/null', pid)
        require(
            hosts.digest(debian, old_file)
            == newest.executable(debian, architecture).sha256,
            "the older release was not updated",
        )

    say("a client without Xpra brings the newest release to both hosts")
    hosts.shell(ubuntu, f"rm {XPRA}")
    if newest.version == pinned.version:
        hosts.seed(ubuntu)
        hosts.session(ubuntu, debian)
    else:
        # Only the pin decides about this repository: a defect of a newer release
        # is a matter of the fork.
        status, _output = hosts.run(ubuntu, debian)
        say(f"a session on the unpinned {newest.version} ended with status {status}")
    for system in hosts.names:
        require(
            hosts.digest(system) == newest.executable(system, architecture).sha256,
            f"{system} did not get the newest Xpra",
        )

    say("other directories hold their own Xpra")
    for system, name in ((debian, "client"), (ubuntu, "server")):
        hosts.seed(system, f"{HOME}/{name}/bin")
    hosts.session(
        debian,
        ubuntu,
        upgrade,
        "--client-xpra-dir=~/client/bin",
        f"--server-xpra-dir={HOME}/server/bin",
    )
    require(
        hosts.digest(ubuntu, f"{HOME}/server/bin/xpra") == expected[ubuntu],
        "the other directory holds another Xpra",
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--standalone", type=Path, required=True)
    arguments = parser.parse_args()
    resources = LiveResources(podman=os.environ.get("PODMAN", "podman"))
    status = 0
    try:
        require(os.geteuid() != 0, "this test needs rootless Podman")
        api = xpra_release.GitHubApi(token=os.environ.get("GITHUB_TOKEN") or None)
        pinned = xpra_release.resolve_release(api, pinned_release_name())
        newest = xpra_release.resolve_release(api)
        previous = [
            item
            for item in api.releases()
            if xpra_release.is_standalone(item)
            and xpra_release.release_order(item)[0]
            < xpra_release.release_order({"tag_name": pinned.tag})[0]
        ]
        older = (
            xpra_release.parse_release(max(previous, key=xpra_release.release_order))
            if previous
            else None
        )
        say("building the two bare hosts")
        with ThreadPoolExecutor(max_workers=len(SYSTEMS)) as executor:
            images = dict(
                zip(
                    SYSTEMS,
                    executor.map(
                        lambda system: build_image(resources.podman, system), SYSTEMS
                    ),
                    strict=True,
                )
            )
        hosts = Hosts(resources, arguments.standalone)
        hosts.start(images)
        hosts.report_network()
        try:
            accept(hosts, pinned, newest, older)
        except Exception:
            hosts.report_network()
            for system, name in hosts.names.items():
                journal = run_process(
                    [
                        resources.podman,
                        "exec",
                        name,
                        "journalctl",
                        "--no-pager",
                        "-n60",
                    ],
                    capture_output=True,
                )
                print(
                    f"provision: journal of {system}:\n"
                    f"{journal.stdout.decode(errors='replace')[-6000:]}",
                    file=sys.stderr,
                )
            raise
        say(f"both directions passed with Xpra {pinned.version}")
    except (LiveFailure, OSError, subprocess.SubprocessError) as error:
        say(str(error))
        status = 1
    except xpra_release.ReleaseError as error:
        say(str(error))
        status = 2
    finally:
        if not resources.cleanup():
            status = status or 1
    return status


if __name__ == "__main__":
    raise SystemExit(main())
