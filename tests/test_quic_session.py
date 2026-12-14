# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Session orchestration of the opt-in QUIC data plane."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import shlex
import stat
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from ssh_wrapper.connection import ConnectionSpec
from ssh_wrapper.errors import SSHError

import elsewindow.session as session_module
from elsewindow import quic
from elsewindow.cli import build_parser
from elsewindow.config import XpraConfig
from elsewindow.live_config import network_profile, static_cli_options
from elsewindow.session import XpraSession
from tests.session_fixtures import session_config as _config


def _quic(tmp_path: Path, **changes: Any) -> XpraSession:
    return XpraSession(replace(_config(tmp_path), transport="quic", **changes))


def _hash(argv: tuple[str, ...]) -> str:
    return hashlib.sha256(
        json.dumps(
            ["xpra", *argv[3:]], ensure_ascii=False, separators=(",", ":")
        ).encode()
    ).hexdigest()


def test_quic_attach_targets_the_pinned_listener_instead_of_ssh(tmp_path: Path) -> None:
    session = _quic(tmp_path)
    session._wrapper = tmp_path / "wrapper"
    session._remote_display = "wayland-3"
    with pytest.raises(RuntimeError, match="QUIC listener"):
        session.attach_argv()
    session.quic_host, session.quic_port = "2001:db8::7", 14601
    session.quic_local = tmp_path / "local"
    attach = session.attach_argv()
    assert attach[:3] == [
        str(session.config.xpra_path),
        "attach",
        "quic://[2001:db8::7]:14601/",
    ]
    assert not any(argument.startswith("--ssh=") for argument in attach)
    # The keepalive must follow the whole base profile, which may disable it.
    assert attach.index(f"--pings={quic.PING_INTERVAL}") > max(
        attach.index(option) for option in static_cli_options("client", "base")
    )
    assert attach[-5:] == list(
        quic.client_options(
            session.quic_local / quic.CERTIFICATE_NAME,
            session.quic_local / quic.SECRET_NAME,
        )
    )
    assert attach[3 : 3 + len(static_cli_options("client", "base"))] == list(
        static_cli_options("client", "base")
    )
    assert network_profile(session.config.network_profile).client_options()[0] in attach
    assert set(quic.CLIENT_OPTION_NAMES) <= set(session._local_required_options())
    assert "--ssh" not in session._local_required_options()
    assert set(quic.SERVER_OPTION_NAMES) <= set(session._remote_required_options())
    ssh = XpraSession(_config(tmp_path))
    assert not set(quic.SERVER_OPTION_NAMES) & set(ssh._remote_required_options())


def test_readiness_accepts_exactly_the_candidate_listener_servers(
    tmp_path: Path,
) -> None:
    session = _quic(tmp_path)
    session._remote_display = "wayland-3"
    session.quic_binds = ("0.0.0.0", "::")
    session.quic_ports = (14600, 14602)
    session.quic_directory = f"/run/user/1/{quic.MATERIAL_ROOT}/{'a' * 32}"
    hashes = shlex.split(session.readiness_probe())[-1].split(",")
    server = session.server_argv()
    assert hashes == [
        _hash(
            (
                *server,
                *quic.server_options(session.quic_binds, port, session.quic_directory),
            )
        )
        for port in (14600, 14602)
    ]


