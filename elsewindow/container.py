# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Existing local Podman and LXD containers in the place of an SSH host.

Every channel is one ``podman exec`` or ``lxc exec`` process. Nothing listens and no
socket is shared. Only ``shared_memory`` touches the configuration of an LXD container,
for one moment.
"""

from __future__ import annotations

import asyncio
import os
import re
import shlex
import shutil
import signal
import tempfile
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from ssh_wrapper.connection import validate_ssh_user
from ssh_wrapper.errors import SSHError
from ssh_wrapper.remote_process import BoundedTail

PODMAN = "podman"
LXC = "lxc"
NAMES = {
    PODMAN: re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,252}"),
    # The name rule of LXD; a remote or a project prefix is not a local name.
    LXC: re.compile(r"[A-Za-z](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"),
}
ROOT = "root"
CLOSE_TIMEOUT = 5.0
MAX_GREETING = 8 * 1024
NO_ACCOUNT = 67
ROOT_ACCOUNT = 68
GREETING = "elsewindow-container"
ENTERED = f"{GREETING}-entered"
# Runs as the container's root while the session lasts. It ends with its standard
# input, and with the container, as an SSH master ends with its connection. The
# directory is not /run/user/UID, which logind removes at the account's last logout.
# Xpra treats a server of root as a system service with other rules, so root is refused.
KEEPER = f"""\
set -eu
echo {ENTERED} >&2
refuse() {{
    getent passwd | while IFS=: read -r name _ uid _; do
        if test "$uid" -ge 1000 && test "$uid" -lt 60000; then
            echo "{GREETING}-account $name" >&2
        fi
    done
    exit "$1"
}}
entry=$(getent passwd "$1") || refuse {NO_ACCOUNT}
IFS=: read -r _ _ uid gid _ <<END
$entry
END
test "$uid" != 0 || refuse {ROOT_ACCOUNT}
umask 022
mkdir -p /run/elsewindow
runtime=/run/elsewindow/$uid
test -d "$runtime" || mkdir -m 0700 "$runtime"
chmod 0700 "$runtime"
chown "$uid:$gid" "$runtime"
system=$(. /etc/os-release && printf '%s-%s' "${{ID:-}}" "${{VERSION_ID:-}}") || system=unknown
python=no
if command -v python3 >/dev/null; then python=yes; fi
printf '{GREETING} %s %s %s\\n' "$python" "$system" "$entry"
exec cat >/dev/null
"""
# Podman copies the standard streams of an exec session through two processes.
# Extra descriptors reach the container directly, so the channel uses those.
OUTSIDE = 'exec 3<&0 4>&1 </dev/null >/dev/null; exec "$@"'
INSIDE = 'exec <&3 >&4 3<&- 4>&-; exec /bin/sh -c "$1"'
# The same with one open file of this process, which becomes descriptor 5.
OUTSIDE_WITH_FILE = (
    'exec 3<&0 4>&1 5<>"/dev/fd/$1" </dev/null >/dev/null; shift; exec "$@"'
)


def validate_container(runtime: str, value: str) -> str:
    """Accept one plain container name, never an option or a remote."""
    if NAMES[runtime].fullmatch(value) is None:
        raise ValueError("must be the name of one local container")
    return value


def find_runtime(runtime: str) -> Path:
    """Find the command, but keep a link to it: a snap acts by the link's name."""
    found = shutil.which(runtime)
    if found is None:
        raise SSHError(
            "missing_dependency", f"required command not found on PATH: {runtime}"
        )
    return Path(found).absolute()


@dataclass(frozen=True, slots=True)
class ContainerSpec:
    """One existing container and the account that runs the application."""

    runtime: str
    name: str
    user: str | None = None

    def __post_init__(self) -> None:
        if self.runtime not in NAMES:
            raise ValueError("unknown container runtime")
        validate_container(self.runtime, self.name)
        if self.user is not None:
            validate_ssh_user(self.user)


@dataclass(frozen=True, slots=True)
class Account:
    """What the container's own account database says."""

    name: str
    uid: int
    gid: int
    home: str
    shell: str


@dataclass(frozen=True, slots=True)
class Greeting:
    """What the keeper found and prepared."""

    account: Account
    system: str
    python: bool


def parse_greeting(line: bytes) -> Greeting:
    """Read the one line that the keeper prints before it waits."""
    try:
        text = line.decode("utf-8")
        if not text.endswith("\n"):
            raise ValueError("incomplete greeting")
        marker, python, system, entry = text[:-1].split(" ", 3)
        name, _password, uid, gid, _gecos, home, shell = entry.split(":")
        account = Account(name, int(uid), int(gid), home, shell or "/bin/sh")
        if (
            marker != GREETING
            or python not in {"yes", "no"}
            or not name
            or account.uid <= 0
            or account.gid < 0
            or not home.startswith("/")
        ):
            raise ValueError("invalid greeting")
    except (UnicodeDecodeError, ValueError) as error:
        raise SSHError(
            "container_failed", "the container gave an invalid description of itself"
        ) from error
    return Greeting(account, system, python == "yes")


