# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Sessions in local containers, on stand-ins for ``podman`` and ``lxc``."""

from __future__ import annotations

import asyncio
import dataclasses
import os
import subprocess
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest
from ssh_wrapper.errors import SSHError

from elsewindow import cli, provision
from elsewindow.config import XpraConfig
from elsewindow.container import (
    ACCOUNT_TAKEN,
    CREATE_ACCOUNT,
    DOCKER,
    ENTERED,
    LXC,
    OUTSIDE_WITH_FILE,
    PODMAN,
    ContainerMaster,
    ContainerSpec,
    parse_greeting,
    validate_container,
)
from elsewindow.session import XpraSession
from tests.container_fixtures import RUNTIMES, Runtimes, install_runtimes
from tests.session_fixtures import install_programs, session_config


@pytest.fixture
def runtimes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Runtimes:
    return install_runtimes(tmp_path, monkeypatch)


def opened(
    runtime: str,
    check: Callable[[ContainerMaster], Awaitable[None]],
    *,
    name: str = "box",
    user: str | None = "app",
    timeout: float = 10.0,
) -> None:
    async def run() -> None:
        master = ContainerMaster(
            ContainerSpec(runtime, name, user), connect_timeout=timeout
        )
        try:
            await master.start()
            await check(master)
        finally:
            await master.close()
        assert master.process is None or master.process.returncode is not None
        assert master.runtime_dir is not None and not master.runtime_dir.exists()

    asyncio.run(run())


async def nothing(_master: ContainerMaster) -> None:
    return None


async def exchange(argv: list[str], data: bytes) -> tuple[int | None, bytes, bytes]:
    process = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate(data)
    return process.returncode, stdout, stderr


@pytest.mark.parametrize("runtime", RUNTIMES)
@pytest.mark.parametrize(
    "value", ["", "-t", "--user=0", "remote:box", "a/b", "a b", "a\n", "x" * 300]
)
def test_only_plain_names_are_containers(runtime: str, value: str) -> None:
    with pytest.raises(ValueError, match="name of one local container"):
        validate_container(runtime, value)


def test_a_container_specification_is_validated() -> None:
    assert ContainerSpec(PODMAN, "my_box.1", "app").name == "my_box.1"
    for arguments in ((LXC, "my_box"), (DOCKER, "b"), ("incus", "box"), (LXC, None)):
        with pytest.raises(ValueError):
            ContainerSpec(*arguments)
    with pytest.raises(SSHError):
        ContainerSpec(LXC, "box", "-l root")


@pytest.mark.parametrize("runtime", RUNTIMES)
def test_a_channel_carries_every_byte_and_the_status(
    runtime: str, runtimes: Runtimes
) -> None:
    data = bytes(range(256)) * 4096

    async def check(master: ContainerMaster) -> None:
        await master.ensure_ready()
        status, stdout, stderr = await exchange(
            master.command_argv("cat; echo 'a  b' >&2; exit 7"), data
        )
        assert (status, stdout, stderr) == (7, data, b"a  b\n")
        # Xpra puts its SSH options, a host and one program behind the wrapper.
        wrapper = str(master.create_mux_wrapper())
        status, stdout, _stderr = await exchange(
            [wrapper, "-T", runtime, "sh -c 'cat; echo \"x  y\"'"], b"\x00\xff"
        )
        assert (status, stdout) == (0, b"\x00\xffx  y\n")

    opened(runtime, check)
    assert runtimes.calls()


@pytest.mark.parametrize("runtime", [PODMAN, DOCKER])
def test_a_container_is_entered_by_its_id_and_as_the_account(
    runtime: str, runtimes: Runtimes, tmp_path: Path
) -> None:
    identity = (runtimes.get(runtime, "box") or {})["id"]

    async def check(master: ContainerMaster) -> None:
        argv = master.command_argv("true")
        assert "box" not in argv and identity in argv
        assert argv[argv.index("--user") + 1] == "app"
        assert argv[argv.index("--workdir") + 1] == str(tmp_path)
        assert "XDG_RUNTIME_DIR=/run/elsewindow/1000" in argv
        assert ("--preserve-fds=2" in argv) == (runtime == PODMAN)
        assert ("--interactive" in argv) == (runtime == DOCKER)
        master.use_login_runtime()
        assert "XDG_RUNTIME_DIR=/run/user/1000" in master.command_argv("true")
        terminal = master.root_terminal_argv("true")
        assert "--tty" in terminal
        assert terminal[terminal.index("--user") + 1] == "0"

    opened(runtime, check)
    assert "container" in runtimes.calls()