def _ssh(tmp_path: Path, output: str, status: int = 0) -> Path:
    """A fake OpenSSH that records its argv and prints a resolved configuration."""
    program = tmp_path / "fake-ssh"
    program.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$@" > {shlex.quote(str(tmp_path / "ssh-argv"))}\n'
        f"printf %s {shlex.quote(output)}\nexit {status}\n",
        encoding="utf-8",
    )
    program.chmod(0o755)
    return program


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("output", "status", "expected"),
    (
        ("user desk\nhostname 192.0.2.9\nproxyjump none\n", 0, "192.0.2.9"),
        ("hostname target.example\nproxyjump bastion\n", 0, None),
        ("hostname target.example\nproxycommand nc %h %p\n", 0, None),
        ("hostname target.example\n", 255, None),
        ("hostname user@target\n", 0, None),
        ("hostname fe80::1%eth0\n", 0, None),
    ),
)
@pytest.mark.parametrize("direct", (False, True))
async def test_quic_host_is_where_openssh_connects_unless_a_proxy_carries_ssh(
    tmp_path: Path, output: str, status: int, expected: str | None, direct: bool
) -> None:
    connection = (
        ConnectionSpec.from_direct("10.20.0.5", "desk", 2222)
        if direct
        else ConnectionSpec.from_alias("workstation")
    )
    session = _quic(
        tmp_path, connection=connection, ssh_path=_ssh(tmp_path, output, status)
    )
    if expected is None:
        with pytest.raises(SSHError) as raised:
            await session._resolve_quic_host()
        assert raised.value.code == "quic_host_required"
        assert "--quic-host" in raised.value.message
    else:
        assert await session._resolve_quic_host() == expected
    # OpenSSH configuration applies to a direct host as well as to an alias.
    assert (tmp_path / "ssh-argv").read_text().splitlines() == (
        ["-G", "-l", "desk", "-p", "2222", "--", "10.20.0.5"]
        if direct
        else ["-G", "--", "workstation"]
    )
    explicit = _quic(tmp_path, ssh_path=tmp_path / "missing", quic_host="quic.example")
    assert await explicit._resolve_quic_host() == "quic.example"
    unreadable = _quic(tmp_path, ssh_path=tmp_path / "missing")
    with pytest.raises(SSHError) as raised:
        await unreadable._resolve_quic_host()
    assert raised.value.code == "quic_host_required"


FACTS = {
    "aioquic": "1.2.0",
    "cryptography": True,
    "ipv6": True,
    "bindv6only": False,
    "runtime": "/run/user/1000",
    "busy": [14600, 14602],
    "unusable": [],
}


@pytest.mark.asyncio
async def test_remote_facts_select_binds_and_free_candidate_ports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = _quic(tmp_path, quic_ports=(14600, 14601, 14602, 14603))
    replies = [dict(FACTS)]

    async def call(*arguments: str, data: bytes | None = None) -> dict[str, Any]:
        assert arguments[0] == "facts" and data is None
        assert json.loads(arguments[1]) == list(session.config.quic_binds)
        return replies[-1]

    monkeypatch.setattr(session, "_quic_call", call)
    await session._check_remote_quic()
    assert session.quic_binds == ("::",)
    assert session.quic_ports == (14601, 14603)
    assert session._quic_runtime == "/run/user/1000"

    replies.append(FACTS | {"busy": [14600, 14601, 14602, 14603]})
    with pytest.raises(SSHError) as raised:
        await session._check_remote_quic()
    assert raised.value.code == "quic_ports_exhausted"
    assert "14600-14603" in raised.value.message

    # A persistent service may hold one of its own ports; it filters itself.
    session.persistent = object()  # type: ignore[assignment]
    session.quic_ports = session.config.quic_ports
    await session._check_remote_quic()
    assert session.quic_ports == session.config.quic_ports

    for broken in (
        FACTS | {"aioquic": "1.1.0"},
        FACTS | {"aioquic": None},
        FACTS | {"cryptography": False},
    ):
        replies.append(broken)
        with pytest.raises(SSHError) as raised:
            await session._check_remote_quic()
        assert raised.value.code == "quic_unavailable"
        assert "python3-aioquic" in raised.value.message
    for invalid in (
        FACTS | {"runtime": "relative"},
        FACTS | {"busy": ["14600"]},
        FACTS | {"unusable": None},
    ):
        replies.append(invalid)
        with pytest.raises(SSHError, match="invalid remote QUIC host facts"):
            await session._check_remote_quic()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("binds", "facts", "reason"),
    (
        (
            ("192.0.2.123",),
            {"unusable": ["192.0.2.123"]},
            "cannot listen on 192.0.2.123",
        ),
        (("0.0.0.0", "::"), {}, "[::] and 0.0.0.0 cannot share"),
        (("::", "192.0.2.4"), {}, "[::] and 192.0.2.4 cannot share"),
    ),
)
async def test_explicit_binds_the_remote_host_cannot_use_fail_before_xpra(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    binds: tuple[str, ...],
    facts: dict[str, Any],
    reason: str,
) -> None:
    session = _quic(tmp_path, quic_binds=binds)

    async def call(*_arguments: str, data: bytes | None = None) -> dict[str, Any]:
        return FACTS | facts

    monkeypatch.setattr(session, "_quic_call", call)
    with pytest.raises(SSHError) as raised:
        await session._check_remote_quic()
    assert raised.value.code == "quic_bind_unavailable"
    assert reason in raised.value.message
    session.config = replace(session.config, quic_binds=("0.0.0.0", "::"))

    async def v6only(*_arguments: str, data: bytes | None = None) -> dict[str, Any]:
        return FACTS | {"bindv6only": True}

    monkeypatch.setattr(session, "_quic_call", v6only)
    await session._check_remote_quic()
    assert session.quic_binds == ("0.0.0.0", "::")