class ContainerMaster:
    """The part of ``OpenSSHMaster`` that a session uses, for one container."""

    def __init__(self, spec: ContainerSpec, *, connect_timeout: float) -> None:
        self.spec = spec
        self.connect_timeout = connect_timeout
        self.process: asyncio.subprocess.Process | None = None
        self.runtime_dir: Path | None = None
        # OpenSSH only; the session removes both paths from its messages.
        self.control_path: Path | None = None
        self.account: Account | None = None
        self.system = ""
        self.python = False
        self.xdg_runtime_dir = ""
        self.program = Path(spec.runtime)
        # Podman's ID replaces the name, which could move to another container.
        self._target = spec.name
        self._stderr = BoundedTail()
        self._drain: asyncio.Task[None] | None = None

    # Command lines ----------------------------------------------------------

    def _environment(self) -> Mapping[str, str]:
        account = self.account
        assert account is not None
        return {
            "HOME": account.home,
            "USER": account.name,
            "LOGNAME": account.name,
            "SHELL": account.shell,
            "XDG_RUNTIME_DIR": self.xdg_runtime_dir,
        }

    def _exec(self, *options: str, root: bool) -> list[str]:
        """Enter the container as its root or as the session's account."""
        argv = [str(self.program), "exec", *options]
        if root:
            user = ["--user", "0"]
            return [*argv, *(user if self.spec.runtime == PODMAN else ())]
        account = self.account
        if account is None:
            raise SSHError("connection_lost", "the container is not open")
        for name, value in self._environment().items():
            argv += ["--env", f"{name}={value}"]
        if self.spec.runtime == PODMAN:
            return [*argv, "--user", account.name, "--workdir", account.home]
        return [*argv, "--cwd", account.home]

    def _command(self, *, root: bool) -> list[str]:
        """Return what follows the options up to the shell inside."""
        if self.spec.runtime == PODMAN:
            return [self._target]
        return [self._target, "--", *(() if root else self.account_argv())]

    def account_argv(self) -> list[str]:
        """Return what turns a command of the container's root into the account's."""
        account = self.account
        assert account is not None
        # LXD itself would leave the account without its supplementary groups.
        return [
            "/usr/bin/setpriv",
            f"--reuid={account.uid}",
            f"--regid={account.gid}",
            "--init-groups",
            "--",
        ]

    def _channel(self, *, root: bool) -> list[str]:
        """Return a binary channel; the program is its one further argument."""
        if self.spec.runtime == PODMAN:
            return [
                "/bin/sh",
                "-c",
                OUTSIDE,
                "elsewindow",
                *self._exec("--preserve-fds=2", root=root),
                *self._command(root=root),
                "/bin/sh",
                "-c",
                INSIDE,
                "elsewindow",
            ]
        return [
            *self._exec("--mode=non-interactive", root=root),
            *self._command(root=root),
            "/bin/sh",
            "-c",
        ]

    def command_argv(self, remote_program: str) -> list[str]:
        """Run one program as the account."""
        return [*self._channel(root=False), remote_program]

    def descriptor_argv(self, descriptor: int, program: str) -> list[str]:
        """Run one program as Podman's account with this open file as descriptor 5.

        The started process has to inherit the descriptor under its own number.
        """
        return [
            *("/bin/sh", "-c", OUTSIDE_WITH_FILE, "elsewindow", str(descriptor)),
            *self._exec("--preserve-fds=3", root=False),
            *self._command(root=False),
            *("/bin/sh", "-c", INSIDE, "elsewindow", program),
        ]

    def root_argv(self, program: str) -> list[str]:
        """Run one program as the container's root."""
        return [*self._channel(root=True), program]

    def root_terminal_argv(self, program: str) -> list[str]:
        """Run one program as the container's root in the operator's terminal."""
        options = (
            ("--interactive", "--tty")
            if self.spec.runtime == PODMAN
            else ("--mode=interactive",)
        )
        return [
            *self._exec(*options, root=True),
            *self._command(root=True),
            "/bin/sh",
            "-c",
            program,
        ]

    def create_mux_wrapper(self, name: str = "xpra-container") -> Path:
        """Create the program that Xpra starts in the place of ``ssh``.

        Xpra appends SSH options, the host and, as the last argument, the program.
        """
        if self.runtime_dir is None:
            raise SSHError("connection_lost", "the container is not open")
        path = self.runtime_dir / name
        path.write_text(
            "#!/bin/sh\nset -eu\nfor program; do :; done\n"
            f'exec {shlex.join(self._channel(root=False))} "$program"\n',
            encoding="utf-8",
        )
        path.chmod(0o700)
        return path

    def use_login_runtime(self) -> None:
        """Use the directory of the account's user manager, where services live."""
        assert self.account is not None
        self.xdg_runtime_dir = f"/run/user/{self.account.uid}"

    # Lifecycle --------------------------------------------------------------

    async def start(self) -> None:
        """Open the container once; it must exist and run already."""
        self.program = find_runtime(self.spec.runtime)
        self.runtime_dir = Path(tempfile.mkdtemp(prefix="elsewindow-container-"))
        try:
            async with asyncio.timeout(self.connect_timeout):
                await self._open()
        except TimeoutError:
            raise SSHError(
                "container_failed", f"{self._name()} did not answer in time"
            ) from None

    async def _open(self) -> None:
        user = self.spec.user or ROOT
        if self.spec.runtime == PODMAN:
            self._target, configured = await self._inspect()
            user = self.spec.user or configured
        self.process = await asyncio.create_subprocess_exec(
            *self.root_argv(f"set -- {shlex.quote(user)}\n{KEEPER}"),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
            limit=MAX_GREETING,
        )
        assert self.process.stdout is not None and self.process.stderr is not None
        self._drain = asyncio.create_task(self._read_errors(self.process.stderr))
        try:
            line = await self.process.stdout.readline()
        except ValueError:
            line = b"\n"  # longer than any account entry
        if not line:
            status = await self.process.wait()
            await self._drain
            if status == NO_ACCOUNT:
                raise SSHError(
                    "container_account_missing",
                    f"{self._name()} has no account {user}; {self._advice(user)}",
                )
            if status == ROOT_ACCOUNT:
                raise SSHError(
                    "container_account_required",
                    f"Xpra cannot run applications of root; {self._advice('app')}",
                )
            raise self._failure(self._stderr.data)
        greeting = parse_greeting(line)
        self.account = greeting.account
        self.system = greeting.system
        self.python = greeting.python
        self.xdg_runtime_dir = f"/run/elsewindow/{self.account.uid}"

    async def _inspect(self) -> tuple[str, str]:
        """Return the ID of a Podman container and the account of its image."""
        process = await asyncio.create_subprocess_exec(
            str(self.program),
            "container",
            "inspect",
            "--format",
            "{{.Id}} {{.Config.User}}",
            self.spec.name,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        try:
            stdout, stderr = await process.communicate()
        finally:
            await stop_process(process)
        identity, _separator, user = stdout.decode(errors="replace").partition(" ")
        if process.returncode or re.fullmatch(r"[0-9a-f]{64}", identity) is None:
            raise self._failure(stderr)
        return identity, user.strip().partition(":")[0] or ROOT

    async def _read_errors(self, stream: asyncio.StreamReader) -> None:
        while chunk := await stream.read(4096):
            self._stderr.append(chunk)

    def _name(self) -> str:
        return f"the {self.spec.runtime} container {self.spec.name}"

    def _advice(self, user: str) -> str:
        """Name the accounts that would do, and how to create one."""
        found = re.findall(
            rf"^{GREETING}-account (\S+)$", self._stderr.text(), re.MULTILINE
        )
        accounts = [name for name in found if name.isprintable()][:8]
        enter = (
            f"podman exec --user 0 {self.spec.name}"
            if self.spec.runtime == PODMAN
            else f"lxc exec {self.spec.name} --"
        )
        number = ""
        if user.isdecimal():  # an image can name a user without any entry
            number, user = f"--uid {user} ", "app"
        create = f"{enter} useradd --create-home {number}{shlex.quote(user)}"
        if accounts:
            return (
                f"select one of its accounts with --user ({', '.join(accounts)}), or "
                f"create one: {create}"
            )
        return f"create an account and select it with --user {user}: {create}"

    def _failure(self, stderr: bytes) -> SSHError:
        lines = stderr.decode("utf-8", errors="replace").split("\n")
        entered = ENTERED in lines
        if entered:
            lines.remove(ENTERED)
        detail = " ".join(
            "".join(item for item in line if item.isprintable()).strip()
            for line in lines
            if line.strip()
        )[-512:]
        if entered:
            return SSHError(
                "container_failed",
                f"{self._name()} cannot prepare the session"
                + (f": {detail}" if detail else ""),
            )
        if self.spec.runtime == LXC and re.search(
            "permission denied|not accessible", detail, re.IGNORECASE
        ):
            return SSHError(
                "container_unavailable",
                f"your account cannot use LXD: {detail}. Join its group with "
                "'sudo usermod --append --groups lxd \"$USER\"' and log in again; this "
                "group is equivalent to root on this machine",
            )
        return SSHError(
            "container_unavailable",
            f"cannot enter {self._name()}; it must exist and run already"
            + (f": {detail}" if detail else ""),
        )

    async def ensure_ready(self) -> None:
        """Refuse to work on a container that has stopped since the start."""
        if self.process is None or self.process.returncode is not None:
            raise SSHError("connection_lost", self.lost_message)

    @property
    def lost_message(self) -> str:
        return f"{self._name()} stopped or closed the session"

    async def close(self) -> None:
        """End the session's own processes; the container keeps running."""
        process = self.process
        if process is not None:
            if process.stdin is not None:
                process.stdin.close()
            with suppress(TimeoutError):
                await asyncio.wait_for(process.wait(), CLOSE_TIMEOUT)
            await stop_process(process)
        if self._drain is not None:
            self._drain.cancel()
            await asyncio.gather(self._drain, return_exceptions=True)
        if self.runtime_dir is not None:
            shutil.rmtree(self.runtime_dir, ignore_errors=True)


async def stop_process(process: asyncio.subprocess.Process) -> None:
    if process.returncode is None:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        await process.wait()