def test_lxd_gives_the_account_its_groups(runtimes: Runtimes) -> None:
    async def check(master: ContainerMaster) -> None:
        argv = master.command_argv("true")
        assert argv.index("box") < argv.index("--") < argv.index("--init-groups")
        assert "--reuid=1000" in argv and "--regid=1001" in argv
        assert "--mode=non-interactive" in argv
        root = master.root_argv("true")
        assert "--init-groups" not in root
        assert "--mode=interactive" in master.root_terminal_argv("true")

    opened(LXC, check)
    assert runtimes.calls()


@pytest.mark.parametrize("runtime", [PODMAN, DOCKER])
@pytest.mark.parametrize(
    ("configured", "expected"),
    [("1000:1000", "1000"), ("me", "me"), ("", "app"), ("root", "app"), ("0:0", "app")],
)
def test_the_account_of_the_container_applies_unless_it_is_root(
    runtime: str, configured: str, expected: str, runtimes: Runtimes
) -> None:
    runtimes.put(runtime, "box", user=configured)
    opened(runtime, nothing, user=None)
    assert f"set -- {expected}" in runtimes.calls()


@pytest.mark.parametrize(
    ("runtime", "name", "marker", "code", "text"),
    [
        (PODMAN, "absent", None, "container_unavailable", "--image IMAGE creates it"),
        (DOCKER, "absent", None, "container_unavailable", "--image IMAGE creates it"),
        (LXC, "absent", None, "container_unavailable", "--image IMAGE creates it"),
        (PODMAN, "box", "broken", "container_unavailable", "not running"),
        (DOCKER, "box", "denied", "container_unavailable", "--groups docker"),
        (LXC, "box", "denied", "container_unavailable", "--groups lxd"),
        (LXC, "box", "root", "container_account_required", "--user"),
        (LXC, "box", "silent", "container_failed", "in time"),
    ],
)
def test_a_container_that_cannot_be_entered_is_reported(
    runtime: str,
    name: str,
    marker: str | None,
    code: str,
    text: str,
    runtimes: Runtimes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("elsewindow.container.CLOSE_TIMEOUT", 0.1)
    if marker is not None:
        runtimes.mark(marker)
    with pytest.raises(SSHError) as caught:
        opened(runtime, nothing, name=name, timeout=1.0)
    assert caught.value.code == code
    assert text in caught.value.message


@pytest.mark.parametrize("runtime", RUNTIMES)
@pytest.mark.parametrize("answer", [True, False, None])
@pytest.mark.parametrize(
    ("named", "configured", "created", "command"),
    [
        ("me", "1000", "me", "useradd --create-home --shell /bin/bash me"),
        (None, "", "app", "useradd --create-home --shell /bin/bash app"),
        (None, "1007", "app", "--uid 1007 app"),
    ],
)
def test_a_missing_account_is_created_only_with_consent(
    runtime: str,
    answer: bool | None,
    named: str | None,
    configured: str,
    created: str,
    command: str,
    runtimes: Runtimes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prompts: list[str] = []

    async def confirm(prompt: str) -> bool | None:
        prompts.append(prompt)
        return answer

    monkeypatch.setattr("elsewindow.container.confirm", confirm)
    if runtime == LXC and configured == "1007":
        command = "--shell /bin/bash app"  # it configures no account
    runtimes.put(runtime, "box", user=configured)
    runtimes.mark("no-account")
    if answer:
        opened(runtime, nothing, user=named)
        assert f"set -- {created}" in runtimes.calls()
    else:
        with pytest.raises(SSHError) as caught:
            opened(runtime, nothing, user=named)
        assert caught.value.code == "container_account_missing"
        assert command in caught.value.message and "box" in caught.value.message
        assert not any("groupadd" in line for line in runtimes.calls())
    assert len(prompts) == 1 and f"account {created} " in prompts[0]


def test_only_docker_wishes_for_the_numbers_of_this_user(
    runtimes: Runtimes, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def confirm(_prompt: str) -> bool:
        return True

    monkeypatch.setattr("elsewindow.container.confirm", confirm)
    for runtime in RUNTIMES:
        runtimes.mark("no-account")
        opened(runtime, nothing)
    found = [line for line in runtimes.calls() if line.startswith("set -- app ")]
    own = f"set -- app '' {os.getuid()} {os.getgid()}"
    assert found == ["set -- app '' '' ''", own, "set -- app '' '' ''"]


@pytest.mark.parametrize(
    ("arguments", "existing", "expected"),
    [
        (("app", "", "", ""), (), ["--user-group -- app"]),
        (("app", "7", "", ""), (), ["--user-group --uid 7 -- app"]),
        (("app", "", "5", "6"), (), ["--gid 6 app", "--uid 5 --gid 6 -- app"]),
        (("app", "5", "5", "6"), (), ["--gid 6 app", "--uid 5 --gid 6 -- app"]),
        (("app", "7", "5", "6"), (), ["--user-group --uid 7 -- app"]),
        (("app", "", "5", "6"), ("5",), ["--user-group -- app"]),
        (("app", "", "5", "6"), ("6",), ["--user-group -- app"]),
        (("app", "", "", ""), ("app",), None),
    ],
)
def test_the_account_gets_its_numbers_only_if_they_are_free(
    arguments: tuple[str, ...],
    existing: tuple[str, ...],
    expected: list[str] | None,
    tmp_path: Path,
) -> None:
    script = "#!/bin/sh\n"
    (tmp_path / "getent").write_text(
        script + f'case " {" ".join(existing)} " in *" $2 "*) ;; *) exit 2;; esac\n'
    )
    for name in ("useradd", "groupadd"):
        (tmp_path / name).write_text(script + 'echo "$*"\n')
    for name in ("getent", "useradd", "groupadd"):
        (tmp_path / name).chmod(0o755)
    done = subprocess.run(
        ("/bin/sh", "-c", CREATE_ACCOUNT, "sh", *arguments),
        env={"PATH": str(tmp_path)},
        capture_output=True,
        text=True,
        check=False,
    )
    if expected is None:
        assert done.returncode == ACCOUNT_TAKEN and not done.stdout
        return
    assert done.returncode == 0, done.stderr
    lines = done.stdout.splitlines()
    assert len(lines) == len(expected)
    assert all(line.endswith(end) for line, end in zip(lines, expected, strict=True))


@pytest.mark.parametrize(
    ("variable", "value", "text"),
    [
        ("FAKE_VERSION", "podman version 5.7.0", "--podman"),
        ("DOCKER_HOST", "tcp://192.0.2.1:2375", "DOCKER_HOST"),
        ("DOCKER_HOST", "ssh://me@box", "DOCKER_HOST"),
    ],
)
def test_only_the_local_docker_is_used(
    variable: str,
    value: str,
    text: str,
    runtimes: Runtimes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(variable, value)
    with pytest.raises(SSHError, match=text):
        opened(DOCKER, nothing)
    assert "exec" not in runtimes.calls()


def test_only_the_local_lxd_is_used(
    runtimes: Runtimes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_REMOTE", "office")
    with pytest.raises(SSHError, match="lxc remote switch local"):
        opened(LXC, nothing)
    assert "exec" not in runtimes.calls()


def test_the_name_of_an_image_user_does_not_reach_the_terminal(
    runtimes: Runtimes,
) -> None:
    runtimes.put(DOCKER, "box", user="app\x1b[2J\nAgree? [y/N]")
    with pytest.raises(SSHError, match="invalid user") as caught:
        opened(DOCKER, nothing, user=None)
    assert "\x1b" not in caught.value.message
    opened(DOCKER, nothing, user="me")


def test_a_descriptor_can_have_any_number(tmp_path: Path) -> None:
    path = tmp_path / "file"
    path.write_text("content")
    for number in (3, 4, 5, 9):
        script = f'exec {number}<>"$0"; exec /bin/sh -c "$OUTSIDE" sh {number} "$@"'
        # The output of the program is descriptor 4 there.
        done = subprocess.run(
            ("/bin/sh", "-c", script, str(path), "/bin/sh", "-c", "cat <&5 >&4"),
            env={"OUTSIDE": OUTSIDE_WITH_FILE, "PATH": "/bin:/usr/bin"},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
        )
        assert done.stdout == b"content", (number, done.stderr)


def test_a_missing_application_is_named_before_any_change(
    runtimes: Runtimes, tmp_path: Path
) -> None:
    tool = tmp_path / "bin/tool"
    tool.parent.mkdir()
    tool.write_text("#!/bin/sh\n")
    tool.chmod(0o755)

    async def check(master: ContainerMaster) -> None:
        await master.require_application("sh", {})
        await master.require_application(str(tool), {})
        # The application's own PATH decides, as later for its start.
        await master.require_application("tool", {"PATH": f"{tool.parent}:/bin"})
        # The last ones are words of the shell and a directory.
        for absent in ("no-such-tool", "/no/such", "-v", "cd", "if", "/usr"):
            with pytest.raises(SSHError, match="install the application") as caught:
                await master.require_application(absent, {})
            assert caught.value.code == "application_missing"

    for runtime in RUNTIMES:
        opened(runtime, check)
    assert runtimes.calls()


def test_a_missing_permission_for_lxd_names_its_group() -> None:
    master = ContainerMaster(ContainerSpec(LXC, "box"), connect_timeout=1)
    denied = b"Error: dial unix /x/unix.socket: connect: permission denied\n"
    assert "--groups lxd" in master._failure(denied).message
    assert "--groups lxd" not in master._failure(b"Error: not found").message


def test_a_failure_inside_is_not_a_failure_to_enter() -> None:
    master = ContainerMaster(ContainerSpec(LXC, "box"), connect_timeout=1)
    failure = master._failure(f"{ENTERED}\nmkdir: Permission denied\n".encode())
    assert failure.code == "container_failed"
    assert "cannot prepare the session: mkdir: Permission denied" in failure.message
    assert "--groups lxd" not in failure.message and ENTERED not in failure.message


def test_a_missing_runtime_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", "/nonexistent")
    with pytest.raises(SSHError, match="not found on PATH: lxc"):
        opened(LXC, nothing)


def test_a_stopped_container_is_noticed(runtimes: Runtimes) -> None:
    async def check(master: ContainerMaster) -> None:
        assert master.process is not None
        master.process.kill()
        await master.process.wait()
        with pytest.raises(SSHError, match="stopped or closed the session"):
            await master.ensure_ready()

    opened(LXC, check)
    assert runtimes.calls()


@pytest.mark.parametrize(
    "line",
    [
        b"",
        b"\xff\n",
        b"motd\n",
        b"elsewindow-container yes s app:x:1:1::/home/app:/bin/sh",
        b"elsewindow-container maybe s app:x:1:1::/home/app:/bin/sh\n",
        b"elsewindow-container yes s root:x:0:0::/root:/bin/sh\n",
        b"elsewindow-container yes s app:x:-1:1::/home/app:/bin/sh\n",
        b"elsewindow-container yes s app:x:1:1::home:/bin/sh\n",
        b"elsewindow-container yes s app:x:1:1\n",
    ],
)
def test_an_invalid_description_is_refused(line: bytes) -> None:
    with pytest.raises(SSHError, match="invalid description"):
        parse_greeting(line)


def test_a_description_may_hold_spaces() -> None:
    greeting = parse_greeting(
        b"elsewindow-container no ubuntu-26.04 app:x:5:6:A B:/home/a b:\n"
    )
    assert greeting.account.home == "/home/a b"
    assert greeting.account.shell == "/bin/sh"
    assert (greeting.system, greeting.python) == ("ubuntu-26.04", False)


def configure(*argv: str) -> XpraConfig:
    args, _explicit = cli.parse_arguments(
        cli.build_parser(), [*argv, "--", "xterm"], {}
    )
    return XpraConfig.from_namespace(args)


@pytest.mark.parametrize("runtime", RUNTIMES)
def test_the_command_line_selects_a_container(
    runtime: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_programs(tmp_path, monkeypatch)
    config = configure(f"--{runtime}=box")
    assert config.connection == ContainerSpec(runtime, "box")
    assert config.authority_uri == f"ssh://{runtime}"
    assert configure(f"--{runtime}=box", "--user=app").connection == ContainerSpec(
        runtime, "box", "app"
    )


@pytest.mark.parametrize(
    ("argv", "text"),
    [
        (("--podman=box", "--port=2222"), "cannot be combined"),
        (("--lxc=box", "--transport=quic"), "--transport=ssh"),
        (("--docker=box", "--port=2222"), "cannot be combined"),
    ],
)
def test_a_container_takes_no_network_options(
    argv: tuple[str, ...],
    text: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_programs(tmp_path, monkeypatch)
    with pytest.raises(SSHError, match=text):
        configure(*argv)


def test_two_exported_targets_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_programs(tmp_path, monkeypatch)
    args, _explicit = cli.parse_arguments(
        cli.build_parser(),
        ["--", "xterm"],
        {"ELSEWINDOW_PODMAN": "box", "ELSEWINDOW_LXC": "box"},
    )
    with pytest.raises(SSHError, match="cannot be combined"):
        XpraConfig.from_namespace(args)


def test_an_explicit_container_drops_the_exported_host() -> None:
    args, _explicit = cli.parse_arguments(
        cli.build_parser(),
        ["--lxc=box", "--", "xterm"],
        {"ELSEWINDOW_SSH": "deploy@example", "ELSEWINDOW_USER": "other"},
    )
    assert (args.lxc, args.ssh, args.user) == ("box", None, None)


def test_a_session_uses_the_container_in_the_place_of_ssh(
    tmp_path: Path, runtimes: Runtimes
) -> None:
    session = XpraSession(
        dataclasses.replace(
            session_config(tmp_path), connection=ContainerSpec(LXC, "box", "app")
        )
    )
    try:
        assert isinstance(session.master, ContainerMaster)

        async def run() -> None:
            await session.master.start()
            try:
                assert await session._run_mux("printf ok") == (0, b"ok", b"")
                # The stand-in has no logind, so enabling linger fails there.
                with pytest.raises(SSHError) as caught:
                    await session._enable_linger("unused")
                assert caught.value.code == "persistent_linger_failed"
            finally:
                await session.master.close()

        asyncio.run(run())
    finally:
        session.journal.close()
    assert any("enable-linger 1000" in line for line in runtimes.calls())


@pytest.mark.parametrize(
    ("system", "answer", "status", "code"),
    [
        ("debian-13", True, 0, None),
        ("debian-13", True, 1, "missing_dependency"),
        ("debian-13", False, 0, "missing_dependency"),
        ("debian-13", None, 0, "missing_dependency"),
        ("fedora-43", True, 0, "xpra_unsupported_system"),
    ],
)
def test_a_container_without_python_gets_it_with_consent(
    system: str,
    answer: bool | None,
    status: int,
    code: str | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    programs: list[str] = []

    async def confirm(_prompt: str) -> bool | None:
        return answer

    async def run_in_terminal(program: str) -> int:
        programs.append(program)
        return status

    monkeypatch.setattr(provision, "confirm", confirm)
    if code is None:
        asyncio.run(provision.provide_python(system, run_in_terminal))
    else:
        with pytest.raises(SSHError) as caught:
            asyncio.run(provision.provide_python(system, run_in_terminal))
        assert caught.value.code == code
    assert bool(programs) == (bool(answer) and system == "debian-13")
    if programs:
        # Both commands parse, and neither needs sudo.
        subprocess.run(("/bin/sh", "-n", "-c", programs[0]), check=True)
        assert "python3" in programs[0] and "sudo" not in programs[0]


class Ended:
    """A process whose end comes after a delay."""

    def __init__(self, status: int, delay: float) -> None:
        self.status = status
        self.delay = delay
        self.stdout_tail = self.stderr_tail = None

    async def wait(self) -> int:
        await asyncio.sleep(self.delay)
        return self.status


@pytest.mark.parametrize(
    ("client", "remote", "master", "code"),
    [
        # Every process dies with the container, the keeper not always first.
        (Ended(1, 0.05), Ended(137, 0.0), Ended(137, 0.1), "connection_lost"),
        (Ended(1, 0.0), Ended(137, 0.05), Ended(137, 0.1), "connection_lost"),
        (Ended(1, 0.0), Ended(0, 60), Ended(0, 60), "xpra_client_failed"),
        (Ended(0, 0.0), Ended(0, 60), Ended(0, 60), None),
        # A server that simply ended keeps nobody waiting.
        (Ended(0, 0.05), Ended(0, 0.0), Ended(0, 60), None),
        (Ended(1, 0.05), Ended(0, 0.0), Ended(137, 0.1), "connection_lost"),
    ],
)
def test_a_stopped_container_is_named_as_the_reason(
    client: Ended,
    remote: Ended,
    master: Ended,
    code: str | None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("elsewindow.session.CONTAINER_LOSS_GRACE", 0.3)
    session = XpraSession(
        dataclasses.replace(
            session_config(tmp_path), connection=ContainerSpec(LXC, "box", "app")
        )
    )
    session.client, session.remote = client, remote  # type: ignore[assignment]
    session.master.process = master  # type: ignore[assignment]
    try:
        if code is None:
            started = time.monotonic()
            assert asyncio.run(session._wait_lifecycle()) == 0
            assert time.monotonic() - started < 0.25
        else:
            with pytest.raises(SSHError) as caught:
                asyncio.run(session._wait_lifecycle())
            assert caught.value.code == code
    finally:
        session.journal.close()