@pytest.fixture
def certificate(tmp_path: Path) -> str:
    runtime = tmp_path / "remote"
    runtime.mkdir(mode=0o700)
    directory = runtime / quic.MATERIAL_ROOT / ("c" * 32)
    quic.create_material(directory)
    return quic.read_certificate(directory)


class Remote:
    """Answer the remote QUIC operations of one attach."""

    def __init__(self, certificate: str, udp: list[list[Any]]) -> None:
        self.sockets, self.certificate = udp, certificate
        self.calls: list[tuple[str, ...]] = []
        self.secret: bytes | None = None
        self.removed: list[bytes | None] = []
        self.clients: list[frozenset[str]] = [frozenset()]

    async def call(self, *arguments: str, data: bytes | None = None) -> dict[str, Any]:
        self.calls.append(arguments)
        if arguments[0] == "inspect":
            # Like the kernel tables: this account's sockets on that port.
            port = int(arguments[2])
            return {
                "udp": sorted(item for item in self.sockets if item[1] == port),
                "certificate": self.certificate,
            }
        if arguments[0] == "secret-write":
            self.secret = data
        if arguments[0] == "secret-remove":
            self.removed.append(data)
        return {}

    async def attached(self) -> frozenset[str]:
        return self.clients[0] if len(self.clients) == 1 else self.clients.pop(0)


def _attach_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, remote: Remote
) -> XpraSession:
    session = _quic(tmp_path)
    session._remote_display = "wayland-3"
    session.quic_host = "workstation.example"
    session.quic_binds = ("::",)
    session.quic_ports = (14600, 14601)
    session.quic_port = 14601
    session.quic_directory = f"/run/user/1/{quic.MATERIAL_ROOT}/{session.session_id}"
    monkeypatch.setattr(session, "_quic_call", remote.call)
    monkeypatch.setattr(session, "_attached_clients", remote.attached)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    tmp_path.chmod(0o700)
    return session


@pytest.mark.asyncio
async def test_attach_pins_the_certificate_and_stages_one_private_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, certificate: str
) -> None:
    remote = Remote(certificate, [["::", 14601]])
    session = _attach_session(tmp_path, monkeypatch, remote)
    await session._prepare_quic_attach()
    assert session.quic_port == 14601
    local = session.quic_local
    assert local is not None and local.parent == tmp_path
    assert stat.S_IMODE(local.stat().st_mode) == 0o700
    assert (local / quic.CERTIFICATE_NAME).read_text() == certificate
    secret = (local / quic.SECRET_NAME).read_bytes()
    assert stat.S_IMODE((local / quic.SECRET_NAME).stat().st_mode) == 0o600
    assert len(secret) == 64 and remote.secret == secret
    assert remote.calls == [
        ("inspect", session.quic_directory, "14601"),
        ("secret-write", session.quic_directory),
    ]
    assert secret.decode() not in " ".join(session.attach_argv())
    assert session._diagnostic(f"failure in {local}/secret") == (
        "failure in <private-path>/secret"
    )
    await session._close_quic()
    assert not local.exists()
    assert remote.calls[-1] == ("secret-remove", session.quic_directory)
    # Only this attach's own secret may be removed.
    assert remote.removed == [secret]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("udp", "port"),
    (
        ([["0.0.0.0", 14601]], 14601),
        ([["::", 14601], ["0.0.0.0", 14601]], 14601),
        ([["::", 14609]], 14601),
        ([], 14601),
        ([["::", 14601]], None),
    ),
)
async def test_unexpected_listeners_are_refused_before_any_secret(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    certificate: str,
    udp: list[list[Any]],
    port: int | None,
) -> None:
    remote = Remote(certificate, udp)
    session = _attach_session(tmp_path, monkeypatch, remote)
    session.quic_port = port
    with pytest.raises(SSHError) as raised:
        await session._prepare_quic_attach()
    assert raised.value.code == "quic_listener_mismatch"
    assert remote.secret is None and session.quic_local is None


