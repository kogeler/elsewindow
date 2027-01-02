# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Keep one equal release of the standalone Xpra on both hosts of a session."""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import signal
import sys
import threading
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from typing import Any, Protocol

from ssh_wrapper.errors import SSHError

from . import xpra_host, xpra_release
from .terminal import confirm, open_terminal

# The remote shell's status when it does not find the command.
SHELL_COMMAND_MISSING = 127
STATE_TIMEOUT = 60.0
# A slow line needs many minutes for a build; a stalled one ends much earlier.
DOWNLOAD_TIMEOUT = 3600.0
MAX_REPLY = 64 * 1024
# Why Elsewindow cannot install packages on a host, whatever the answer would be.
UNPRIVILEGED = {
    "none": "there is no sudo to install them; ask its administrator to run",
    "denied": "this account may not use sudo there; ask its administrator to run",
}
SUPPORTED = "Debian 13 and Ubuntu 26.04 on amd64 and arm64"


class Host(Protocol):
    """One end of the session, as far as this module needs it."""

    label: str
    role: str
    directory: str
    # Whether run_in_terminal is root already and needs no sudo.
    root: bool

    async def run(
        self, arguments: tuple[str, ...], timeout: float
    ) -> tuple[int, bytes, bytes]:
        """Run the host's Python with these arguments."""

    async def run_in_terminal(self, commands: tuple[tuple[str, ...], ...]) -> int:
        """Run commands that may ask for a password; stop at the last status."""


def terminal() -> int:
    """Open the terminal in which sudo asks for a password."""
    try:
        return open_terminal()
    except OSError as error:
        raise SSHError(
            "terminal_required", "asking for permission needs a terminal"
        ) from error


class LocalHost:
    """The client itself, through the Python that runs Elsewindow."""

    label = "local"
    role = "client"
    root = False

    def __init__(self, directory: str) -> None:
        self.directory = directory

    async def run(
        self, arguments: tuple[str, ...], timeout: float
    ) -> tuple[int, bytes, bytes]:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            *arguments,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(), timeout=timeout
            )
        except TimeoutError:
            raise SSHError(
                "xpra_setup_failed", "the local Xpra setup took too long"
            ) from None
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGTERM)
                await process.wait()
        return process.returncode or 0, stdout, stderr

    async def run_in_terminal(self, commands: tuple[tuple[str, ...], ...]) -> int:
        status = 0
        for command in commands:
            descriptor = terminal()
            try:
                os.set_blocking(descriptor, True)
                # In this session: sudo reads the password from its terminal.
                process = await asyncio.create_subprocess_exec(
                    *command, stdin=descriptor, stdout=descriptor, stderr=descriptor
                )
                try:
                    status = await process.wait()
                finally:
                    # The terminal interrupts it too; never leave APT half done.
                    if process.returncode is None:
                        await process.wait()
            finally:
                os.close(descriptor)
        return status


class MuxHost:
    """The remote account, through the owned SSH master or the container."""

    label = "remote"
    role = "server"

    def __init__(
        self,
        directory: str,
        mux: Callable[[str, float], Awaitable[tuple[int, bytes, bytes]]],
        interactive: Callable[[str], Awaitable[int]],
        *,
        root: bool = False,
    ) -> None:
        self.directory = directory
        self.root = root
        self._mux = mux
        self._interactive = interactive

    async def run(
        self, arguments: tuple[str, ...], timeout: float
    ) -> tuple[int, bytes, bytes]:
        result = await self._mux(shlex.join(("python3", *arguments)), timeout)
        if result[0] == SHELL_COMMAND_MISSING:
            raise SSHError(
                "missing_dependency",
                "the remote account cannot start python3; install python3 on the "
                "remote host",
            )
        return result

    async def run_in_terminal(self, commands: tuple[tuple[str, ...], ...]) -> int:
        return await self._interactive("; ".join(map(shlex.join, commands)))


async def _in_background[Result](operation: Callable[[], Result]) -> Result:
    """Run a blocking request that must not hold up an interrupted session."""
    loop = asyncio.get_running_loop()
    future: asyncio.Future[Result] = loop.create_future()

    def deliver(result: Result | None, error: Exception | None) -> None:
        if future.done():
            return
        if error is not None:
            future.set_exception(error)
        else:
            future.set_result(result)  # type: ignore[arg-type]

    def work() -> None:
        result, failure = None, None
        try:
            result = operation()
        except Exception as error:  # noqa: BLE001 - it is raised in the caller.
            failure = error
        with suppress(RuntimeError):  # the session may have ended meanwhile
            loop.call_soon_threadsafe(deliver, result, failure)

    threading.Thread(target=work, daemon=True).start()
    return await future


