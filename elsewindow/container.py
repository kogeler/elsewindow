# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Local Podman, Docker and LXD containers in the place of an SSH host.

Every channel is one ``exec`` process of the runtime. Nothing listens and no socket is
shared. ``container_guard`` creates, starts and stops a container, and only
``shared_memory`` touches the configuration of an existing one, of LXD, for one moment.
"""

from __future__ import annotations

import asyncio
import os
import re
import shlex
import shutil
import signal
import tempfile
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from ssh_wrapper.connection import validate_ssh_user
from ssh_wrapper.errors import SSHError
from ssh_wrapper.remote_process import BoundedTail

from .container_guard import LXC
from .container_lifecycle import ContainerLifecycle, Entered, private_runtime
from .container_options import validate_image, validate_option
from .terminal import confirm

PODMAN = "podman"
DOCKER = "docker"
NAMES = {
    PODMAN: re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,252}"),
    DOCKER: re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{1,252}"),
    # The name rule of LXD; a remote or a project prefix is not a local name.
    LXC: re.compile(r"[A-Za-z](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"),
}
TITLES = {PODMAN: "Podman", DOCKER: "Docker", LXC: "LXD"}
ROOT = "root"
# Runs the application where nobody named an account and the container's own is root.
DEFAULT_ACCOUNT = "app"
CLOSE_TIMEOUT = 5.0
MAX_GREETING = 8 * 1024
# A system that has just started; it is used afterwards in any case.
SYSTEM_TIMEOUT = 150.0
COMMAND_TIMEOUT = 60.0
NO_ACCOUNT = 67
ROOT_ACCOUNT = 68
NO_USERADD = 69
NO_APPLICATION = 66
ACCOUNT_TAKEN = 70
GREETING = "elsewindow-container"
ENTERED = f"{GREETING}-entered"
# Runs as the container's root while the session lasts. It ends with its standard
# input, and with the container, as an SSH master ends with its connection. The
# directory is not /run/user/UID, which logind removes at the account's last logout.
# Xpra treats a server of root as a system service with other rules, so root is refused.
KEEPER = f"""\
set -eu
echo {ENTERED} >&2
entry=$(getent passwd "$1") || exit {NO_ACCOUNT}
IFS=: read -r _ _ uid gid _ <<END
$entry
END
test "$uid" != 0 || exit {ROOT_ACCOUNT}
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
# Creates the account $1, with the number $2 if that is given. The numbers $3 and $4 of
# the operator are a wish: with them Docker's container can share memory.
CREATE_ACCOUNT = f"""\
set -eu
name=$1 uid=$2 own_uid=$3 own_gid=$4
command -v useradd >/dev/null || exit {NO_USERADD}
if getent passwd "$name" >/dev/null; then exit {ACCOUNT_TAKEN}; fi
shell=/bin/bash
test -x "$shell" || shell=/bin/sh
set -- --create-home --shell "$shell"
if test -n "$own_uid" && test "${{uid:-$own_uid}}" = "$own_uid" &&
    ! getent passwd "$own_uid" >/dev/null && ! getent group "$own_gid" >/dev/null &&
    ! getent group "$name" >/dev/null
then
    groupadd --gid "$own_gid" "$name"
    set -- "$@" --uid "$own_uid" --gid "$own_gid"
else
    set -- "$@" --user-group ${{uid:+--uid "$uid"}}
fi
useradd "$@" -- "$name"
"""
# The first start of a system goes on after the runtime reports it: cloud-init adds
# accounts, and the network comes last. Nothing of this is an error.
WAIT_FOR_SYSTEM = """\
if test "$(cat /proc/1/comm)" = systemd; then
    for _ in $(seq 50); do
        if test -d /run/systemd/system; then break; fi
        sleep 0.2
    done
    timeout 60 systemctl is-system-running --wait >/dev/null 2>&1
    if command -v cloud-init >/dev/null; then
        timeout 60 cloud-init status --wait >/dev/null 2>&1
    fi
    for _ in $(seq 50); do
        if grep -qE '^[^[:space:]]+[[:space:]]00000000[[:space:]]' /proc/net/route
        then break; fi
        sleep 0.2
    done
fi
true
"""
# Finds the application $1 as its start will. ``command -v`` would also accept words of
# the shell.
FIND_APPLICATION = f"""\
case $1 in
*/*) test -x "$1" && ! test -d "$1" && exit 0;;
*)
    IFS=:
    for place in $PATH; do
        test -x "${{place:-.}}/$1" && ! test -d "${{place:-.}}/$1" && exit 0
    done;;
esac
exit {NO_APPLICATION}
"""
# Podman copies the standard streams of an exec session through two processes.
# Extra descriptors reach the container directly, so the channel uses those.
OUTSIDE = 'exec 3<&0 4>&1 </dev/null >/dev/null; exec "$@"'
INSIDE = 'exec <&3 >&4 3<&- 4>&-; exec /bin/sh -c "$1"'
# The same with one open file of this process, which becomes descriptor 5.
# That comes first, because its own number here can be 3 or 4.
OUTSIDE_WITH_FILE = (
    'exec 5<>"/dev/fd/$1" 3<&0 4>&1 </dev/null >/dev/null; shift; exec "$@"'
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
    """One container, existing or new, and the account that runs the application."""

    runtime: str
    # A new container without one gets a random name.
    name: str | None
    user: str | None = None
    image: str | None = None
    remove: bool = False
    options: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.runtime not in NAMES:
            raise ValueError("unknown container runtime")
        if self.name is not None:
            validate_container(self.runtime, self.name)
        if self.image is not None:
            validate_image(self.image)
            for option in self.options:
                validate_option(option)
        elif self.name is None:
            raise ValueError("name a container, or create one with --image")
        elif self.remove:
            raise ValueError(
                "--rm needs --image: an existing container is never removed"
            )
        elif self.options:
            raise ValueError(
                "--container-option needs --image: the options of an existing container "
                "cannot change"
            )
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

    def __init__(
        self,
        spec: ContainerSpec,
        *,
        connect_timeout: float,
        persistent: bool = False,
        say: Callable[[str], None] = lambda _message: None,
        warn: Callable[[str], None] = lambda _message: None,
    ) -> None:
        self.spec = spec
        self.connect_timeout = connect_timeout
        self.persistent = persistent
        self.say = say
        self.warn = warn
        self.process: asyncio.subprocess.Process | None = None
        self.runtime_dir: Path | None = None
        # OpenSSH only; the session removes both paths from its messages.
        self.control_path: Path | None = None
        self.account: Account | None = None
        self.system = ""
        self.python = False
        self.xdg_runtime_dir = ""
        self.program = Path(spec.runtime)
        # The real name of a new container is known once it exists.
        self.name = spec.name or ""
        # The ID replaces the name, which could move to another container.
        self.target = self.name
        self._lifecycle: ContainerLifecycle | None = None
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
            return [*argv, *(() if self.spec.runtime == LXC else user)]
        account = self.account
        if account is None:
            raise SSHError("connection_lost", "the container is not open")
        for name, value in self._environment().items():
            argv += ["--env", f"{name}={value}"]
        if self.spec.runtime == LXC:
            return [*argv, "--cwd", account.home]
        return [*argv, "--user", account.name, "--workdir", account.home]

    def _command(self, *, root: bool) -> list[str]:
        """Return what follows the options up to the shell inside."""
        if self.spec.runtime == LXC:
            return [self.target, "--", *(() if root else self.account_argv())]
        return [self.target]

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
        mode = "--mode=non-interactive" if self.spec.runtime == LXC else "--interactive"
        return [
            *(*self._exec(mode, root=root), *self._command(root=root)),
            *("/bin/sh", "-c"),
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
            ("--mode=interactive",)
            if self.spec.runtime == LXC
            else ("--interactive", "--tty")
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
        """Bring the container up if necessary, and open it once."""
        self.program = find_runtime(self.spec.runtime)
        self.runtime_dir = Path(tempfile.mkdtemp(prefix="elsewindow-container-"))
        if self.spec.runtime == DOCKER:
            await self._require_local_docker()
        elif self.spec.runtime == LXC:
            await self._require_local_lxd()
        self._lifecycle = ContainerLifecycle(
            self.spec.runtime, str(self.program), persistent=self.persistent
        )
        entered = await self._enter(self._lifecycle)
        if entered.started or entered.borrowed:
            await self._run_as_root(WAIT_FOR_SYSTEM, timeout=SYSTEM_TIMEOUT)
        await self._open_account(self._configured_user(entered.user))

    def _configured_user(self, value: str) -> str:
        """Return the container's own user, whose name the image can choose freely."""
        user = value.partition(":")[0]
        if user and not user.isdecimal() and self.spec.user is None:
            try:
                validate_ssh_user(user)
            except SSHError:
                raise SSHError(
                    "container_account_required",
                    f"{self.title()} names an invalid user of its own; select an account "
                    "with --user",
                ) from None
        return user

    async def _enter(self, lifecycle: ContainerLifecycle) -> Entered:
        spec = self.spec
        try:
            if spec.image is None:
                assert spec.name is not None
                entered = await lifecycle.use(spec.name)
            else:
                self.name = lifecycle.new_name(spec.name)
                self.say(f"creating {self.title()} from {spec.image}")
                entered = await lifecycle.create(
                    self.name, spec.image, spec.options, remove=spec.remove
                )
        except SSHError as error:
            raise self._explain(error) from None
        self.name = entered.name
        # LXD has no other address than the name.
        self.target = entered.name if spec.runtime == LXC else entered.identity
        if entered.created:
            self.say(
                f"created {self.title()}; "
                + (
                    "it will be removed when this session ends"
                    if spec.remove
                    else "once the application has started, it is kept and only stopped "
                    f"at the end. Start it again with --{spec.runtime} {self.name}"
                )
            )
        elif entered.started:
            self.say(
                f"started {self.title()}; it will be stopped when this session ends"
            )
        elif private_runtime() is None:
            self.warn(
                "XDG_RUNTIME_DIR is not a private directory, so other Elsewindow sessions "
                f"do not see this one. {self.title().capitalize()} can stop with them"
            )
        return entered

    async def _tool(
        self, *argv: str, timeout: float = COMMAND_TIMEOUT
    ) -> tuple[int, bytes, bytes]:
        """Run one short command of this machine; 124 means no answer in time."""
        process = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout)
        except TimeoutError:
            return 124, b"", b"no answer in time"
        finally:
            await stop_process(process)
        return process.returncode or 0, stdout, stderr

    async def _run_as_root(
        self, program: str, *arguments: str, timeout: float = COMMAND_TIMEOUT
    ) -> tuple[int, bytes, bytes]:
        words = shlex.join(("set", "--", *arguments)) if arguments else ":"
        return await self._tool(*self.root_argv(f"{words}\n{program}"), timeout=timeout)

    async def _require_local_lxd(self) -> None:
        """Refuse the LXD of another machine, which ``lxc remote switch`` selects."""
        status, name, _stderr = await self._tool(
            str(self.program), "remote", "get-default"
        )
        remote = name.decode(errors="replace").strip()
        if status == 0 and remote not in {"", "local"}:
            raise SSHError(
                "container_unavailable",
                f"the default LXD server is {_shown(remote)}, and only the local one is "
                "supported; select it with 'lxc remote switch local'",
            )

    async def _require_local_docker(self) -> None:
        """Refuse another machine's Docker, and Podman under Docker's name."""
        program = str(self.program)
        (
            (_status, version, _),
            (status, server, stderr),
            (_, context, _),
        ) = await asyncio.gather(
            self._tool(program, "--version"),
            self._tool(program, "version", "--format", "{{json .Server}}"),
            self._tool(
                *(program, "context", "inspect"),
                *("--format", "{{.Endpoints.docker.Host}}"),
            ),
        )
        if b"podman" in (version + server).lower():
            raise SSHError(
                "container_unavailable",
                "the docker command of this machine is Podman; use --podman",
            )
        address = context.decode(errors="replace").strip()
        if address and not address.startswith("unix://"):
            raise SSHError(
                "container_unavailable",
                "Docker runs on another machine or behind a network address; only the "
                "local one is supported. Check DOCKER_HOST and 'docker context ls'",
            )
        if status:
            raise self._failure(stderr)

    # The account

    async def _open_account(self, configured: str) -> None:
        """Open the container for its account; ask before creating a missing one."""
        named = self.spec.user
        user = named or configured
        if named is None and user in {"", "0", ROOT}:
            user = DEFAULT_ACCOUNT
        created = False
        while (status := await self._open(user)) is not None:
            if status == ROOT_ACCOUNT:
                if named is None and not created and user != DEFAULT_ACCOUNT:
                    user = DEFAULT_ACCOUNT
                    continue
                raise SSHError(
                    "container_account_required",
                    "Xpra cannot run applications of root; select another account of "
                    f"{self.title()} with --user",
                )
            if created:
                raise SSHError(
                    "container_failed", f"{self.title()} has no account {user} still"
                )
            user = await self._create_account(user)
            created = True

    async def _create_account(self, user: str) -> str:
        """Create the account with consent, or end with the command for it."""
        # An image can name a user by a number that has no entry.
        name, number = (DEFAULT_ACCOUNT, user) if user.isdecimal() else (user, "")
        enter = (
            f"lxc exec {self.name} --"
            if self.spec.runtime == LXC
            else f"{self.spec.runtime} exec --user 0 {self.name}"
        )
        command = " ".join(
            (
                *(enter, "useradd --create-home --shell /bin/bash"),
                *((f"--uid {number}",) if number else ()),
                shlex.quote(name),
            )
        )
        missing = f"{self.title()} has no account " + (
            f"with the number {number}" if number else name
        )
        numbers = (
            ", with your own user and group number if they are free"
            if self.spec.runtime == DOCKER and not number
            else ""
        )
        answer = await confirm(
            f"elsewindow: {missing}, which would run the application\n"
            f"Create the account {name} there{numbers}? It stays as long as the "
            "container. [y/N] "
        )
        if not answer:
            remedy = (
                f"create it: {command}"
                if self.spec.image is None
                else "agree to its creation in a terminal, or use an image that has it"
            )
            raise SSHError(
                "container_account_missing",
                f"{missing}; select an existing one with --user, or {remedy}",
            )
        own = (
            (str(os.getuid()), str(os.getgid()))
            if self.spec.runtime == DOCKER
            else ("", "")
        )
        status, _stdout, stderr = await self._run_as_root(
            CREATE_ACCOUNT, name, number, *own
        )
        if status == ACCOUNT_TAKEN:
            raise SSHError(
                "container_account_missing",
                f"{missing}, and its account {name} has another one; select an account "
                "with --user",
            )
        if status:
            reason = "it has no useradd" if status == NO_USERADD else _printable(stderr)
            raise SSHError(
                "container_failed",
                f"cannot create the account {name} in {self.title()}: {reason}",
            )
        self.say(f"created the account {name} in {self.title()}")
        return name

    async def _open(self, user: str) -> int | None:
        """Open the container for this account, or return why it cannot serve."""
        try:
            async with asyncio.timeout(self.connect_timeout):
                return await self._open_keeper(user)
        except TimeoutError:
            raise SSHError(
                "container_failed", f"{self.title()} did not answer in time"
            ) from None

    async def _open_keeper(self, user: str) -> int | None:
        self._stderr = BoundedTail()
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
            if status in {NO_ACCOUNT, ROOT_ACCOUNT}:
                return status
            raise self._failure(self._stderr.data)
        greeting = parse_greeting(line)
        self.account = greeting.account
        self.system = greeting.system
        self.python = greeting.python
        self.xdg_runtime_dir = f"/run/elsewindow/{self.account.uid}"
        return None

    async def require_application(
        self, application: str, environment: Mapping[str, str]
    ) -> None:
        """Find the application as its account will, before anything is installed."""
        assert self.account is not None
        words = [f"{name}={value}" for name, value in environment.items()]
        program = shlex.join(
            ("env", *words, "/bin/sh", "-c", FIND_APPLICATION, "sh", application)
        )
        status, _stdout, stderr = await self._tool(*self.command_argv(program))
        await self.ensure_ready()
        if status == NO_APPLICATION:
            remedy = (
                "install the application there first"
                if self.spec.image is None
                else "use an image that has the application"
            )
            raise SSHError(
                "application_missing",
                f"{self.title()} has no {_shown(application)} that its account "
                f"{self.account.name} can run; {remedy}",
            )
        if status:
            raise SSHError(
                "container_failed",
                f"cannot look for the application in {self.title()}: "
                f"{_printable(stderr) or f'status {status}'}",
            )

    def application_started(self) -> None:
        """Keep a new container after the session, unless it is temporary."""
        if self._lifecycle is not None:
            self._lifecycle.keep()

    async def _read_errors(self, stream: asyncio.StreamReader) -> None:
        while chunk := await stream.read(4096):
            self._stderr.append(chunk)

    def title(self) -> str:
        return f"the {TITLES[self.spec.runtime]} container {self.name}"

    def _explain(self, error: SSHError) -> SSHError:
        """Turn the guard's short reason into the next step."""
        title, runtime = self.title(), self.spec.runtime
        detail = error.message
        if error.code == "absent":
            return SSHError(
                "container_unavailable",
                f"{title} does not exist; --image IMAGE creates it",
            )
        if error.code == "unknown":
            return self._failure(detail.encode())
        if error.code == "container_exists":
            return SSHError(
                error.code,
                f"{title} exists already, and its image and options cannot change; use "
                f"it without --image, --rm and --container-option, or choose another "
                "name",
            )
        text = f"{title}: {detail}"
        if error.code == "container_create_failed":
            text = f"cannot create {title}: {detail}"
            if runtime == PODMAN and shutil.which("catatonit") is None:
                text += "; Podman needs the package catatonit for that"
        elif error.code == "container_start_failed":
            text = f"cannot start {title}: {detail}"
        return SSHError(error.code, text)

    def _failure(self, stderr: bytes) -> SSHError:
        lines = stderr.decode("utf-8", errors="replace").split("\n")
        entered = ENTERED in lines
        if entered:
            lines.remove(ENTERED)
        detail = _printable("\n".join(lines).encode())
        if entered:
            return SSHError(
                "container_failed",
                f"{self.title()} cannot prepare the session"
                + (f": {detail}" if detail else ""),
            )
        group = {LXC: "lxd", DOCKER: "docker"}.get(self.spec.runtime)
        if group is not None and re.search(
            "permission denied|not accessible", detail, re.IGNORECASE
        ):
            return SSHError(
                "container_unavailable",
                f"your account cannot use {TITLES[self.spec.runtime]}: {detail}. Join "
                f"its group with 'sudo usermod --append --groups {group} \"$USER\"' and "
                "log in again; this group is equivalent to root on this machine",
            )
        return SSHError(
            "container_unavailable",
            f"cannot enter {self.title()}" + (f": {detail}" if detail else ""),
        )

    async def ensure_ready(self) -> None:
        """Refuse to work on a container that has stopped since the start."""
        if self.process is None or self.process.returncode is not None:
            raise SSHError("connection_lost", self.lost_message)

    @property
    def lost_message(self) -> str:
        return f"{self.title()} stopped or closed the session"

    async def close(self) -> None:
        """End the session's own processes, and the container if it was started here."""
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
        if self._lifecycle is not None:
            lifecycle, self._lifecycle = self._lifecycle, None
            await self._leave(lifecycle)

    async def _leave(self, lifecycle: ContainerLifecycle) -> None:
        entered = lifecycle.entered
        end, reason = await lifecycle.close(
            lambda: self.say(
                f"{self.title()} is still used by another Elsewindow session; it will "
                "be stopped after that one"
            )
        )
        if end == "failed":
            self.warn(
                f"cannot stop or remove {self.title()}: {reason}; check it with: "
                f"{self.spec.runtime} stop {self.name}"
            )
        elif end == "removed":
            self.say(f"removed {self.title()}")
        elif end == "stopped" and entered is not None and entered.started:
            self.say(
                f"stopped {self.title()}"
                + (
                    f"; start it again with --{self.spec.runtime} {self.name}"
                    if entered.created
                    else ""
                )
            )


async def stop_process(process: asyncio.subprocess.Process) -> None:
    if process.returncode is None:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        await process.wait()


def _printable(raw: bytes) -> str:
    """Return the last part of an error message on one line."""
    return " ".join(
        "".join(item for item in line if item.isprintable()).strip()
        for line in raw.decode("utf-8", errors="replace").split("\n")
        if line.strip()
    )[-512:]


def _shown(text: str) -> str:
    return "".join(item if item.isprintable() else "?" for item in text)[:256]