class Record:
    def __init__(self, record: dict[str, Any]) -> None:
        self.record = record


@pytest.mark.asyncio
async def test_persistent_attach_requires_the_recorded_listener_and_certificate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, certificate: str
) -> None:
    remote = Remote(certificate, [["0.0.0.0", 14605], ["::", 14605]])
    session = _attach_session(tmp_path, monkeypatch, remote)
    directory = f"/run/user/1/{quic.MATERIAL_ROOT}/{'d' * 64}"
    listener = {
        "directory": directory,
        "binds": ["0.0.0.0", "::"],
        "port": 14605,
        "cert_sha256": quic.certificate_sha256(certificate),
    }
    session.persistent = Record({"transport": "ssh", "quic": None})  # type: ignore[assignment]
    with pytest.raises(SSHError) as raised:
        await session._prepare_quic_attach()
    assert raised.value.code == "quic_transport_mismatch"
    session.persistent = Record(  # type: ignore[assignment]
        {"transport": "quic", "quic": listener | {"cert_sha256": "0" * 64}}
    )
    with pytest.raises(SSHError) as raised:
        await session._prepare_quic_attach()
    assert raised.value.code == "quic_certificate_mismatch"
    session.persistent = Record(
        {"transport": "quic", "quic": listener | {"port": 14600}}
    )  # type: ignore[assignment]
    with pytest.raises(SSHError) as raised:
        await session._prepare_quic_attach()
    assert raised.value.code == "quic_listener_mismatch"
    assert remote.secret is None
    # The recorded port need not be in this invocation's --quic-ports.
    session.persistent = Record({"transport": "quic", "quic": listener})  # type: ignore[assignment]
    await session._prepare_quic_attach()
    assert (session.quic_port, session.quic_directory) == (14605, directory)
    await session._close_quic()


class Client:
    def __init__(self, returncode: int | None, exits: int | None = None) -> None:
        self.returncode = returncode
        self.exits = exits
        self.pid = 0

    async def wait(self) -> int:
        if self.exits is None:
            await asyncio.Event().wait()
        self.returncode = self.exits
        return self.exits


STALE, FRESH = frozenset({"a" * 32}), frozenset({"b" * 32})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("returncode", "baseline", "clients", "code"),
    (
        (None, frozenset(), [frozenset(), frozenset(), FRESH], None),
        # A new client replaces a stale one without changing the count.
        (None, STALE, [STALE, FRESH], None),
        (0, frozenset(), [frozenset()], None),
        (None, STALE, [STALE], "quic_unreachable"),
        (18, frozenset(), [frozenset()], "quic_unreachable"),
        (19, frozenset(), [frozenset()], "quic_certificate_rejected"),
        (28, frozenset(), [frozenset()], "quic_authentication_failed"),
        (3, frozenset(), [frozenset()], "quic_authentication_failed"),
        (7, frozenset(), [frozenset()], "xpra_client_failed"),
    ),
)
async def test_attach_confirmation_consumes_the_secret_on_every_outcome(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    certificate: str,
    returncode: int | None,
    baseline: frozenset[str],
    clients: list[frozenset[str]],
    code: str | None,
) -> None:
    remote = Remote(certificate, [["::", 14601]])
    remote.clients = [baseline]
    session = _attach_session(tmp_path, monkeypatch, remote)
    await session._prepare_quic_attach()
    remote.clients = clients
    session.client = Client(returncode)  # type: ignore[assignment]
    if code is None:
        await session._confirm_quic_attach()
    else:
        with pytest.raises(SSHError) as raised:
            await session._confirm_quic_attach()
        assert raised.value.code == code
        if code == "quic_unreachable":
            assert "workstation.example UDP port 14601" in raised.value.message
            assert "--transport=ssh" in raised.value.message
    assert remote.calls[-1] == ("secret-remove", session.quic_directory)
    assert session.quic_local is not None
    assert not (session.quic_local / quic.SECRET_NAME).exists()
    await session._close_quic()
    assert remote.calls.count(("secret-remove", session.quic_directory)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("client_exit", (None, 1))
async def test_attach_confirmation_stops_when_the_server_exits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    certificate: str,
    client_exit: int | None,
) -> None:
    monkeypatch.setattr(session_module, "LOCAL_PROCESS_STOP_TIMEOUT", 0.01)
    remote = Remote(certificate, [["::", 14601]])
    session = _attach_session(tmp_path, monkeypatch, remote)
    await session._prepare_quic_attach()
    session.client = Client(None, client_exit)  # type: ignore[assignment]
    session.remote = Client(0)  # type: ignore[assignment]
    with pytest.raises(SSHError) as raised:
        await session._confirm_quic_attach()
    assert raised.value.code == "xpra_server_exited"
    assert remote.calls[-1] == ("secret-remove", session.quic_directory)
    await session._close_quic()


