# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Sound over the owned SSH master: sockets, commands, ownership and cleanup."""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import json
import os
import shlex
import socket
import string
import struct
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import suppress
from pathlib import Path
from random import Random
from typing import Any

import pytest
from ssh_wrapper.connection import (
    ConnectionSpec,
    OpenSSHMaster,
    SSHMasterSettings,
)
from ssh_wrapper.errors import SSHError
from ssh_wrapper.remote_process import build_remote_supervisor_program

from elsewindow import _persistent_agent as agent
from elsewindow import audio, cli, desktop
from elsewindow.config import MAX_APPLICATION_BYTES, XpraConfig
from elsewindow.container import ContainerMaster, ContainerSpec
from elsewindow.journal import remote_argv
from elsewindow.persistent import PersistentSession, _server_template
from elsewindow.session import XpraSession, build_server_argv
from tests.session_fixtures import install_programs, session_config

SESSION = "ab" * 32
TOKEN = "cd" * 16
OTHER = "ef" * 16


@pytest.fixture
def short() -> Iterator[Path]:
    """Socket paths are limited, and pytest's own directories are long."""
    with tempfile.TemporaryDirectory(prefix="ew-") as directory:
        yield Path(directory)


class SoundServer:
    """Echo every byte; note whether each message came with credentials."""

    def __init__(self, path: Path) -> None:
        self.credentials: list[tuple[int, ...] | None] = []
        self.listener = socket.socket(socket.AF_UNIX)
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
        self.listener.bind(str(path))
        self.listener.listen()
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        while True:
            try:
                connection, _address = self.listener.accept()
            except OSError:
                return
            threading.Thread(target=self._echo, args=(connection,), daemon=True).start()

    def _echo(self, connection: socket.socket) -> None:
        with connection:
            while True:
                data, ancillary, _flags, _address = connection.recvmsg(65536, 256)
                if not data:
                    return
                self.credentials.append(
                    struct.unpack("iII", ancillary[0][2]) if ancillary else None
                )
                try:
                    connection.sendall(data)
                except OSError:
                    return  # the client left without reading its echo

    def close(self) -> None:
        self.listener.shutdown(socket.SHUT_RDWR)
        self.listener.close()


@pytest.fixture
def server(short: Path) -> Iterator[SoundServer]:
    (short / "pulse").mkdir()
    running = SoundServer(short / "pulse/native")
    yield running
    running.close()


# The command line ------------------------------------------------------------


def configure(*argv: str, environment: dict[str, str] | None = None) -> XpraConfig:
    args, _explicit = cli.parse_arguments(
        cli.build_parser(), [*argv, "--", "xterm"], environment or {}
    )
    return XpraConfig.from_namespace(args)