async def call(host: Host, action: str, timeout: float, **request: Any) -> Any:
    """Run one action of the shared host source and return its checked reply."""
    status, stdout, _stderr = await host.run(
        xpra_host.command(action, {"directory": host.directory, **request}), timeout
    )
    try:
        reply = json.loads(stdout) if len(stdout) <= MAX_REPLY else None
    except (ValueError, UnicodeDecodeError):
        reply = None
    if not isinstance(reply, dict):
        raise SSHError(
            "xpra_setup_failed",
            f"the {host.label} host did not answer the Xpra {action} request",
        )
    error = reply.get("error")
    if status or error is not None:
        detail = str(error or "unknown failure")
        detail = "".join(item if item.isprintable() else " " for item in detail)
        raise SSHError("xpra_setup_failed", f"{host.label} host: {detail[:1024]}")
    return reply


async def describe_host(host: Host) -> Any:
    return await call(host, "state", STATE_TIMEOUT, role=host.role)


async def find_privilege(host: Host) -> str:
    """Return how packages get installed there: as root, with sudo, or not at all."""
    if host.root:
        return "root"
    reply = await call(host, "privilege", STATE_TIMEOUT)
    value = reply.get("privilege")
    if value not in {"root", "sudo", *UNPRIVILEGED}:
        raise SSHError("xpra_setup_failed", f"invalid state of the {host.label} host")
    return str(value)


async def provide_python(
    system: str, run_in_terminal: Callable[[str], Awaitable[int]]
) -> None:
    """Install the Python of a bare container, which every later step needs."""
    if system not in xpra_host.SYSTEMS.values():
        raise SSHError(
            "xpra_unsupported_system",
            f"the container has no python3 and is not a supported system: Elsewindow "
            f"supports only {SUPPORTED}",
        )
    commands = " && ".join(
        map(shlex.join, xpra_host.package_commands(("python3",), root=True))
    )
    answer = await confirm(
        "elsewindow: the container has no python3, which Elsewindow needs there\n"
        "Install it in the container with APT now? [y/N] "
    )
    if not answer:
        raise SSHError(
            "missing_dependency",
            "the container has no python3; install it there as root, or start "
            "Elsewindow from a terminal and agree: apt-get install "
            "--no-install-recommends python3",
        )
    if await run_in_terminal(commands) != 0:
        raise SSHError(
            "missing_dependency", "APT did not install python3 in the container"
        )


def _known_packages(host: Host, state: Mapping[str, Any], name: str) -> tuple[str, ...]:
    """Take only packages of our own list from a remote reply."""
    if state.get("architecture") not in xpra_host.HARDWARE_VIDEO_PACKAGES:
        return ()
    required, optional = xpra_host.packages(host.role, state["architecture"])
    reported = state.get(name)
    if not isinstance(reported, list):
        raise SSHError("xpra_setup_failed", f"invalid state of the {host.label} host")
    return tuple(
        item
        for item in (required if name == "missing" else optional)
        if item in reported
    )


def _need(host: Host, missing: tuple[str, ...], optional: tuple[str, ...]) -> str:
    """Name the packages of a host, and what is lost without each kind."""
    needs = []
    if missing:
        needs.append(
            f"Xpra cannot run on the {host.label} host without these system "
            f"packages: {' '.join(missing)}"
        )
    if optional:
        needs.append(
            f"some Elsewindow features need more packages on the {host.label} host: "
            f"{' '.join(optional)}"
        )
    return "; ".join(needs)


def _refusal(
    host: Host, missing: tuple[str, ...], optional: tuple[str, ...], reason: str
) -> str:
    """Say why packages are not installed, with the command that installs them."""
    return (
        f"{_need(host, missing, optional)}; {reason}: apt-get install "
        f"--no-install-recommends {' '.join((*missing, *optional))} (as root)"
    )


def usable_build(state: Mapping[str, Any]) -> dict[str, str] | None:
    """Return the host's build of the fork, unless it is for another system."""
    build = state.get("build")
    if not isinstance(build, dict) or any(
        not isinstance(build.get(name), str)
        for name in ("version", "system", "architecture", "sha256")
    ):
        return None
    if state.get("system") is not None and (
        build["system"] != state["system"]
        or build["architecture"] != state["architecture"]
    ):
        return None
    return build