@pytest.mark.asyncio
@pytest.mark.parametrize("seen", ("before-poll", "with-server", "after-server"))
async def test_master_loss_during_attach_is_never_a_normal_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    certificate: str,
    seen: str,
) -> None:
    remote = Remote(certificate, [["::", 14601]])
    session = _attach_session(tmp_path, monkeypatch, remote)
    await session._prepare_quic_attach()
    master = Client(None if seen == "after-server" else 255)

    class Leaving(Client):
        async def wait(self) -> int:
            # Master loss may be reaped while the client is still leaving.
            master.returncode = 255
            return await super().wait()

    # The QUIC client leaves with status 0 when master loss stops the server.
    session.client = Leaving(None, 0)  # type: ignore[assignment]
    session.remote = Client(None if seen == "before-poll" else 0)  # type: ignore[assignment]
    session.master.process = master  # type: ignore[assignment]
    with pytest.raises(SSHError) as raised:
        await session._confirm_quic_attach()
    assert raised.value.code == "connection_lost"
    assert remote.calls[-1] == ("secret-remove", session.quic_directory)
    await session._close_quic()


@pytest.mark.asyncio
async def test_an_application_that_exits_at_once_ends_the_attach_normally(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, certificate: str
) -> None:
    remote = Remote(certificate, [["::", 14601]])
    session = _attach_session(tmp_path, monkeypatch, remote)
    await session._prepare_quic_attach()
    # The server ended before any poll saw the client, which Xpra then
    # disconnected normally.
    session.client = Client(None, 0)  # type: ignore[assignment]
    session.remote = Client(0)  # type: ignore[assignment]
    await session._confirm_quic_attach()
    assert remote.calls[-1] == ("secret-remove", session.quic_directory)
    await session._close_quic()