@pytest.mark.parametrize(
    ("argv", "alias", "expected"),
    [
        ((), None, False),
        (("--audio",), None, True),
        ((), "true", True),
        (("--no-audio",), "true", False),
        (("--audio",), "no", True),
    ],
)
def test_the_flag_and_its_alias(
    argv: tuple[str, ...],
    alias: str | None,
    expected: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_programs(tmp_path, monkeypatch)
    environment = {} if alias is None else {"ELSEWINDOW_AUDIO": alias}
    config = configure("--ssh-alias=box", *argv, environment=environment)
    assert config.audio is expected


@pytest.mark.parametrize("name", sorted(audio.VARIABLES))
def test_an_own_pulse_setting_conflicts_only_with_audio(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_programs(tmp_path, monkeypatch)
    argv = ("--ssh-alias=box", f"--env={name}=x")
    assert dict(configure(*argv).application_environment) == {name: "x"}
    with pytest.raises(SSHError, match=name):
        configure(*argv, "--audio")
    latency = configure("--ssh-alias=box", "--audio", "--env=PULSE_LATENCY_MSEC=200")
    assert dict(latency.application_environment) == {"PULSE_LATENCY_MSEC": "200"}


@pytest.mark.parametrize("runtime", ["podman", "lxc"])
def test_containers_take_the_flag_too(
    runtime: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_programs(tmp_path, monkeypatch)
    assert configure(f"--{runtime}=box", "--audio").audio is True


# Commands --------------------------------------------------------------------


def test_nothing_changes_without_audio() -> None:
    def server_argv(**options: Any) -> tuple[str, ...]:
        return build_server_argv(("app",), "name", "rgb", "both", **options)

    def payload(argv: tuple[str, ...]) -> dict[str, Any]:
        child = next(item for item in argv if item.startswith("--start-child"))
        value = json.loads(base64.b64decode(shlex.split(child.partition("=")[2])[-2]))
        assert isinstance(value, dict)
        return value

    plain = server_argv()
    assert payload(plain) == {"argv": ["app"], "environment": {}}
    assert "--audio=no" in plain
    sound = audio.environment(Path("/run/x"))
    loud = server_argv(sound=sound)
    assert payload(loud)["audio"] == sound
    # The application alone differs; Xpra's own audio stays disabled.
    assert [a for a, b in zip(plain, loud, strict=True) if a != b] == [
        item for item in plain if item.startswith("--start-child")
    ]
    assert len(remote_argv(("a",), "info", SESSION)) == 7
    assert remote_argv(("a",), "info", SESSION, with_audio=True)[7:] == ("audio",)
    listener = {"ports": [14600]}
    both = remote_argv(("a",), "info", SESSION, quic_request=listener, with_audio=True)
    assert both[:-1] == remote_argv(("a",), "info", SESSION, quic_request=listener)


def master(tmp_path: Path) -> OpenSSHMaster:
    owned = OpenSSHMaster(
        SSHMasterSettings(Path("/usr/bin/ssh"), Path("/bin/false"), 5.0),
        ConnectionSpec.from_direct("example", "me", 2222),
    )
    owned.control_path = tmp_path / "mux"
    return owned


@pytest.mark.parametrize("operation", ["forward", "cancel"])
def test_the_request_reads_no_configuration_and_keeps_every_other_ban(
    operation: str, tmp_path: Path
) -> None:
    transport = master(tmp_path).mux_transport_argv()
    argv = audio.control_argv(
        transport, "example", operation, "/run/a/native", Path("/tmp/o:d %h/s")
    )
    assert argv[:3] == [transport[0], "-F", "none"]
    assert argv[-6:] == [
        "-O",
        operation,
        "-R",
        "/run/a/native:/tmp/o\\:d %%h/s",
        "--",
        "example",
    ]
    kept = argv[3:-6]
    index = transport.index("ClearAllForwardings=yes")
    assert kept == transport[1 : index - 1] + transport[index + 1 :]
    assert transport == master(tmp_path).mux_transport_argv()


@pytest.mark.parametrize(
    ("transport", "operation", "remote"),
    [
        (["ssh", "-T"], "forward", "/a"),
        (["ssh", "-o", "ClearAllForwardings=yes", "-T"], "exit", "/a"),
        (["ssh", "-o", "ClearAllForwardings=yes", "-T"], "forward", "a"),
        (["ssh", "-o", "ClearAllForwardings=yes", "-T"], "forward", "/${HOME}"),
        (["ssh", "-o", "ClearAllForwardings=yes", "-T"], "forward", "/a\nb"),
    ],
)
def test_an_unexpected_request_is_refused(
    transport: list[str], operation: str, remote: str
) -> None:
    with pytest.raises(ValueError):
        audio.control_argv(transport, "box", operation, remote, Path("/b"))


# The local host --------------------------------------------------------------


def test_the_local_server_is_found(short: Path, server: SoundServer) -> None:
    path = short / "pulse/native"
    runtime = {"XDG_RUNTIME_DIR": str(short)}
    assert audio.local_server(runtime) == (path, False)
    for named in (
        f"unix:{path}",
        str(path),
        f"{{machine}}unix:{path}",
        f"tcp:example:4713 {{machine}}unix:{path} unix:/another",
    ):
        assert audio.local_server({"PULSE_SERVER": named}) == (path, False)
    named = runtime | {"PULSE_SERVER": "tcp:example:4713"}
    assert audio.local_server(named) == (path, True)
    assert server.listener


def test_a_missing_local_server_is_an_error(short: Path) -> None:
    (short / "file").touch()
    with socket.socket(socket.AF_UNIX) as ended:
        ended.bind(str(short / "ended"))
    for name in ("absent", "file", "ended"):
        with pytest.raises(ValueError, match="no local PipeWire or PulseAudio"):
            audio.local_server({"PULSE_SERVER": f"unix:{short / name}"})
    with pytest.raises(ValueError, match="XDG_RUNTIME_DIR"):
        audio.local_server({"PULSE_SERVER": "tcp:example"})


@pytest.mark.parametrize("by_alias", [False, True])
def test_sound_that_only_the_environment_wants_is_announced(
    by_alias: bool,
    tmp_path: Path,
    short: Path,
    server: SoundServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PULSE_SERVER", raising=False)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(short))
    session = XpraSession(
        dataclasses.replace(
            session_config(tmp_path), audio=True, audio_by_alias=by_alias
        )
    )
    messages = listen_to(session, monkeypatch)
    session._find_local_audio()
    session.journal.close()
    assert any("microphone" in text for text in messages) is by_alias
    assert server.listener


def test_a_session_without_a_local_server_never_starts_ssh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PULSE_SERVER", raising=False)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    session = XpraSession(dataclasses.replace(session_config(tmp_path), audio=True))
    with pytest.raises(SSHError) as caught:
        asyncio.run(session.run())
    assert caught.value.code == "audio_unavailable"
    assert session.master.process is None


def test_the_relay_names_the_sender_and_keeps_every_byte(
    short: Path, server: SoundServer
) -> None:
    data = os.urandom(3 * 1024 * 1024)

    async def run() -> bytes:
        relay = audio.AudioRelay(short / "pulse/native")
        path = await relay.start(short)
        assert path.stat().st_mode & 0o777 == 0o600
        reader, writer = await asyncio.open_unix_connection(path)

        async def send() -> None:
            writer.write(data)
            await writer.drain()

        sending = asyncio.create_task(send())
        received = await reader.readexactly(len(data))
        await sending
        # An open connection does not hold up the end.
        await relay.close()
        assert await reader.read() == b""
        writer.close()
        assert not path.exists()
        return received

    assert asyncio.run(run()) == data
    assert set(server.credentials) == {(os.getpid(), os.getuid(), os.getgid())}


def test_a_sound_server_with_a_full_queue_loses_nobody(short: Path) -> None:
    """PulseAudio lets only five connections wait, and more can come at once."""
    path = short / "busy"
    listener = socket.socket(socket.AF_UNIX)
    listener.bind(str(path))
    listener.listen(1)
    count = 12

    def accept() -> None:
        time.sleep(0.3)
        for _ in range(count + 1):
            connection, _address = listener.accept()
            with connection, suppress(OSError):
                connection.sendall(connection.recv(16))

    async def exchange(relay: Path) -> bytes:
        reader, writer = await asyncio.open_unix_connection(relay)
        writer.write(b"hello")
        received = await reader.read(16)
        writer.close()
        return received

    async def run() -> list[bytes]:
        relay = audio.AudioRelay(path)
        local = await relay.start(short)
        try:
            return await asyncio.gather(*(exchange(local) for _ in range(count)))
        finally:
            await relay.close()

    with listener:
        worker = threading.Thread(target=accept, daemon=True)
        worker.start()
        assert asyncio.run(run()) == [b"hello"] * count
        assert audio.answers(path)
        worker.join(5)


def test_the_relay_limits_its_connections(
    short: Path, server: SoundServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(audio, "MAX_LOCAL_CONNECTIONS", 1)

    async def run() -> None:
        relay = audio.AudioRelay(short / "pulse/native")
        path = await relay.start(short)
        reader, writer = await asyncio.open_unix_connection(path)
        writer.write(b"x")
        assert await reader.readexactly(1) == b"x"
        excess, second = await asyncio.open_unix_connection(path)
        assert await excess.read() == b""
        writer.write(b"y")
        assert await reader.readexactly(1) == b"y"
        for open_one in (writer, second):
            open_one.close()
        await relay.close()

    asyncio.run(asyncio.wait_for(run(), 10))
    assert server.listener


def test_the_relay_closes_when_the_sound_server_is_gone(short: Path) -> None:
    async def run() -> None:
        relay = audio.AudioRelay(short / "absent")
        path = await relay.start(short)
        reader, writer = await asyncio.open_unix_connection(path)
        assert await reader.read() == b""
        writer.close()
        await relay.close()

    asyncio.run(run())


# The remote host -------------------------------------------------------------


def listen(path: Path) -> socket.socket:
    listener = socket.socket(socket.AF_UNIX)
    listener.bind(str(path))
    listener.listen()
    return listener


def test_a_newer_connection_keeps_its_socket(short: Path) -> None:
    place = audio.directory(str(short), SESSION)
    audio.prepare(place, TOKEN)
    assert place.stat().st_mode & 0o777 == 0o700
    assert (place / "client.conf").read_text() == audio.CLIENT_CONFIG
    assert not audio.listening(place)
    # The socket of an ended forwarding is still there, but nobody listens.
    listen(place / "native").close()
    assert not audio.listening(place)
    audio.prepare(place, OTHER)
    assert not (place / "native").exists()
    with listen(place / "native"):
        assert audio.listening(place)
        audio.release(place, TOKEN, everything=True)
        assert audio.listening(place)
        audio.release(place, OTHER, everything=False)
        assert not (place / "native").exists()
        assert (place / "client.conf").exists()
    audio.release(place, OTHER, everything=True)
    assert not place.exists()
    audio.release(place, OTHER, everything=True)


def test_only_private_and_own_files_are_touched(short: Path) -> None:
    place = audio.directory(str(short), SESSION)
    place.mkdir(mode=0o755)
    place.chmod(0o755)
    with pytest.raises(ValueError, match="not private"):
        audio.prepare(place, TOKEN)
    place.chmod(0o700)
    audio.prepare(place, TOKEN)
    (place / "foreign").touch()
    audio.discard(place)
    assert [item.name for item in place.iterdir()] == ["foreign"]
    with pytest.raises(ValueError, match="too long"):
        audio.prepare(short / ("x" * 100), TOKEN)
    with pytest.raises(ValueError):
        audio.directory(str(short), "../x")


def test_remote_operations_answer_in_json(
    short: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(short))
    monkeypatch.setattr(audio, "CONNECT_TIMEOUT", 0.2)

    def call(*arguments: str) -> tuple[int, dict[str, Any]]:
        status = audio.main(list(arguments))
        return status, json.loads(capsys.readouterr().out)

    place = audio.directory(str(short), SESSION)
    assert call("prepare", SESSION, TOKEN) == (0, {"directory": str(place)})
    assert call("check", SESSION) == (0, {"listening": False})
    with listen(place / "native"):
        assert call("check", SESSION) == (0, {"listening": True})
    assert call("release", SESSION, TOKEN) == (0, {})
    assert call("discard", SESSION, TOKEN) == (0, {})
    assert not place.exists()
    for wrong in (
        ("prepare", SESSION, "x"),
        ("prepare", "x", TOKEN),
        ("unknown", SESSION),
        (),
    ):
        assert call(*wrong) == (1, {"error": "audio_failed"})


# The session -----------------------------------------------------------------


def listen_to(session: XpraSession, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    messages: list[str] = []
    monkeypatch.setattr(
        session.journal,
        "emit",
        lambda _priority, text, **_options: messages.append(text),
    )
    return messages


@pytest.fixture
def session(
    tmp_path: Path, short: Path, server: SoundServer, monkeypatch: pytest.MonkeyPatch
) -> Iterator[XpraSession]:
    """A session whose remote host is this one, and whose ssh only pretends."""
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(short))
    monkeypatch.delenv("PULSE_SERVER", raising=False)
    monkeypatch.setattr(audio, "CONNECT_TIMEOUT", 0.3)
    created = XpraSession(dataclasses.replace(session_config(tmp_path), audio=True))
    created.master.runtime_dir = short
    created.master.control_path = short / "mux"
    yield created
    created.journal.close()
    assert server.listener


def pretend(
    session: XpraSession,
    monkeypatch: pytest.MonkeyPatch,
    *,
    creates: bool = True,
    reaches: bool = True,
    status: int = 0,
) -> list[str]:
    operations: list[str] = []
    listeners: list[socket.socket] = []

    async def run_mux(
        program: str, timeout: float = 5.0, data: bytes | None = None
    ) -> tuple[int, bytes, bytes]:
        words = shlex.split(program)
        action, *rest = words[4:]
        operations.append(action)
        place = audio.directory(str(session.master.runtime_dir), rest[0])
        result: dict[str, Any] = {}
        if action == "prepare":
            audio.prepare(place, rest[1])
            result = {"directory": str(place)}
        elif action == "check":
            result = {"listening": audio.listening(place)}
        else:
            audio.release(place, rest[1], everything=action == "discard")
        return 0, json.dumps(result).encode(), b""

    async def run_argv(
        argv: list[str], timeout: float, data: bytes | None = None
    ) -> tuple[int, bytes, bytes]:
        operation = argv[argv.index("-O") + 1]
        operations.append(operation)
        if operation == "forward" and creates:
            listeners.append(listen(Path(argv[argv.index("-R") + 1].split(":")[0])))
            assert session._audio_relay is not None
            if reaches:
                session._audio_relay.reached.set()
        if operation == "cancel":
            for listener in listeners:
                listener.close()  # like sshd, it leaves the file behind
        return status, b"", b""

    monkeypatch.setattr(session, "_run_mux", run_mux)
    monkeypatch.setattr(session, "_run_argv", run_argv)
    return operations


def remains(short: Path) -> list[str]:
    return sorted(item.name for item in short.iterdir() if item.name != "pulse")


def test_a_session_opens_and_withdraws_its_sound(
    session: XpraSession, short: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    operations = pretend(session, monkeypatch)

    async def run() -> None:
        session._find_local_audio()
        await session._open_audio(session.session_id)
        place = audio.directory(str(short), session.session_id)
        assert session._audio_environment == audio.environment(place)
        await session._close_audio()

    asyncio.run(run())
    assert operations == ["prepare", "forward", "check", "cancel", "discard"]
    assert remains(short) == []


@pytest.mark.parametrize(("creates", "status"), [(False, 0), (False, 255)])
def test_a_false_success_of_ssh_is_noticed_and_cleaned(
    creates: bool,
    status: int,
    session: XpraSession,
    short: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pretend(session, monkeypatch, creates=creates, status=status)

    async def run() -> None:
        session._find_local_audio()
        try:
            with pytest.raises(SSHError, match="AllowStreamLocalForwarding"):
                await session._open_audio(session.session_id)
        finally:
            await session._close_audio()

    asyncio.run(run())
    assert remains(short) == []


def test_a_forwarding_that_leads_nowhere_is_noticed(
    session: XpraSession, short: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pretend(session, monkeypatch, reaches=False)

    async def run() -> None:
        session._find_local_audio()
        try:
            with pytest.raises(SSHError, match="does not reach the local sound"):
                await session._open_audio(session.session_id)
        finally:
            await session._close_audio()

    asyncio.run(run())
    assert remains(short) == []


@pytest.mark.parametrize("late", ["_run_mux", "_run_argv"])
def test_an_operation_without_an_answer_is_a_failure_of_the_sound(
    late: str,
    session: XpraSession,
    short: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pretend(session, monkeypatch)

    async def silent(*_arguments: Any) -> tuple[int, bytes, bytes]:
        if late == "_run_argv":
            raise TimeoutError
        raise SSHError("xpra_probe_timeout", "remote Xpra probe timed out")

    monkeypatch.setattr(session, late, silent)

    async def run() -> None:
        session._find_local_audio()
        try:
            await session._open_audio(session.session_id)
        finally:
            await session._close_audio()

    with pytest.raises(SSHError) as caught:
        asyncio.run(run())
    assert caught.value.code == "audio_failed" and "Xpra" not in caught.value.message
    assert audio.RELAY_NAME not in remains(short)


def test_a_cancelled_start_leaves_nothing(
    session: XpraSession, short: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    operations = pretend(session, monkeypatch)
    forward = session._audio_control

    async def hang(operation: str) -> int:
        status = await forward(operation)
        if operation == "forward":
            await asyncio.sleep(60)
        return status

    monkeypatch.setattr(session, "_audio_control", hang)

    async def run() -> None:
        session._find_local_audio()
        opening = asyncio.create_task(session._open_audio(session.session_id))
        while "forward" not in operations:
            await asyncio.sleep(0.01)
        opening.cancel()
        with pytest.raises(asyncio.CancelledError):
            await opening
        await session._close_audio()

    asyncio.run(run())
    assert operations[-2:] == ["cancel", "discard"]
    assert remains(short) == []


def test_a_persistent_application_keeps_its_settings(
    session: XpraSession, short: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    operations = pretend(session, monkeypatch)

    class Persistent:
        def __init__(self) -> None:
            self.record = {"audio": True}

    async def run() -> None:
        session._find_local_audio()
        await session._open_audio(SESSION)
        session.persistent = Persistent()  # type: ignore[assignment]
        await session._close_audio()

    asyncio.run(run())
    assert operations[-1] == "release"
    place = audio.directory(str(short), SESSION)
    assert sorted(item.name for item in place.iterdir()) == ["client.conf", "owner"]


def test_a_lost_master_is_not_used_again(
    session: XpraSession, short: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    operations = pretend(session, monkeypatch)

    async def run() -> None:
        session._find_local_audio()
        await session._open_audio(session.session_id)
        monkeypatch.setattr(session, "_master_lost", lambda: True)
        await session._close_audio()

    asyncio.run(run())
    assert operations[-1] == "check"
    assert audio.RELAY_NAME not in remains(short)


# The container channel --------------------------------------------------------


@pytest.fixture
def boxed(
    tmp_path: Path, short: Path, server: SoundServer, monkeypatch: pytest.MonkeyPatch
) -> Iterator[XpraSession]:
    """A container session whose container is this machine."""
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(short))
    monkeypatch.delenv("PULSE_SERVER", raising=False)
    created = XpraSession(
        dataclasses.replace(
            session_config(tmp_path),
            audio=True,
            connection=ContainerSpec("lxc", "box", "app"),
        )
    )
    created.master.runtime_dir = short

    async def ready(_self: ContainerMaster) -> None: ...

    monkeypatch.setattr(ContainerMaster, "ensure_ready", ready)
    monkeypatch.setattr(
        ContainerMaster,
        "command_argv",
        lambda _self, program: ["/bin/sh", "-c", program],
    )
    yield created
    created.journal.close()
    assert server.listener


def test_a_container_carries_many_connections_exactly(
    boxed: XpraSession, short: Path, server: SoundServer
) -> None:
    async def exchange(path: str, data: bytes) -> None:
        reader, writer = await asyncio.open_unix_connection(path)

        async def send() -> None:
            writer.write(data)
            await writer.drain()

        sending = asyncio.create_task(send())
        assert await reader.readexactly(len(data)) == data
        await sending
        writer.close()

    async def run() -> None:
        boxed._find_local_audio()
        try:
            await boxed._open_audio(boxed.session_id)
            path = boxed._audio_socket
            assert path is not None and Path(path).stat().st_mode & 0o777 == 0o600
            # This one never reads its echo, which must not stop the others.
            _reader, stalled = await asyncio.open_unix_connection(path, limit=1024)
            stalled.write(bytes(4 * 1024 * 1024))
            await asyncio.wait_for(
                asyncio.gather(
                    *(exchange(path, os.urandom(1024 * 1024)) for _ in range(8))
                ),
                30,
            )
            stalled.close()
        finally:
            await boxed._close_audio()

    asyncio.run(run())
    assert remains(short) == []
    assert set(server.credentials) == {(os.getpid(), os.getuid(), os.getgid())}


def test_a_lost_container_channel_removes_its_socket_and_is_reported(
    boxed: XpraSession, short: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    messages = listen_to(boxed, monkeypatch)

    async def run() -> None:
        boxed._find_local_audio()
        await boxed._open_audio(boxed.session_id)
        assert boxed._audio_channel is not None and boxed._audio_socket is not None
        assert boxed._audio_channel.stdin is not None
        boxed._audio_channel.stdin.close()
        while Path(boxed._audio_socket).exists():
            await asyncio.sleep(0.02)
        assert boxed._audio_service is not None
        await boxed._audio_service
        await boxed._close_audio()

    asyncio.run(asyncio.wait_for(run(), 20))
    assert any("continues without sound" in text for text in messages)
    assert remains(short) == []


def test_a_refused_container_channel_ends_on_both_sides(
    boxed: XpraSession, short: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    messages = listen_to(boxed, monkeypatch)

    def refuse(_channel: audio.Multiplexer, *_frame: Any) -> None:
        raise ValueError("a wrong frame")

    async def run() -> None:
        boxed._find_local_audio()
        await boxed._open_audio(boxed.session_id)
        assert boxed._audio_socket is not None and boxed._audio_service is not None
        first, waiting = await asyncio.open_unix_connection(boxed._audio_socket)
        monkeypatch.setattr(audio.Multiplexer, "_receive", refuse)
        waiting.write(b"x")
        # Neither an open connection nor a new one is left waiting for an answer.
        with suppress(ConnectionResetError):
            assert await first.read() == b""
        await boxed._audio_service
        assert not Path(boxed._audio_socket).exists()
        waiting.close()
        await boxed._close_audio()

    asyncio.run(asyncio.wait_for(run(), 20))
    assert any("continues without sound" in text for text in messages)
    assert remains(short) == []


@pytest.mark.parametrize("stops", [False, True])
def test_a_stopped_container_is_not_reported_as_lost_sound(
    stops: bool, boxed: XpraSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("elsewindow.session.CONTAINER_LOSS_GRACE", 0.2)
    messages = listen_to(boxed, monkeypatch)

    class Channel:
        async def run(self) -> None: ...

    class Keeper:
        async def wait(self) -> int:
            await asyncio.sleep(0.05 if stops else 60)
            return 137

    boxed.master.process = Keeper()  # type: ignore[assignment]
    asyncio.run(boxed._watch_audio(Channel()))  # type: ignore[arg-type]
    assert bool(messages) is not stops


class Wire:
    """A stream writer that keeps what it gets, or fails as a closed socket does."""

    def __init__(self, *, broken: bool = False) -> None:
        self.data = b""
        self.broken = broken

    def write(self, data: bytes) -> None:
        self.data += data

    async def drain(self) -> None:
        if self.broken:
            raise BrokenPipeError

    def close(self) -> None: ...


def test_a_failed_write_tells_the_other_end() -> None:
    """Otherwise the application keeps a connection that nobody serves any more."""

    async def run() -> None:
        async def connect() -> tuple[Any, Any]:
            return asyncio.StreamReader(), Wire(broken=True)

        reader, wire = asyncio.StreamReader(), Wire()
        channel = asyncio.create_task(
            audio.Multiplexer(reader, wire, connect).run()  # type: ignore[arg-type]
        )
        reader.feed_data(audio.FRAME.pack(audio.OPEN, 1, 0))
        reader.feed_data(audio.FRAME.pack(audio.DATA, 1, 1) + b"x")
        while audio.FRAME.pack(audio.CLOSE, 1, 0) not in wire.data:
            await asyncio.sleep(0.01)
        reader.feed_eof()
        await channel

    asyncio.run(asyncio.wait_for(run(), 5))


def test_connections_that_still_close_here_are_no_violation() -> None:
    async def run() -> None:
        async def never() -> tuple[Any, Any]:
            await asyncio.sleep(60)
            raise OSError

        reader = asyncio.StreamReader()
        for number in range(1, audio.MAX_CONNECTIONS + 1):
            reader.feed_data(audio.FRAME.pack(audio.OPEN, number, 0))
            reader.feed_data(audio.FRAME.pack(audio.CLOSE, number, 0))
        reader.feed_data(audio.FRAME.pack(audio.OPEN, audio.MAX_CONNECTIONS + 1, 0))
        reader.feed_eof()
        await audio.Multiplexer(reader, Wire(), never).run()  # type: ignore[arg-type]

    asyncio.run(asyncio.wait_for(run(), 10))


def test_a_container_that_cannot_serve_sound_is_an_error(
    boxed: XpraSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        ContainerMaster, "command_argv", lambda _self, _program: ["/bin/false"]
    )

    async def run() -> None:
        boxed._find_local_audio()
        try:
            await boxed._open_audio(boxed.session_id)
        finally:
            await boxed._close_audio()

    with pytest.raises(SSHError, match="cannot prepare the sound socket"):
        asyncio.run(run())


@pytest.mark.parametrize(
    "frames",
    [
        [(audio.OPEN, 0, b"")],
        [(9, 1, b"")],
        [(audio.DATA, 1, b"x")],
        [(audio.OPEN, 1, b""), (audio.OPEN, 1, b"")],
        [(audio.OPEN, 1, b""), (audio.DATA, 1, b"")],
        [(audio.OPEN, 1, b""), (audio.DATA, 1, bytes(audio.BLOCK + 1))],
        [(audio.OPEN, 1, b""), *[(audio.DATA, 1, bytes(audio.BLOCK))] * 5],
        [(audio.OPEN, 1, b""), (audio.CREDIT, 1, b"")],
        [
            (audio.OPEN, number, b"")
            for number in range(1, audio.MAX_LOCAL_CONNECTIONS + 2)
        ],
    ],
)
def test_a_container_cannot_exceed_the_limits(
    frames: list[tuple[int, int, bytes]], short: Path
) -> None:
    async def never() -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        await asyncio.sleep(60)
        raise OSError

    async def run() -> None:
        with listen(short / "sink") as listener:
            _reader, writer = await asyncio.open_unix_connection(short / "sink")
            reader = asyncio.StreamReader()
            for kind, number, data in frames:
                reader.feed_data(audio.FRAME.pack(kind, number, len(data)) + data)
            reader.feed_eof()
            try:
                with pytest.raises(ValueError):
                    await audio.Multiplexer(reader, writer, never).run()
            finally:
                writer.close()
            assert listener

    asyncio.run(asyncio.wait_for(run(), 10))


# Persistent sessions ---------------------------------------------------------


@pytest.fixture
def ensure(
    short: Path, monkeypatch: pytest.MonkeyPatch
) -> Callable[..., dict[str, Any]]:
    """Create or resume one service of a stand-in user manager."""
    short.chmod(0o700)
    root = short / "elsewindow-persistent"
    root.mkdir(mode=0o700)
    monkeypatch.setattr(agent, "state_root", lambda: root)
    monkeypatch.setattr(agent, "log_session", lambda _key: SESSION)
    monkeypatch.setattr(agent, "run", lambda *_a: _Completed())
    monkeypatch.setattr(agent, "verify_unit", lambda *_a: None)
    monkeypatch.setattr(agent.signal, "signal", lambda *_a: None)
    monkeypatch.setattr(
        agent,
        "unit_state",
        lambda key: {"ActiveState": "active"} if list(root.glob("*.json")) else {},
    )

    def call(sound: bool, **options: Any) -> dict[str, Any]:
        server = build_server_argv(
            ("/bin/true",), "fixture", "rgb", "both", persistent=True
        )
        request: dict[str, Any] = {
            "application": ["/bin/true"],
            "server": list(server),
            **options,
        }
        if sound:
            request["audio"] = True
        return agent.ensure(request, "source")

    return call


class _Completed:
    returncode = 0
    stdout = ""


def test_a_persistent_session_resumes_with_and_without_sound(
    short: Path, ensure: Callable[..., dict[str, Any]]
) -> None:
    with pytest.raises(agent.AgentError) as caught:
        ensure(True)  # no socket was offered
    assert caught.value.code == "persistent_busy"
    place = audio.directory(str(short), SESSION)
    audio.prepare(place, TOKEN)
    with listen(place / "native"):
        first = ensure(True)
        assert (first["created"], first["audio"]) == (True, True)
        for sound in (True, False):
            again = ensure(sound)
            assert (again["created"], again["audio"]) == (False, True)
            assert again["argv_sha256"] == first["argv_sha256"]


def test_an_existing_session_is_found_without_its_socket(
    ensure: Callable[..., dict[str, Any]], short: Path
) -> None:
    assert ensure(True, existing=True) == {"absent": True}
    place = audio.directory(str(short), SESSION)
    audio.prepare(place, TOKEN)
    with listen(place / "native"):
        first = ensure(True)
    # Its client is gone, and with it the sound.
    again = ensure(True, existing=True)
    assert (again["created"], again["token"]) == (False, first["token"])
    with pytest.raises(agent.AgentError, match="audio policy"):
        ensure(True, existing="yes")


class Service:
    """A persistent service as the client sees it."""

    def __init__(self, order: list[str], *, runs: bool, refuses: bool = False) -> None:
        self.order = order
        self.runs = runs
        self.refuses = refuses
        self.record: dict[str, Any] = {}

    async def start(self, *_arguments: Any, existing: bool, **_options: Any) -> bool:
        self.order.append("find" if existing else "create")
        if self.refuses:
            raise SSHError("persistent_configuration_mismatch", "other settings")
        if existing and not self.runs:
            return False
        self.record = {"audio": True}
        return True


@pytest.mark.parametrize(
    ("runs", "expected"),
    [(False, ["find", "sound", "create"]), (True, ["find", "sound"])],
)
def test_a_new_application_finds_its_socket_and_a_running_one_is_asked_first(
    runs: bool,
    expected: list[str],
    session: XpraSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order: list[str] = []

    async def open_audio(_session: str) -> None:
        order.append("sound")

    monkeypatch.setattr(session, "_open_audio", open_audio)
    service: Any = Service(order, runs=runs)
    asyncio.run(session._start_persistent(service, {}))
    assert order == expected


def test_a_refused_client_leaves_the_sound_of_another_one_alone(
    session: XpraSession, short: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    operations = pretend(session, monkeypatch)
    place = audio.directory(str(short), session.session_id)
    audio.prepare(place, OTHER)
    session.persistent = Service([], runs=True, refuses=True)  # type: ignore[assignment]

    async def run() -> None:
        session._find_local_audio()
        try:
            with pytest.raises(SSHError, match="other settings"):
                await session._start_persistent(session.persistent, {})  # type: ignore[arg-type]
        finally:
            await session._close_audio()

    with listen(place / "native"):
        asyncio.run(run())
        assert audio.listening(place)
    assert operations == [] and (place / "client.conf").exists()


def test_a_silent_persistent_session_cannot_gain_sound(
    ensure: Callable[..., dict[str, Any]],
) -> None:
    assert ensure(False)["audio"] is False
    with pytest.raises(agent.AgentError) as caught:
        ensure(True)
    assert caught.value.code == "persistent_audio_mismatch"


def test_the_largest_application_fits_into_one_remote_command() -> None:
    """Linux limits one argument to 128 KiB, and a remote command is one."""
    random = Random(1)

    def text(size: int) -> str:
        return "".join(random.choices(string.ascii_letters + string.digits, k=size))

    application = ("/usr/bin/app", text(MAX_APPLICATION_BYTES - 32))
    variables = (("X", text(desktop.MAX_APPLICATION_ENVIRONMENT_BYTES - 32)),)
    sound = audio.environment(audio.directory("/run/user/4294967294", SESSION))

    def server(*, persistent: bool) -> tuple[str, ...]:
        return build_server_argv(
            application,
            "fixture",
            "rgb",
            "both",
            persistent=persistent,
            application_environment=variables,
            sound=sound,
        )

    ordinary = build_remote_supervisor_program(
        remote_argv(
            server(persistent=False),
            "debug-clipboard",
            SESSION,
            with_session_bus=True,
            quic_request={
                "ports": list(range(14600, 14616)),
                "binds": ["0.0.0.0", "::"],
                "directory": f"/run/user/4294967294/elsewindow-quic-{SESSION}",
            },
            with_audio=True,
        ),
        lease_timeout=10.0,
        grace_timeout=5.0,
    )
    persistent = PersistentSession(
        lambda *_a: None,  # type: ignore[arg-type,return-value]
        lambda *_a: None,  # type: ignore[arg-type,return-value]
        1.0,
        application_environment=variables,
    ).command(
        "ensure",
        {
            "application": list(application),
            "application_environment": dict(variables),
            "server": _server_template(server(persistent=True)),
            "requested_server": _server_template(server(persistent=True)),
        },
    )
    assert max(map(len, (ordinary, persistent))) < 128 * 1024


def test_the_application_gets_the_sound_variables(
    short: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = short / "seen"
    monkeypatch.setattr(desktop, "application_lock", lambda: (None, True))

    class Services:
        def start(self, _notifications: bool) -> None: ...
        def check(self) -> None: ...
        def close(self) -> None: ...

    monkeypatch.setattr(desktop, "DesktopServices", Services)
    monkeypatch.setattr(desktop.signal, "signal", lambda *_a: None)
    argv = desktop.application_argv(
        ("/bin/sh", "-c", f'echo "$PULSE_SERVER $PULSE_CLIENTCONFIG" > {seen}'),
        audio=audio.environment(Path("/run/x")),
    )
    assert desktop.application_main(list(argv[-2:])) == 0
    assert seen.read_text() == "unix:/run/x/native /run/x/client.conf\n"
