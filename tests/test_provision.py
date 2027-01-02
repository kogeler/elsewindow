# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Both hosts of a session get one equal release of Xpra."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import pty
from collections.abc import Callable
from typing import Any

import pytest
from ssh_wrapper.errors import SSHError

from elsewindow import provision, terminal, xpra_host, xpra_release
from tests.test_xpra_release import Api, release_value

OLD, PINNED, NEWEST = "8.0-r1-1", "8.0-r1-2", "8.0-r1-3"
RELEASES = {
    version: xpra_release.parse_release(
        release_value(version, f"2026-08-0{day}T00:00:00Z")
    )
    for day, version in enumerate((OLD, PINNED, NEWEST), 1)
}


class FakeHost:
    """Answer the actions of ``xpra_host`` from one simulated account."""

    def __init__(self, role: str, system: str | None, version: str | None) -> None:
        self.role = role
        self.label = "local" if role == "client" else "remote"
        self.directory = "~/.local/bin"
        self.root = False
        self.system = system
        self.architecture: str | None = "amd64"
        self.sha256 = None if version is None else self.digest(version)
        self.version = version
        self.present = version is not None
        self.missing: list[str] = []
        self.optional: list[str] = []
        self.privilege = "sudo"
        self.staged: str | None = None
        self.actions: list[str] = []
        self.commands: list[tuple[str, ...]] = []
        self.fail: str | None = None
        self.apt_works = True

    def digest(self, version: str) -> str:
        return RELEASES[version].executable(self.system or "debian-13", "amd64").sha256

    async def run(
        self, arguments: tuple[str, ...], _timeout: float
    ) -> tuple[int, bytes, bytes]:
        action = arguments[-2]
        request = json.loads(base64.b64decode(arguments[-1]))
        assert request["directory"] == self.directory
        self.actions.append(action)
        await asyncio.sleep(0)
        if self.fail == action:
            return 1, json.dumps({"error": f"no {action}\x1b"}).encode(), b""
        reply: dict[str, Any] = {}
        if action == "state":
            assert request["role"] == self.role
            reply = {
                "system": self.system,
                "architecture": self.architecture,
                "path": "/home/user/.local/bin/xpra",
                "present": self.present,
                "build": None
                if self.version is None
                else {
                    "version": self.version,
                    "system": self.system or "debian-13",
                    "architecture": "amd64",
                    "sha256": self.sha256,
                },
                "missing": self.missing,
                "optional": self.optional,
            }
        elif action == "privilege":
            reply = {"privilege": self.privilege}
        elif action == "stage":
            self.staged = request["asset"]["sha256"]
        elif action == "commit":
            assert request["sha256"] == self.staged
            self.sha256, self.staged = self.staged, None
            self.version = next(
                name for name in RELEASES if self.digest(name) == self.sha256
            )
        elif action == "discard":
            self.staged = None
        return 0, json.dumps(reply).encode(), b""

    async def run_in_terminal(self, commands: tuple[tuple[str, ...], ...]) -> int:
        self.commands.extend(commands)
        if self.apt_works:
            self.missing, self.optional = [], []
        return 0


class Pair:
    """A client on Debian and a server on Ubuntu."""

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, client: str | None, server: str | None
    ) -> None:
        self.client = FakeHost("client", "debian-13", client)
        self.server = FakeHost("server", "ubuntu-26.04", server)
        self.said: list[str] = []
        self.warned: list[str] = []
        self.questions: list[str] = []
        self.requests = 0
        self.answer: bool | None = True
        self.stopped_at: list[str | None] = []
        self.running: tuple[str, ...] = ()
        self.offline = False
        self.audio = False

        def api(**_options: Any) -> Api:
            self.requests += 1
            return Api(
                *(
                    release_value(name, item.published_at)
                    for name, item in RELEASES.items()
                    if not self.offline
                )
            )

        async def confirm(prompt: str) -> bool | None:
            self.questions.append(prompt)
            return self.answer

        monkeypatch.setattr(provision.xpra_release, "GitHubApi", api)
        monkeypatch.setattr(provision, "confirm", confirm)

    async def sessions(self) -> tuple[str, ...]:
        return self.running

    async def stop(self) -> None:
        self.stopped_at.append(self.server.version)

    def run(self, upgrade: str | None = None) -> None:
        provisioner = provision.Provisioner(
            self.client,
            self.server,
            upgrade=upgrade,
            say=self.said.append,
            warn=self.warned.append,
            running_sessions=self.sessions,
            stop_sessions=self.stop,
            audio=self.audio,
        )
        asyncio.run(provisioner.run())
        # What the session decides by is what the hosts have now.
        assert provisioner.versions == tuple(item or "" for item in self.versions)

    @property
    def versions(self) -> tuple[str | None, str | None]:
        return self.client.version, self.server.version