@pytest.mark.asyncio
async def test_attached_clients_are_read_from_public_xpra_info(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = _quic(tmp_path)
    session._remote_display = "wayland-3"
    replies = iter(
        (
            (
                0,
                (
                    f"clients=2\nclient.0.uuid={'c' * 40}\n"
                    f"client.0.session-id={'a' * 32}\n"
                    f"client.1.session-id={'b' * 32}\n"
                ),
            ),
            (0, "clients=0\nclients.unauthenticated=1\n"),
            (0, "server.mode=seamless\n"),
            (1, "clients=0\n"),
        )
    )
    programs: list[str] = []

    async def mux(program: str, _timeout: float = 15) -> tuple[int, bytes, bytes]:
        programs.append(program)
        status, stdout = next(replies)
        return status, stdout.encode(), b""

    monkeypatch.setattr(session, "_run_mux", mux)
    assert await session._attached_clients() == {"a" * 32, "b" * 32}
    assert await session._attached_clients() == frozenset()
    for _ in range(2):
        with pytest.raises(SSHError, match="cannot read the remote Xpra clients"):
            await session._attached_clients()
    assert shlex.split(programs[0])[:3] == ["xpra", "info", "wayland-3"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "code"),
    (
        (quic.PORTS_EXHAUSTED, "quic_ports_exhausted"),
        (quic.SOCKET_CREATION_ERROR, "quic_listener_failed"),
        (1, "xpra_start_failed"),
    ),
)
async def test_listener_outcomes_are_reported_without_fallback(
    tmp_path: Path, status: int, code: str
) -> None:
    session = _quic(tmp_path, quic_ports=(14600, 14601, 14602))
    session.quic_ports = (14600, 14602)
    session.remote = type(
        "Remote",
        (),
        {
            "returncode": status,
            "stdout_head": b"",
            "stdout_tail": session_module.BoundedTail(),
            "stderr_tail": session_module.BoundedTail(),
        },
    )()  # type: ignore[assignment]
    with pytest.raises(SSHError) as raised:
        await session._wait_ready()
    assert raised.value.code == code
    if code == "quic_ports_exhausted":
        # The message names the operator's range, not the filtered candidates.
        assert "14600-14602" in raised.value.message


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", sorted(quic.OUTCOMES))
async def test_a_persistent_service_reports_why_its_listener_never_came_up(
    tmp_path: Path, outcome: str
) -> None:
    session = _quic(tmp_path, persistent=True)

    class Service:
        def __init__(self) -> None:
            self.record: dict[str, Any] = {"display": None}
            self.outcome: str | None = None

        async def refresh(self) -> bool:
            self.outcome = outcome
            return False

    session.persistent = Service()  # type: ignore[assignment]
    with pytest.raises(SSHError) as raised:
        await session._wait_ready()
    assert raised.value.code == outcome


@pytest.mark.asyncio
async def test_remote_quic_operations_are_one_shot_payload_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = _quic(tmp_path)
    seen: list[tuple[str, bytes | None]] = []
    replies = iter(
        ((0, b'{"ok": true}'), (1, b'{"error": "quic_operation_failed"}'), (0, b"[]"))
    )

    async def mux(
        program: str, timeout: float = 15, data: bytes | None = None
    ) -> tuple[int, bytes, bytes]:
        seen.append((program, data))
        status, stdout = next(replies)
        return status, stdout, b""

    monkeypatch.setattr(session, "_run_mux", mux)
    assert await session._quic_call("secret-write", "/m", data=b"f" * 64) == {
        "ok": True
    }
    argv = shlex.split(seen[0][0])
    assert argv[:3] == ["python3", "-c", session_module.REMOTE_LOADER]
    assert argv[-2:] == ["secret-write", "/m"]
    assert seen[0][1] == b"f" * 64
    assert b"f" * 64 not in seen[0][0].encode()
    for _ in range(2):
        with pytest.raises(SSHError) as raised:
            await session._quic_call("facts")
        assert raised.value.code == "quic_operation_failed"