def equal_builds(local: Mapping[str, Any], remote: Mapping[str, Any]) -> bool:
    """Whether both hosts run one release, and equal systems equal bytes."""
    first, second = usable_build(local), usable_build(remote)
    if first is None or second is None or first["version"] != second["version"]:
        return False
    same_file = all(first[name] == second[name] for name in ("system", "architecture"))
    return not same_file or first["sha256"] == second["sha256"]


def _describe(state: Mapping[str, Any]) -> str:
    build = usable_build(state)
    if build is not None:
        return build["version"]
    return "not a usable build of the Xpra fork" if state.get("present") else "none"


class Provisioner:
    """Decide once per start what both hosts need, then change them together."""

    def __init__(
        self,
        local: Host,
        remote: Host,
        *,
        upgrade: str | None,
        say: Callable[[str], None],
        warn: Callable[[str], None],
        running_sessions: Callable[[], Awaitable[tuple[str, ...]]],
        stop_sessions: Callable[[], Awaitable[None]],
        audio: bool = False,
    ) -> None:
        self.hosts = (local, remote)
        self.upgrade = upgrade
        self.say = say
        self.warn = warn
        self.running_sessions = running_sessions
        self.stop_sessions = stop_sessions
        self.audio = audio
        # The releases of both hosts once this has run.
        self.versions: tuple[str, ...] = ()
        self._release: xpra_release.ForkRelease | None = None
        self._privileges: dict[str, str] = {}

    async def run(self) -> None:
        states = [await describe_host(host) for host in self.hosts]
        current = equal_builds(*states) and (
            self.upgrade is None or self.upgrade == states[0]["build"]["version"]
        )
        # Neither the network nor a password is of use when one host can have
        # no build at all.
        if not current:
            for host, state in zip(self.hosts, states, strict=True):
                if state.get("system") is None or state.get("architecture") is None:
                    raise SSHError(
                        "xpra_unsupported_system",
                        f"Elsewindow cannot install Xpra on the {host.label} host: it "
                        f"supports only {SUPPORTED}",
                    )
        # Nor is a question about one host when the other one cannot be helped.
        for host, state in zip(self.hosts, states, strict=True):
            missing = _known_packages(host, state, "missing")
            if missing and (reason := UNPRIVILEGED.get(await self._privilege(host))):
                optional = _known_packages(host, state, "optional")
                raise SSHError(
                    "xpra_packages_missing", _refusal(host, missing, optional, reason)
                )
        # Before any other question: the answer decides what gets installed.
        targets = [] if current else await self._targets(states)
        for host, state in zip(self.hosts, states, strict=True):
            await self._provide_packages(host, state, installing=host in targets)
        if targets:
            await self._install(states, targets)
        self.versions = tuple(
            self._release.version
            if host in targets and self._release is not None
            else (usable_build(state) or {}).get("version", "")
            for host, state in zip(self.hosts, states, strict=True)
        )

    async def _privilege(self, host: Host) -> str:
        """Ask a host only when it lacks something: a refusing sudo may log that."""
        if host.label not in self._privileges:
            self._privileges[host.label] = await find_privilege(host)
        return self._privileges[host.label]

    async def _targets(self, states: list[Mapping[str, Any]]) -> list[Host]:
        """Return the hosts to update; running sessions are not ended unasked."""
        everything = list(self.hosts)
        if self.upgrade is not None:
            return everything
        running = await self.running_sessions()
        if not running:
            return everything
        assets = await self._assets(states)
        local, remote = states
        if (usable_build(remote) or {}).get("sha256") == assets[1].sha256:
            return everything  # only the client changes
        assert self._release is not None
        versions = f"(local: {_describe(local)}; remote: {_describe(remote)})"
        names = ", ".join(running)
        if await confirm(
            f"elsewindow: the Xpra releases of both hosts differ {versions}, and a "
            "session between different releases is not guaranteed to work.\n"
            f"The update of both to {self._release.version} stops the persistent "
            f"sessions on the remote host, with their applications: {names}\n"
            "Update now? Otherwise Elsewindow tries to connect as they are. [y/N] "
        ):
            return everything
        if usable_build(remote) is None:
            raise SSHError(
                "xpra_update_declined",
                "the remote host has no usable Xpra to connect to, and it was not "
                f"replaced because that stops the persistent sessions: {names}; "
                "answer y in a terminal, or pass --xpra-upgrade",
            )
        self.warn(
            f"the Xpra releases of both hosts differ {versions}; the remote one stays "
            f"because of the persistent sessions: {names}. This session is not "
            "guaranteed to work; --xpra-upgrade updates both hosts."
        )
        return [] if usable_build(local) is not None else [self.hosts[0]]

    async def _provide_packages(
        self, host: Host, state: Mapping[str, Any], *, installing: bool
    ) -> None:
        missing = _known_packages(host, state, "missing")
        optional = _known_packages(host, state, "optional")
        if not installing and not missing:
            # Sound was asked for now, unlike the other optional features.
            wanted = (xpra_host.AUDIO_PACKAGE,) if self.audio else ()
            optional = tuple(name for name in optional if name in wanted)
        if not missing and not optional:
            return
        privilege = await self._privilege(host)
        refusal = UNPRIVILEGED.get(privilege)
        if refusal is None:
            answer = await confirm(
                f"elsewindow: {_need(host, missing, optional)}\n"
                f"Install them on the {host.label} host with APT now? [y/N] "
            )
            if answer is None:
                refusal = (
                    "installing them needs an answer from a terminal; start "
                    "Elsewindow from one, or run"
                )
            elif not answer:
                refusal = "their installation was declined; to install them, run"
        if refusal is None:
            await host.run_in_terminal(
                xpra_host.package_commands(
                    (*missing, *optional), root=privilege == "root"
                )
            )
            # APT's own status says less than what is installed afterwards.
            after = await describe_host(host)
            missing = _known_packages(host, after, "missing")
            optional = tuple(
                name
                for name in _known_packages(host, after, "optional")
                if name in optional
            )
            if not missing and not optional:
                self.say(f"installed the system packages of the {host.label} host")
                return
            refusal = "APT did not install all of them; run"
        message = _refusal(host, missing, optional, refusal)
        if missing:
            raise SSHError("xpra_packages_missing", message)
        self.warn(f"{message}. The session continues without these features.")

    async def _assets(
        self, states: list[Mapping[str, Any]]
    ) -> list[xpra_release.ReleaseAsset]:
        """Return the files of the wanted release, which is resolved only once."""
        try:
            if self._release is None:
                self._release = await _in_background(self._resolve)
            return [
                self._release.executable(state["system"], state["architecture"])
                for state in states
            ]
        except xpra_release.ReleaseError as error:
            raise SSHError("xpra_release_unavailable", str(error)) from error

    async def _install(
        self, states: list[Mapping[str, Any]], targets: list[Host]
    ) -> None:
        local, remote = states
        assets = await self._assets(states)
        release = self._release
        assert release is not None
        pending = [
            (host, asset)
            for host, state, asset in zip(self.hosts, states, assets, strict=True)
            if host in targets
            and (usable_build(state) or {}).get("sha256") != asset.sha256
        ]
        if not pending:
            return
        self.say(
            f"installing Xpra {release.version} on the "
            f"{' and the '.join(host.label for host, _asset in pending)} host "
            f"(local: {_describe(local)}; remote: {_describe(remote)}); downloading "
            f"{sum(asset.size for _host, asset in pending) / 1e6:.0f} MB, "
            "which can take several minutes"
        )
        try:
            await self._stage(pending)
            # The remote host first: it is the one that can still refuse.
            for host, asset in reversed(pending):
                if host.role == "server":
                    await self.stop_sessions()
                await call(host, "commit", STATE_TIMEOUT, sha256=asset.sha256)
        except SSHError:
            for host, asset in pending:
                try:
                    await call(host, "discard", STATE_TIMEOUT, sha256=asset.sha256)
                except SSHError:
                    pass  # the first failure says what happened
            raise
        self.say(
            f"Xpra {release.version} is installed on the "
            f"{' and the '.join(host.label for host in targets)} host"
        )

    def _resolve(self) -> xpra_release.ForkRelease:
        api = xpra_release.GitHubApi(token=os.environ.get("GITHUB_TOKEN") or None)
        return xpra_release.resolve_release(api, self.upgrade or xpra_release.LATEST)

    @staticmethod
    async def _stage(
        pending: list[tuple[Host, xpra_release.ReleaseAsset]],
    ) -> None:
        """Download for all hosts at once; the first failure ends the others."""
        tasks = [
            asyncio.create_task(
                call(host, "stage", DOWNLOAD_TIMEOUT, asset=asset.request())
            )
            for host, asset in pending
        ]
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