MakePair = Callable[..., Pair]


@pytest.fixture
def pair(monkeypatch: pytest.MonkeyPatch) -> MakePair:
    return lambda client, server: Pair(monkeypatch, client, server)


def test_equal_builds_need_neither_the_network_nor_a_change(pair: MakePair) -> None:
    hosts = pair(OLD, OLD)
    hosts.run()
    # The named release is already on both hosts.
    hosts.run(OLD)
    assert hosts.versions == (OLD, OLD)
    assert hosts.requests == 0 and hosts.stopped_at == [] and hosts.said == []
    assert set(hosts.client.actions + hosts.server.actions) == {"state"}


@pytest.mark.parametrize(
    ("client", "server"),
    ((None, None), (OLD, None), (None, OLD), (OLD, PINNED), (PINNED, OLD)),
)
def test_a_missing_or_different_build_brings_the_newest_to_both(
    client: str | None, server: str | None, pair: MakePair
) -> None:
    hosts = pair(client, server)
    hosts.run()
    assert hosts.versions == (NEWEST, NEWEST)
    assert hosts.requests == 1
    # Sessions stop only after every download, and before the remote file changes.
    assert hosts.stopped_at == [server]
    assert "local and the remote host" in hosts.said[0]


@pytest.mark.parametrize(
    ("upgrade", "expected"), (("latest", NEWEST), (PINNED, PINNED), (OLD, OLD))
)
def test_an_upgrade_selects_the_release_for_both(
    upgrade: str, expected: str, pair: MakePair
) -> None:
    for version in (OLD, NEWEST):
        hosts = pair(version, version)
        hosts.run(upgrade)
        assert hosts.versions == (expected, expected)


def test_a_host_that_has_the_release_stays_untouched(pair: MakePair) -> None:
    hosts = pair(OLD, NEWEST)
    hosts.run()
    assert hosts.versions == (NEWEST, NEWEST)
    assert hosts.server.actions == ["state"] and hosts.stopped_at == []


def test_equal_systems_must_have_equal_bytes(pair: MakePair) -> None:
    hosts = pair(NEWEST, NEWEST)
    hosts.server.system = "debian-13"
    hosts.server.sha256 = "f" * 64
    hosts.run()
    assert hosts.server.sha256 == hosts.client.sha256
    assert hosts.client.actions == ["state"]


def test_a_build_for_another_system_or_another_program_is_replaced(
    pair: MakePair,
) -> None:
    hosts = pair(NEWEST, None)
    hosts.server.present = True
    hosts.run()
    assert hosts.versions == (NEWEST, NEWEST)
    assert "remote: not a usable build" in hosts.said[0]
    build = {"version": OLD, "system": "debian-13", "architecture": "amd64"}
    state = {"system": "ubuntu-26.04", "architecture": "amd64"}
    assert provision.usable_build(state | {"build": build | {"sha256": "a"}}) is None
    assert provision.usable_build(state | {"build": build}) is None


def test_running_sessions_end_only_with_consent(pair: MakePair) -> None:
    hosts = pair(PINNED, OLD)
    hosts.running = ("editor", "player")
    hosts.run()
    (question,) = hosts.questions
    for part in (f"local: {PINNED}", f"remote: {OLD}", NEWEST, "editor, player"):
        assert part in question
    assert hosts.versions == (NEWEST, NEWEST) and hosts.stopped_at == [OLD]
    assert hosts.requests == 1


@pytest.mark.parametrize("answer", (False, None))
def test_without_consent_the_session_tries_the_different_releases(
    answer: bool | None, pair: MakePair
) -> None:
    hosts = pair(PINNED, OLD)
    hosts.running, hosts.answer = ("editor",), answer
    hosts.client.optional = ["libyuv0"]
    hosts.run()
    assert hosts.versions == (PINNED, OLD) and hosts.stopped_at == []
    # Nothing is installed, so optional packages are no question either.
    assert len(hosts.questions) == 1 and "not guaranteed" in hosts.warned[0]
    assert set(hosts.client.actions + hosts.server.actions) == {"state"}

    # A client without any Xpra still needs one; the remote host stays as it is.
    hosts = pair(None, OLD)
    hosts.running, hosts.answer = ("editor",), answer
    hosts.run()
    assert hosts.versions == (NEWEST, OLD) and hosts.stopped_at == []
    assert "installed on the local host" in hosts.said[-1]

    # There is nothing to connect to without a usable remote one.
    hosts = pair(PINNED, None)
    hosts.running, hosts.answer = ("editor",), answer
    with pytest.raises(SSHError, match="--xpra-upgrade") as raised:
        hosts.run()
    assert raised.value.code == "xpra_update_declined"
    assert hosts.versions == (PINNED, None) and hosts.stopped_at == []