@pytest.mark.asyncio
async def test_ordinary_quic_server_runs_under_the_relay_with_its_listener(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = _quic(tmp_path)
    events: list[str] = []
    started: list[tuple[str, ...]] = []

    async def record(name: str) -> None:
        events.append(name)

    for name, label in (
        ("_check_local_capabilities", "local"),
        ("_check_remote_capabilities", "remote-check"),
        ("_wait_ready", "ready"),
        ("_start_client", "client"),
        ("_prepare_quic_attach", "quic-attach"),
        ("_confirm_quic_attach", "quic-confirm"),
        ("_close_quic", "quic-close"),
    ):
        monkeypatch.setattr(session, name, lambda label=label: record(label))
    monkeypatch.setattr(
        session, "_check_desktop_prerequisites", lambda side: record(f"optional-{side}")
    )

    async def host() -> str:
        events.append("quic-host")
        return "workstation.example"

    async def facts() -> None:
        events.append("quic-facts")
        session._quic_runtime = "/run/user/1000"
        session.quic_binds = ("::",)
        session.quic_ports = (14601, 14603)

    monkeypatch.setattr(session, "_resolve_quic_host", host)
    monkeypatch.setattr(session, "_check_remote_quic", facts)
    monkeypatch.setattr(session.master, "start", lambda: record("master-start"))
    monkeypatch.setattr(session.master, "close", lambda: record("master-close"))
    monkeypatch.setattr(
        session.master, "create_mux_wrapper", lambda _name: tmp_path / "wrapper"
    )
    monkeypatch.setattr(session, "_subscribe_logs", lambda _key: record("logs"))

    async def lifecycle() -> int:
        events.append("lifecycle")
        return 0

    monkeypatch.setattr(session, "_wait_lifecycle", lifecycle)

    class FakeRemote:
        def __init__(
            self, _master: object, argv: tuple[str, ...], **_kwargs: Any
        ) -> None:
            started.append(argv)

        async def start(self) -> None:
            events.append("remote-start")

        async def close(self) -> None:
            events.append("remote-close")

    monkeypatch.setattr(session_module, "OwnedRemoteProcess", FakeRemote)
    assert await session.run() == 0
    assert events == [
        "local",
        "optional-client",
        "quic-host",
        "master-start",
        "logs",
        "remote-check",
        "optional-server",
        "quic-facts",
        "remote-start",
        "ready",
        "quic-attach",
        "client",
        "quic-confirm",
        "lifecycle",
        "remote-close",
        "quic-close",
        "master-close",
    ]
    request = json.loads(base64.b64decode(started[0][-1]))
    assert request == {
        "ports": [14601, 14603],
        "binds": ["::"],
        "directory": f"/run/user/1000/{quic.MATERIAL_ROOT}/{session.session_id}",
    }
    assert json.loads(base64.b64decode(started[0][-2]))[:4] == list(
        session.server_argv()[:4]
    )


def test_quic_options_are_validated_even_for_ssh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "elsewindow.config.prepared_launcher", lambda path, _directory=None: path
    )
    for name in ("ssh", "false", "xpra"):
        executable = tmp_path / name
        executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        executable.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))

    def parse(*options: str) -> XpraConfig:
        return XpraConfig.from_namespace(
            build_parser().parse_args(
                ["--ssh-alias", "workstation", *options, "--", "xterm"]
            )
        )

    default = parse()
    assert default.transport == "ssh"
    assert default.quic_ports == tuple(range(14600, 14616))
    assert (default.quic_binds, default.quic_host) == ((), None)
    selected = parse(
        "--transport=quic",
        "--quic-ports=15000-15003",
        "--quic-bind=192.0.2.4",
        "--quic-bind=2001:DB8::4",
        "--quic-host=2001:db8::9",
    )
    assert selected.transport == "quic"
    assert selected.quic_ports == (15000, 15001, 15002, 15003)
    assert selected.quic_binds == ("192.0.2.4", "2001:db8::4")
    assert selected.quic_host == "2001:db8::9"
    for invalid in (
        "--quic-ports=14500",
        "--quic-ports=80",
        "--quic-bind=host.example",
        "--quic-host=user@host",
        "--quic-host=quic://host",
        "--quic-host=fe80::1%eth0",
        "--transport=udp",
    ):
        with pytest.raises(SystemExit):
            parse("--transport=ssh", invalid)
    # A namespace built without the parser is validated by the configuration.
    namespace = build_parser().parse_args(["--ssh-alias", "workstation", "--", "x"])
    for name, value in (
        ("quic_bind", ["0.0.0.0", "0.0.0.0"]),
        ("quic_host", "fe80::1%eth0"),
        ("quic_ports", "80"),
    ):
        with pytest.raises(SSHError) as raised:
            XpraConfig.from_namespace(replace_namespace(namespace, **{name: value}))
        assert raised.value.code == "invalid_configuration"


def replace_namespace(namespace: Any, **changes: Any) -> Any:
    import argparse

    return argparse.Namespace(**(vars(namespace) | changes))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("script", "available"),
    (
        ("print('1.2.0')", True),
        ("print('1.1.9')", False),
        ("raise SystemExit(1)", False),
    ),
)
async def test_local_quic_support_is_checked_in_the_xpra_environment(
    tmp_path: Path, script: str, available: bool
) -> None:
    launcher = tmp_path / "venv/bin/xpra"
    launcher.parent.mkdir(parents=True)
    python = launcher.with_name("python")
    python.write_text(
        f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -c {shlex.quote(script)}\n"
    )
    python.chmod(0o755)
    session = _quic(tmp_path, xpra_path=launcher)
    if available:
        await session._check_local_quic()
        return
    with pytest.raises(SSHError) as raised:
        await session._check_local_quic()
    assert raised.value.code == "quic_unavailable"
    assert "python3-aioquic" in raised.value.message


@pytest.mark.asyncio
async def test_an_invalid_listener_report_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, certificate: str
) -> None:
    remote = Remote("not a certificate", [["::", 14601]])
    session = _attach_session(tmp_path, monkeypatch, remote)
    with pytest.raises(SSHError) as raised:
        await session._prepare_quic_attach()
    assert raised.value.code == "quic_operation_failed"


@pytest.mark.asyncio
async def test_a_failed_secret_removal_is_reported_but_not_fatal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, certificate: str
) -> None:
    remote = Remote(certificate, [["::", 14601]])
    session = _attach_session(tmp_path, monkeypatch, remote)
    await session._prepare_quic_attach()
    emitted: list[str] = []
    monkeypatch.setattr(
        session.journal, "emit", lambda _priority, text: emitted.append(text)
    )

    async def lost(*_arguments: str, data: bytes | None = None) -> dict[str, Any]:
        raise SSHError("connection_lost", "SSH master was lost")

    monkeypatch.setattr(session, "_quic_call", lost)
    await session._close_quic()
    assert any("removes it within two minutes" in text for text in emitted)
    assert session.quic_local is not None and not session.quic_local.exists()


@pytest.mark.asyncio
async def test_attach_confirmation_survives_a_late_info_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, certificate: str
) -> None:
    remote = Remote(certificate, [["::", 14601]])
    session = _attach_session(tmp_path, monkeypatch, remote)
    await session._prepare_quic_attach()
    answers: list[Any] = [
        SSHError("xpra_probe_timeout", "remote Xpra probe timed out"),
        SSHError("quic_operation_failed", "cannot read the remote Xpra clients"),
        frozenset({"b" * 32}),
    ]

    async def attached() -> frozenset[str]:
        answer = answers.pop(0)
        if isinstance(answer, SSHError):
            raise answer
        return answer

    monkeypatch.setattr(session, "_attached_clients", attached)
    session.client = Client(None)  # type: ignore[assignment]
    await session._confirm_quic_attach()
    assert remote.removed == [remote.secret]


@pytest.mark.asyncio
async def test_attach_confirmation_notices_a_persistent_server_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, certificate: str
) -> None:
    remote = Remote(certificate, [["::", 14601]])
    session = _attach_session(tmp_path, monkeypatch, remote)
    await session._prepare_quic_attach()

    class Ended:
        async def refresh(self) -> bool:
            return False

    monkeypatch.setattr(session_module, "LOCAL_PROCESS_STOP_TIMEOUT", 0.01)
    session.persistent = Ended()  # type: ignore[assignment]
    session.client = Client(None)  # type: ignore[assignment]
    with pytest.raises(SSHError) as raised:
        await session._confirm_quic_attach()
    assert raised.value.code == "xpra_server_exited"


@pytest.mark.asyncio
async def test_resumed_listener_differences_are_announced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, certificate: str
) -> None:
    remote = Remote(certificate, [["0.0.0.0", 14605], ["::", 14605]])
    session = _attach_session(tmp_path, monkeypatch, remote)
    session.config = replace(
        session.config, quic_binds=("192.0.2.4",), quic_ports=(15000,)
    )
    emitted: list[str] = []
    monkeypatch.setattr(
        session.journal, "emit", lambda _priority, text: emitted.append(text)
    )
    listener = {
        "directory": f"/run/user/1/{quic.MATERIAL_ROOT}/{'d' * 64}",
        "binds": ["0.0.0.0", "::"],
        "port": 14605,
        "cert_sha256": quic.certificate_sha256(certificate),
    }
    session.persistent = Record({"transport": "quic", "quic": listener})  # type: ignore[assignment]
    await session._prepare_quic_attach()
    assert any("--quic-bind applies only to new sessions" in text for text in emitted)
    assert any("--quic-ports applies only to new sessions" in text for text in emitted)
    await session._close_quic()
    ssh = XpraSession(_config(tmp_path))
    notices: list[str] = []
    monkeypatch.setattr(
        ssh.journal, "emit", lambda _priority, text: notices.append(text)
    )
    ssh._resume_notices(listener)
    assert notices and "keeps its QUIC listener on UDP port 14605" in notices[0]