def test_no_question_when_no_session_would_end(pair: MakePair) -> None:
    # Only the client is behind.
    hosts = pair(OLD, NEWEST)
    hosts.running = ("editor",)
    hosts.run()
    assert hosts.versions == (NEWEST, NEWEST)
    # An explicit upgrade is the consent.
    other = pair(OLD, OLD)
    other.running = ("editor",)
    other.run("latest")
    assert other.versions == (NEWEST, NEWEST) and other.stopped_at == [OLD]
    assert hosts.questions == other.questions == []


@pytest.mark.parametrize("side", ("client", "server"))
def test_a_failed_download_changes_no_host(side: str, pair: MakePair) -> None:
    hosts = pair(OLD, PINNED)
    getattr(hosts, side).fail = "stage"
    with pytest.raises(SSHError, match="host: no stage $") as raised:
        hosts.run()
    assert raised.value.code == "xpra_setup_failed"
    assert hosts.versions == (OLD, PINNED)
    assert (hosts.client.staged, hosts.server.staged) == (None, None)
    assert hosts.stopped_at == []


def test_an_unreachable_or_missing_release_is_an_error(pair: MakePair) -> None:
    hosts = pair(OLD, None)
    hosts.offline = True
    with pytest.raises(SSHError) as raised:
        hosts.run()
    assert raised.value.code == "xpra_release_unavailable"
    assert hosts.versions == (OLD, None)


def test_an_unsupported_system_runs_equal_builds_but_gets_none(pair: MakePair) -> None:
    hosts = pair(OLD, OLD)
    hosts.client.system = None
    hosts.run()
    hosts.server.version = None
    with pytest.raises(
        SSHError, match="cannot install Xpra on the local host"
    ) as raised:
        hosts.run()
    assert raised.value.code == "xpra_unsupported_system"
    assert hosts.requests == 0


# Packages ----------------------------------------------------------------------


def test_missing_packages_are_installed_with_consent(pair: MakePair) -> None:
    hosts = pair(OLD, OLD)
    hosts.server.missing = ["libgles2", "--unknown"]
    hosts.server.optional = ["libyuv0"]
    hosts.run()
    # What the session cannot do without is told apart from what it can.
    assert "system packages: libgles2;" in hosts.questions[0]
    assert (
        "features need more packages on the remote host: libyuv0"
        in (hosts.questions[0])
    )
    install = hosts.server.commands[1]
    # Only names of our own list ever reach a command.
    assert install[0] == xpra_host.SUDO and install[-2:] == ("libgles2", "libyuv0")
    assert "--unknown" not in install
    assert hosts.client.commands == []


@pytest.mark.parametrize("container", [False, True])
def test_root_needs_no_sudo(container: bool, pair: MakePair) -> None:
    hosts = pair(OLD, OLD)
    hosts.server.missing = ["libgles2"]
    # The account of a container has no rights, and does not need any.
    hosts.server.root = container
    hosts.server.privilege = "none" if container else "root"
    hosts.run()
    assert hosts.server.commands
    assert ("privilege" in hosts.server.actions) is not container
    assert all(xpra_host.SUDO not in command for command in hosts.server.commands)


@pytest.mark.parametrize(
    ("privilege", "answer", "reason"),
    (
        ("none", True, "there is no sudo"),
        ("denied", True, "may not use sudo"),
        ("sudo", False, "declined"),
        ("sudo", None, "answer from a terminal"),
    ),
)
def test_without_required_packages_the_start_is_refused_with_the_list(
    privilege: str, answer: bool | None, reason: str, pair: MakePair
) -> None:
    hosts = pair(None, None)
    hosts.client.missing = ["libgl1"]
    hosts.client.optional = ["libyuv0"]
    hosts.client.privilege = privilege
    hosts.answer = answer
    with pytest.raises(SSHError, match=reason) as raised:
        hosts.run()
    assert raised.value.code == "xpra_packages_missing"
    assert "apt-get install --no-install-recommends libgl1 libyuv0" in str(
        raised.value.message
    )
    assert bool(hosts.questions) is (privilege == "sudo")
    # Nothing is downloaded for a session that cannot start.
    assert hosts.requests == 0 and hosts.versions == (None, None)


@pytest.mark.parametrize(
    ("privilege", "reason"), [("none", "no sudo"), ("denied", "may not use sudo")]
)
def test_a_server_without_sudo_is_refused_before_any_question(
    privilege: str, reason: str, pair: MakePair
) -> None:
    hosts = pair(None, None)
    hosts.client.missing = ["libgl1"]
    hosts.server.missing = ["libgles2"]
    hosts.server.privilege = privilege
    with pytest.raises(SSHError, match=f"remote host.*{reason}.*libgles2"):
        hosts.run()
    assert hosts.questions == [] and hosts.client.commands == []


def test_optional_packages_are_not_offered_without_the_right_to_install_them(
    pair: MakePair,
) -> None:
    hosts = pair(OLD, OLD)
    hosts.server.optional = ["libyuv0"]
    hosts.server.privilege = "denied"
    hosts.run("latest")
    assert hosts.questions == [] and hosts.server.commands == []
    assert "may not use sudo" in hosts.warned[0] and "libyuv0" in hosts.warned[0]
    assert hosts.versions == (NEWEST, NEWEST)


def test_an_unknown_privilege_is_refused(pair: MakePair) -> None:
    hosts = pair(OLD, OLD)
    hosts.server.missing = ["libgles2"]
    hosts.server.privilege = "anything"
    with pytest.raises(SSHError, match="invalid state"):
        hosts.run()
    assert hosts.questions == []


def test_a_failed_apt_run_names_what_is_still_missing(pair: MakePair) -> None:
    hosts = pair(OLD, OLD)
    hosts.server.missing = ["libgles2"]
    hosts.server.apt_works = False
    with pytest.raises(SSHError, match="APT did not install all.*libgles2"):
        hosts.run()


def test_optional_packages_are_offered_only_together_with_xpra(pair: MakePair) -> None:
    hosts = pair(OLD, OLD)
    hosts.server.optional = ["libyuv0"]
    hosts.answer = False
    hosts.run()
    assert hosts.questions == [] and hosts.warned == []
    hosts.run("latest")
    assert len(hosts.questions) == 1
    assert "continues without these features" in hosts.warned[0]
    assert hosts.versions == (NEWEST, NEWEST)


def test_sound_offers_only_its_own_package_to_equal_hosts(pair: MakePair) -> None:
    hosts = pair(OLD, OLD)
    hosts.server.optional = ["libpulse0", "libyuv0"]
    hosts.run()
    assert hosts.questions == []
    hosts.audio, hosts.answer = True, False
    hosts.run()
    assert "libpulse0" in hosts.questions[0] and "libyuv0" not in hosts.questions[0]
    assert "libpulse0" in hosts.warned[0]
    hosts.answer = True
    hosts.run()
    assert hosts.server.commands[-1][-1] == "libpulse0"
    hosts.run()
    assert len(hosts.questions) == 2


# Hosts -------------------------------------------------------------------------


def test_an_unreadable_reply_is_an_error(pair: MakePair) -> None:
    hosts = pair(OLD, OLD)

    async def garbled(*_arguments: Any) -> tuple[int, bytes, bytes]:
        return 0, b"Welcome!\n{}", b""

    hosts.server.run = garbled  # type: ignore[method-assign]
    with pytest.raises(SSHError, match="remote host did not answer"):
        hosts.run()


def test_the_remote_host_runs_the_source_with_its_own_python() -> None:
    programs: list[str] = []

    async def mux(program: str, _timeout: float) -> tuple[int, bytes, bytes]:
        programs.append(program)
        return provision.SHELL_COMMAND_MISSING, b"", b""

    async def interactive(program: str) -> int:
        programs.append(program)
        return 3

    host = provision.MuxHost("~/bin", mux, interactive)

    async def scenario() -> None:
        with pytest.raises(SSHError, match="install python3"):
            await host.run(("-c", "print('a b')"), 1)
        assert await host.run_in_terminal((("a", "x y"), ("b",))) == 3

    asyncio.run(scenario())
    assert programs == ["python3 -c 'print('\"'\"'a b'\"'\"')'", "a 'x y'; b"]


def test_the_local_host_runs_and_stops_its_own_process() -> None:
    host = provision.LocalHost("~/bin")

    async def scenario() -> None:
        assert await host.run(("-c", "print(7)"), 30) == (0, b"7\n", b"")
        with pytest.raises(SSHError, match="too long"):
            await host.run(("-c", "import time; time.sleep(60)"), 0.2)

    asyncio.run(asyncio.wait_for(scenario(), 40))


def test_local_commands_run_in_the_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    reader, writer = pty.openpty()
    monkeypatch.setattr(provision, "open_terminal", lambda: os.dup(writer))
    try:
        host = provision.LocalHost("~/bin")
        commands = (("/bin/false",), ("/bin/sh", "-c", "test -t 0 && echo seen"))
        assert asyncio.run(host.run_in_terminal(commands)) == 0
        assert b"seen" in os.read(reader, 1024)
    finally:
        os.close(reader)
        os.close(writer)


def test_no_terminal_is_no_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    def unavailable(*_arguments: Any) -> int:
        raise OSError("no controlling terminal")

    monkeypatch.setattr(terminal.os, "open", unavailable)
    assert asyncio.run(terminal.confirm("?")) is None
    with pytest.raises(SSHError) as raised:
        provision.terminal()
    assert raised.value.code == "terminal_required"
