# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Persistent ownership, inert argv transport, consent and service policy."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import pty
import shlex
import signal
import subprocess
import sys
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from ssh_wrapper.errors import SSHError

from elsewindow import _persistent_agent as agent
from elsewindow import persistent, terminal
from elsewindow.config import DEFAULT_CLIPBOARD_POLICY, MAX_APPLICATION_BYTES
from elsewindow.desktop import (
    MAX_APPLICATION_ENVIRONMENT_BYTES,
    SYSTEM_PYTHON,
    application_argv,
)
from elsewindow.journal import remote_source
from elsewindow.live_config import DEFAULT_ENCODING_PROFILE
from elsewindow.session import build_server_argv


@pytest.fixture
def registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    tmp_path.chmod(0o700)
    monkeypatch.setattr(agent, "state_root", lambda: tmp_path)
    monkeypatch.setattr(agent, "unit_state", lambda _key: {})
    # Registry tests must not depend on the test container having booted systemd.
    monkeypatch.setattr(
        agent, "log_session", lambda key: agent.digest(["test-machine", key])
    )
    previous = signal.getsignal(signal.SIGHUP)
    yield tmp_path
    signal.signal(signal.SIGHUP, previous)


def request(*arguments: str) -> dict[str, Any]:
    application = (sys.executable, *arguments)
    return {
        "application": list(application),
        "server": list(
            build_server_argv(
                application,
                "fixture",
                DEFAULT_ENCODING_PROFILE,
                DEFAULT_CLIPBOARD_POLICY,
                persistent=True,
            )
        ),
    }


def test_creation_uses_owned_cgroup_and_lossless_child_argv(
    registry: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands: list[tuple[str, ...]] = []

    def run(*argv: str) -> subprocess.CompletedProcess[str]:
        commands.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(agent, "run", run)
    payload = request(
        "-c", "print('test')", "one two", "", "line\nvalue", "$literal;value"
    )
    public = agent.ensure(payload, "encoded-source")
    record = agent.read_record(registry, public["key"])
    assert record is not None
    assert public["created"]
    assert public["key"] == agent.digest(
        agent.canonical_application(payload["application"])
    )
    assert record["server"] != payload["server"]
    child = next(
        arg.partition("=")[2]
        for arg in record["server"]
        if arg.startswith("--start-child=")
    )
    argv = shlex.split(child)
    assert argv[:4] == [SYSTEM_PYTHON, "-I", "-c", agent.APP_LOADER]
    assert json.loads(base64.b64decode(argv[-2])) == {
        "argv": agent.canonical_application(payload["application"]),
        "environment": {},
    }
    command = commands[0]
    for option in (
        "--user",
        "--collect",
        "--service-type=exec",
        "--expand-environment=no",
        "--property=Restart=no",
        "--property=KillMode=control-group",
    ):
        assert option in command
    assert "--scope" not in command
    assert command[-3:] == (
        "encoded-source",
        "serve",
        agent.encode(
            {
                "key": public["key"],
                "token": public["token"],
                "log_session": public["log_session"],
                "log_level": record["log_level"],
            }
        ),
    )
    assert (registry / f"{public['key']}.json").stat().st_mode & 0o077 == 0
    assert "--property=StandardOutput=journal" in command
    assert "--property=StandardError=journal" in command
    assert record["log_level"] == "warning"


def test_identity_preserves_argument_boundaries_and_executable_symlinks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alias = tmp_path / "alias"
    alias.symlink_to(sys.executable)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path))
    assert agent.canonical_application(["alias", "a"]) == [str(alias), "a"]
    assert agent.canonical_application(["./alias", "a"]) == [str(alias), "a"]
    assert agent.canonical_application(
        [str(alias), "a"]
    ) != agent.canonical_application([sys.executable, "a"])
    assert agent.digest([sys.executable, "a b"]) != agent.digest(
        [sys.executable, "a", "b"]
    )
    assert agent.digest([sys.executable, ""]) != agent.digest([sys.executable])


def test_explicit_application_path_controls_remote_executable_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    application = tmp_path / "environment-fixture"
    application.symlink_to(sys.executable)
    monkeypatch.setenv("PATH", "/missing")
    assert agent.canonical_application(
        [application.name, "argument"], {"PATH": str(tmp_path)}
    ) == [str(application), "argument"]
    with pytest.raises(agent.AgentError, match="not found"):
        agent.canonical_application([application.name])


def test_persistent_environment_is_applied_and_must_match_on_resume(
    registry: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands: list[tuple[str, ...]] = []

    def run(*argv: str) -> subprocess.CompletedProcess[str]:
        commands.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(agent, "run", run)
    payload = request(
        "-c",
        "import json,os;print(json.dumps({k:os.environ[k] for k in ('APP_MODE','EMPTY')}))",
    )
    values = {"APP_MODE": "literal $HOME; value=one\nnext", "EMPTY": ""}
    payload["application_environment"] = values
    created = agent.ensure(payload, "source")
    record = agent.read_record(registry, created["key"])
    assert record is not None
    assert record["application_environment"] == values
    assert "APP_MODE" not in record["environment"]
    assert "application_environment" not in created
    child = next(
        arg.partition("=")[2]
        for arg in record["server"]
        if arg.startswith("--start-child=")
    )
    result = subprocess.run(
        shlex.split(child), capture_output=True, timeout=10, check=False
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == values

    state = {"ActiveState": "active", "Description": agent.description(record)}
    monkeypatch.setattr(agent, "unit_state", lambda _key: state)
    reordered = dict(reversed(tuple(values.items())))
    assert agent.ensure(
        payload | {"application_environment": reordered}, "source"
    ) == created | {"created": False}
    for changed in ({}, values | {"APP_MODE": "changed"}):
        with pytest.raises(agent.AgentError) as raised:
            agent.ensure(payload | {"application_environment": changed}, "source")
        assert raised.value.code == "persistent_environment_mismatch"
    assert len(commands) == 1
    assert agent.read_record(registry, created["key"]) == record


def test_child_launcher_preserves_the_selected_virtual_environment() -> None:
    application = agent.canonical_application(
        [sys.executable, "-c", "import sys;print(sys.prefix)"]
    )
    completed = subprocess.run(
        application_argv(tuple(application)),
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0
    assert completed.stdout.strip() == sys.prefix


@pytest.mark.parametrize(
    "value",
    [
        [],
        ["/missing-application"],
        [""],
        ["bad\0value"],
        [sys.executable, 2],
        [sys.executable, "x" * 17000],
    ],
)
def test_invalid_application_is_rejected(value: Any) -> None:
    with pytest.raises(agent.AgentError, match="application"):
        agent.canonical_application(value)


def test_reuse_mismatch_stale_and_foreign_unit(
    registry: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands: list[tuple[str, ...]] = []

    def run(*argv: str) -> subprocess.CompletedProcess[str]:
        commands.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(agent, "run", run)
    payload = request("-c", "pass")
    created = agent.ensure(payload, "source")
    record = agent.read_record(registry, created["key"])
    assert record is not None
    state = {"ActiveState": "active", "Description": agent.description(record)}
    monkeypatch.setattr(agent, "unit_state", lambda _key: state)
    reused = agent.ensure(payload, "source")
    assert reused == created | {"created": False}
    assert len(commands) == 1
    assert agent.status(created)["ended"] is False
    assert agent.status(created | {"token": "changed"}) == {"ended": True}
    with pytest.raises(agent.AgentError, match="different server"):
        agent.ensure(
            payload | {"server": [*payload["server"], "--new-project-policy=value"]},
            "source",
        )
    with pytest.raises(agent.AgentError, match="logging settings"):
        agent.ensure(payload | {"log_level": "debug"}, "source")
    state["ActiveState"] = "deactivating"
    with pytest.raises(agent.AgentError, match="still stopping"):
        agent.ensure(payload, "source")
    state["Description"] = "unrelated user service"
    with pytest.raises(agent.AgentError, match="does not match"):
        agent.ensure(payload, "source")
    assert len(commands) == 1
    monkeypatch.setattr(agent, "unit_state", lambda _key: {})
    restarted = agent.ensure(payload, "source")
    assert restarted["key"] == created["key"]
    assert restarted["token"] != created["token"]


def test_resume_retains_effective_features_when_prerequisites_change(
    registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        agent, "run", lambda *args: subprocess.CompletedProcess(args, 0, "", "")
    )
    payload = request("-c", "pass")
    requested_server = payload["server"]
    original_features = {
        "notifications": False,
        "encoding_profile": DEFAULT_ENCODING_PROFILE,
    }
    payload.update(
        requested_server=requested_server,
        server=[
            arg.replace("--notifications=yes", "--notifications=no")
            for arg in requested_server
        ],
        server_features=original_features,
    )
    created = agent.ensure(payload, "source")
    record = agent.read_record(registry, created["key"])
    assert record is not None
    monkeypatch.setattr(
        agent,
        "unit_state",
        lambda _key: {
            "ActiveState": "active",
            "Description": agent.description(record),
        },
    )
    repaired = payload | {
        "server": requested_server,
        "server_features": original_features | {"notifications": True},
    }
    resumed = agent.ensure(repaired, "source")
    assert resumed == created | {"created": False}
    assert resumed["server_features"] == original_features
    with pytest.raises(agent.AgentError, match="different server"):
        agent.ensure(
            repaired
            | {"requested_server": [*requested_server, "--new-project-policy=value"]},
            "source",
        )


def test_simultaneous_creators_submit_exactly_one_service(
    registry: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state: dict[str, str] = {}
    launches = []
    monkeypatch.setattr(agent.signal, "signal", lambda *_args: None)
    monkeypatch.setattr(agent, "unit_state", lambda _key: state)

    def run(*command: str) -> subprocess.CompletedProcess[str]:
        launches.append(command)
        record = agent.read_record(
            registry,
            agent.digest(agent.canonical_application(request()["application"])),
        )
        assert record is not None
        state.update(ActiveState="active", Description=agent.description(record))
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(agent, "run", run)
    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(
            executor.map(lambda _index: agent.ensure(request(), "source"), range(4))
        )
    assert len(launches) == 1
    assert sum(result["created"] for result in results) == 1
    assert len({result["token"] for result in results}) == 1


def test_pid_reuse_is_not_owned() -> None:
    record = {
        "key": "a" * 64,
        "token": "b" * 32,
        "worker_pid": os.getpid(),
        "worker_start": "0",
        "invocation": "c" * 32,
    }
    state = {
        "Description": agent.description(record),
        "MainPID": str(os.getpid()),
        "InvocationID": record["invocation"],
    }
    with pytest.raises(agent.AgentError, match="identity changed"):
        agent.verify_unit(record, state)
    record["worker_start"] = agent.process_start(os.getpid())
    agent.verify_unit(record, state)


def test_log_identity_is_stable_and_separates_hosts_accounts_and_applications(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = "a" * 64
    monkeypatch.setattr(Path, "read_text", lambda _path: "b" * 32)
    monkeypatch.setattr(agent.os, "getuid", lambda: 1000)
    first = agent.log_session(key)
    assert first == agent.log_session(key)
    assert first != agent.log_session("c" * 64)
    monkeypatch.setattr(agent.os, "getuid", lambda: 1001)
    account = agent.log_session(key)
    monkeypatch.setattr(Path, "read_text", lambda _path: "d" * 32)
    host = agent.log_session(key)
    assert len({first, account, host}) == 3
    monkeypatch.setattr(Path, "read_text", lambda _path: "invalid")
    with pytest.raises(agent.AgentError, match="machine identity"):
        agent.log_session(key)


def test_state_symlinks_and_permissions_are_rejected(registry: Path) -> None:
    key = "a" * 64
    path = registry / f"{key}.lock"
    path.symlink_to(registry / "other")
    with pytest.raises(OSError), agent.locked(registry, key):
        pytest.fail("symlink lock accepted")
    with pytest.raises(agent.AgentError), agent.locked(registry, "../unsafe"):
        pytest.fail("path traversal accepted")
    registry.chmod(0o755)
    with pytest.raises(agent.AgentError, match="permissions"):
        agent.secure_directory(registry)


@pytest.mark.parametrize(
    "answer,accepted",
    [
        (b"y\n", True),
        (b"yes\n", True),
        (b"\n", False),
        (b"Y\n", True),
        (b"no\n", False),
        (b"yes please\n", False),
    ],
)
def test_terminal_consent(
    answer: bytes, accepted: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        reader, writer = pty.openpty()
        monkeypatch.setattr(terminal, "open_terminal", lambda: os.dup(writer))
        try:
            task = asyncio.create_task(persistent.confirm_linger())
            await asyncio.sleep(0)
            assert persistent.LINGER_PROMPT.encode() in os.read(reader, 1024)
            os.write(reader, answer)
            if accepted:
                await asyncio.wait_for(task, 1)
            else:
                with pytest.raises(SSHError, match="not enabled"):
                    await asyncio.wait_for(task, 1)
        finally:
            os.close(reader)
            os.close(writer)

    asyncio.run(scenario())


def test_source_payload_runs_as_standard_library_only() -> None:
    source = remote_source(Path(agent.__file__).read_text())
    completed = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            agent.LOADER,
            source,
            "invalid-action",
            agent.encode({}),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 1
    assert json.loads(completed.stdout)["error"] == "persistent_operation_failed"
    assert not completed.stderr


def test_controller_rechecks_linger_and_never_emits_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    record = {
        "key": "a" * 64,
        "log_session": "d" * 64,
        "token": "b" * 32,
        "argv_sha256": "c" * 64,
        "session_name": "elsewindow-" + "a" * 16,
        "display": None,
        "created": True,
    }

    async def mux(command: str, _timeout: float) -> tuple[int, bytes, bytes]:
        action = shlex.split(command)[-2]
        payload = json.loads(base64.b64decode(shlex.split(command)[-1]))
        if "application" in payload:
            assert payload["application_environment"] == {"APP_MODE": "explicit"}
        calls.append(action)
        result = (
            {"linger": "enable-linger" in calls, "manager": True}
            if action == "probe"
            else record
            if action in {"ensure", "identify"}
            else {"ended": True}
        )
        return 0, json.dumps(result).encode(), b""

    async def interactive(command: str) -> None:
        calls.append(shlex.split(command)[-2])

    async def confirm() -> None:
        calls.append("consent")

    monkeypatch.setattr(persistent, "confirm_linger", confirm)

    async def scenario() -> None:
        controller = persistent.PersistentSession(
            mux, interactive, 0.01, application_environment=(("APP_MODE", "explicit"),)
        )
        session = await controller.identify(("application",))
        assert session == record["log_session"]
        controller.journal.flush(session)
        await controller.start(("application",), ("server",))
        assert await controller.wait() == 0

    asyncio.run(scenario())
    assert calls == [
        "identify",
        "probe",
        "consent",
        "enable-linger",
        "probe",
        "ensure",
        "status",
    ]


@pytest.mark.asyncio
async def test_large_launch_payload_is_sent_once_and_rebuilt_remotely(
    registry: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    application = (
        sys.executable,
        "\n" * (MAX_APPLICATION_BYTES - len(sys.executable.encode())),
    )
    name = "APP_VALUE"
    values = ((name, "\n" * (MAX_APPLICATION_ENVIRONMENT_BYTES - len(name) - 2)),)
    server = build_server_argv(
        application,
        "fixture",
        DEFAULT_ENCODING_PROFILE,
        DEFAULT_CLIPBOARD_POLICY,
        persistent=True,
        application_environment=values,
    )
    monkeypatch.setattr(
        agent, "run", lambda *argv: subprocess.CompletedProcess(argv, 0, "", "")
    )

    async def mux(command: str, _timeout: float) -> tuple[int, bytes, bytes]:
        # SSH and the remote shell must each be able to pass this as one argument.
        process = await asyncio.create_subprocess_exec("/usr/bin/true", command)
        assert await asyncio.wait_for(process.wait(), 5) == 0
        source, action, encoded = shlex.split(command)[-3:]
        assert action == "ensure"
        payload = json.loads(base64.b64decode(encoded))
        for field in ("server", "requested_server"):
            assert "--start-child=" in payload[field]
        result = agent.ensure(payload, source)
        return 0, json.dumps(result).encode(), b""

    async def interactive(_command: str) -> None:
        raise AssertionError("unexpected interactive command")

    controller = persistent.PersistentSession(
        mux, interactive, 0.01, application_environment=values
    )
    controller._prepared = True
    controller.journal.flush(agent.log_session(agent.digest(list(application))))
    try:
        await controller.start(application, server, requested_server=server)
        record = agent.read_record(registry, controller.record["key"])
        assert record is not None
        child = next(
            arg.partition("=")[2]
            for arg in record["server"]
            if arg.startswith("--start-child=")
        )
        assert json.loads(base64.b64decode(shlex.split(child)[-2])) == {
            "argv": list(application),
            "environment": dict(values),
        }
    finally:
        controller.journal.close()


@pytest.mark.parametrize("exit_code", [0, 23, None])
def test_supervisor_reaps_notification_bus_and_cleans_after_exit_or_bus_failure(
    registry: Path, monkeypatch: pytest.MonkeyPatch, exit_code: int | None
) -> None:
    key, token = "a" * 64, "b" * 32
    record = {
        "schema": agent.SCHEMA,
        "key": key,
        "log_session": "d" * 64,
        "token": token,
        "cwd": str(registry),
        "environment": {},
        "server": [
            sys.executable,
            "-c",
            (
                "import os,sys,time;from pathlib import Path;"
                "Path('bus-pid').write_text(os.environ.get('DBUS_SESSION_BUS_PID','0'));"
                f"print('wayland-4',flush=True);time.sleep(0.1);sys.exit({exit_code})"
            ),
        ],
    }
    agent.write_record(registry, record)
    writes: list[dict[str, Any]] = []
    original = agent.write_record

    def capture(root: Path, value: dict[str, Any]) -> None:
        writes.append(dict(value))
        original(root, value)

    monkeypatch.setattr(agent, "write_record", capture)
    monkeypatch.setenv("INVOCATION_ID", "c" * 32)
    monkeypatch.chdir(registry)
    if exit_code is None:
        monkeypatch.setattr(
            "elsewindow.session_bus.DBUS_DAEMON", str(registry / "missing-daemon")
        )
    signals = {
        selected: signal.getsignal(selected)
        for selected in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT)
    }
    try:
        agent.serve({"key": key, "token": token})
    finally:
        for selected, handler in signals.items():
            signal.signal(selected, handler)
    assert agent.read_record(registry, key) is None
    assert writes[-1]["display"] == "wayland-4"
    assert writes[-1]["worker_start"] == agent.process_start(os.getpid())
    assert writes[-1]["invocation"] == "c" * 32
    assert agent.process_start(writes[-1]["xpra_pid"]) == ""
    bus_pid = int((registry / "bus-pid").read_text())
    if exit_code is None:
        assert bus_pid == 0
    else:
        assert bus_pid > 0 and agent.process_start(bus_pid) == ""


def test_quic_listener_is_validated_recorded_and_published(
    registry: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from elsewindow import quic

    monkeypatch.setattr(
        agent, "run", lambda *argv: subprocess.CompletedProcess(argv, 0, "", "")
    )
    listener = {"ports": [14600, 14601], "binds": ["::"]}
    for invalid in (
        {"ports": [], "binds": ["::"]},
        {"ports": [14500], "binds": ["::"]},
        {"ports": [1024], "binds": ["::"]},
        {"ports": [14600, 14600], "binds": ["::"]},
        {"ports": ["14600"], "binds": ["::"]},
        {"ports": [14600], "binds": []},
        {"ports": [14600], "binds": ["0::0"]},
        {"ports": [14600], "binds": ["host.example"]},
        {"ports": [14600]},
    ):
        with pytest.raises(agent.AgentError, match="QUIC listener"):
            agent.ensure(request() | {"quic": invalid}, "source")
    public = agent.ensure(request() | {"quic": listener}, "source")
    record = agent.read_record(registry, public["key"])
    assert record is not None and record["schema"] == agent.QUIC_SCHEMA
    assert record["transport"] == public["transport"] == "quic"
    directory = quic.material_directory(str(registry.parent), public["key"])
    assert record["quic"] == listener | {
        "directory": directory,
        "port": None,
        "cert_sha256": None,
    }
    assert public["quic"] == {
        "directory": directory,
        "binds": ["::"],
        "port": None,
        "cert_sha256": None,
    }
    # The listener belongs to the running service; a resume cannot change it.
    monkeypatch.setattr(
        agent,
        "unit_state",
        lambda _key: {
            "LoadState": "loaded",
            "ActiveState": "active",
            "Description": agent.description(record),
        },
    )
    assert agent.ensure(request(), "source")["quic"] == public["quic"]


def test_ssh_services_keep_the_schema_earlier_releases_read(
    registry: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        agent, "run", lambda *argv: subprocess.CompletedProcess(argv, 0, "", "")
    )
    public = agent.ensure(request(), "source")
    record = agent.read_record(registry, public["key"])
    assert record is not None and record["schema"] == agent.SCHEMA == 1
    assert record["transport"] == "ssh" and record["quic"] is None


def test_schema_one_records_resume_as_ssh_sessions(registry: Path) -> None:
    key = "a" * 64
    record = {"schema": 1, "key": key, "token": "b" * 32}
    agent.write_record(registry, record)
    stored = agent.read_record(registry, key)
    assert stored is not None
    public = agent.public_record(stored)
    assert public["transport"] == "ssh" and public["quic"] is None
    agent.write_record(registry, record | {"schema": 3})
    with pytest.raises(agent.AgentError, match="invalid persistent session record"):
        agent.read_record(registry, key)


def test_quic_service_retries_a_lost_port_and_records_its_exact_server(
    registry: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    from elsewindow import quic

    runtime = tmp_path_factory.mktemp("runtime")
    runtime.chmod(0o700)
    key, token = "a" * 64, "b" * 32
    directory = runtime / quic.MATERIAL_ROOT / key
    server = [
        sys.executable,
        "-c",
        (
            "import sys;"
            "sys.exit(22) if '--bind-quic=[::]:14600,retry=yes' in sys.argv else None;"
            "print('wayland-5',flush=True)"
        ),
    ]
    record = {
        "schema": agent.SCHEMA,
        "key": key,
        "log_session": "d" * 64,
        "token": token,
        "cwd": str(registry),
        "environment": {},
        "server": server,
        "transport": "quic",
        "quic": {
            "ports": [14599, 14600, 14601],
            "binds": ["::"],
            "directory": str(directory),
            "port": None,
            "cert_sha256": None,
        },
    }
    agent.write_record(registry, record)
    writes: list[dict[str, Any]] = []
    original = agent.write_record

    def capture(root: Path, value: dict[str, Any]) -> None:
        writes.append(json.loads(json.dumps(value)))
        original(root, value)

    monkeypatch.setattr(agent, "write_record", capture)
    taken = {14599}

    def busy(proc: Path | None = None) -> set[int]:
        return set(taken)

    # The fake Xpra loses port 14600 to another socket, like a bind race.
    original_popen = subprocess.Popen

    def popen(argv: list[str], **options: Any) -> subprocess.Popen[bytes]:
        if "--bind-quic=[::]:14600,retry=yes" in argv:
            taken.add(14600)
        return original_popen(argv, **options)

    monkeypatch.setattr(quic, "busy_udp_ports", busy)
    monkeypatch.setattr(agent.subprocess, "Popen", popen)
    monkeypatch.setenv("INVOCATION_ID", "c" * 32)
    monkeypatch.chdir(registry)
    signals = {
        selected: signal.getsignal(selected)
        for selected in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT)
    }
    try:
        agent.serve({"key": key, "token": token})
    finally:
        for selected, handler in signals.items():
            signal.signal(selected, handler)
    final = writes[-1]
    expected = [*server, *quic.server_options(("::",), 14601, str(directory))]
    assert final["display"] == "wayland-5"
    assert final["server"] == expected
    assert final["argv_sha256"] == agent.digest(["xpra", *expected[3:]])
    assert final["quic"]["port"] == 14601
    assert len(final["quic"]["cert_sha256"]) == 64
    assert [write["quic"]["port"] for write in writes if "xpra_pid" in write][:2] == [
        14600,
        14601,
    ]
    assert not directory.exists()
    assert agent.read_record(registry, key) is None


@pytest.mark.parametrize(
    ("taken", "outcome"),
    (({14600, 14601}, "quic_ports_exhausted"), (set(), "quic_listener_failed")),
)
def test_quic_service_records_why_its_listener_never_came_up(
    registry: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
    taken: set[int],
    outcome: str,
) -> None:
    from elsewindow import quic

    runtime = tmp_path_factory.mktemp("runtime")
    runtime.chmod(0o700)
    key, token = "a" * 64, "b" * 32
    record = {
        "schema": agent.QUIC_SCHEMA,
        "key": key,
        "log_session": "d" * 64,
        "token": token,
        "cwd": str(registry),
        "environment": {},
        "server": [sys.executable, "-c", "raise SystemExit(22)"],
        "transport": "quic",
        "quic": {
            "ports": [14600, 14601],
            "binds": ["::"],
            "directory": str(runtime / quic.MATERIAL_ROOT / key),
            "port": None,
            "cert_sha256": None,
        },
    }
    agent.write_record(registry, record)
    monkeypatch.setattr(quic, "busy_udp_ports", lambda proc=None: set(taken))
    monkeypatch.setenv("INVOCATION_ID", "c" * 32)
    monkeypatch.chdir(registry)
    signals = {
        selected: signal.getsignal(selected)
        for selected in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT)
    }
    try:
        agent.serve({"key": key, "token": token})
    finally:
        for selected, handler in signals.items():
            signal.signal(selected, handler)
    assert agent.read_record(registry, key) is None
    assert agent.status({"key": key, "token": token}) == {
        "ended": True,
        "outcome": outcome,
    }
    assert agent.status({"key": key, "token": "e" * 32}) == {"ended": True}
    # A new service of the same key forgets the previous outcome.
    monkeypatch.setattr(
        agent, "run", lambda *argv: subprocess.CompletedProcess(argv, 0, "", "")
    )
    monkeypatch.setattr(agent, "digest", lambda _value: key)
    agent.ensure(request(), "source")
    assert not (registry / f"{key}.outcome").exists()


def test_quic_service_without_a_certificate_ends_and_keeps_refused_files(
    registry: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    from elsewindow import quic

    runtime = tmp_path_factory.mktemp("runtime")
    runtime.chmod(0o700)
    key, token = "a" * 64, "b" * 32
    # Someone made the material directory readable for others.
    directory = runtime / quic.MATERIAL_ROOT / key
    directory.mkdir(parents=True)
    directory.parent.chmod(0o700)
    directory.chmod(0o755)
    (directory / quic.KEY_NAME).write_text("foreign", encoding="utf-8")
    agent.write_record(
        registry,
        {
            "schema": agent.QUIC_SCHEMA,
            "key": key,
            "log_session": "d" * 64,
            "token": token,
            "cwd": str(registry),
            "environment": {},
            "server": [sys.executable, "-c", "raise SystemExit(0)"],
            "transport": "quic",
            "quic": {
                "ports": [14600],
                "binds": ["::"],
                "directory": str(directory),
                "port": None,
                "cert_sha256": None,
            },
        },
    )
    monkeypatch.setenv("INVOCATION_ID", "c" * 32)
    monkeypatch.chdir(registry)
    signals = {
        selected: signal.getsignal(selected)
        for selected in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT)
    }
    try:
        with pytest.raises(agent.AgentError, match="cannot create the remote QUIC"):
            agent.serve({"key": key, "token": token})
    finally:
        for selected, handler in signals.items():
            signal.signal(selected, handler)
    assert agent.read_record(registry, key) is None
    assert (directory / quic.KEY_NAME).read_text(encoding="utf-8") == "foreign"


def test_linger_queries_and_activation_are_uid_scoped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commands: list[tuple[str, ...]] = []
    enabled = False

    def run(*argv: str) -> subprocess.CompletedProcess[str]:
        nonlocal enabled
        commands.append(argv)
        if "enable-linger" in argv:
            enabled = True
        return subprocess.CompletedProcess(argv, 0, "yes\n" if enabled else "no\n", "")

    monkeypatch.setattr(agent, "run", run)
    monkeypatch.setattr(agent.os, "access", lambda _path, _mode: True)
    monkeypatch.setattr(agent, "runtime_directory", lambda: Path("/private/runtime"))
    assert agent.prerequisites() == {"linger": False, "manager": False}
    assert agent.enable_linger() == {"linger": True}
    assert agent.prerequisites() == {"linger": True, "manager": True}
    assert (
        "/usr/bin/loginctl",
        "--no-ask-password",
        "enable-linger",
        str(os.getuid()),
    ) in commands
    assert commands[-1] == ("/usr/bin/systemctl", "--user", "show-environment")


def test_linger_sudo_fallback_does_not_capture_the_terminal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    values = iter((False, True))
    monkeypatch.setattr(agent, "linger_enabled", lambda: next(values))
    monkeypatch.setattr(agent.os, "access", lambda _path, _mode: True)
    monkeypatch.setattr(
        agent, "run", lambda *argv: subprocess.CompletedProcess(argv, 1, "", "")
    )
    calls = []

    def sudo(
        command: tuple[str, ...], **kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(agent.subprocess, "run", sudo)
    assert agent.enable_linger() == {"linger": True}
    assert calls == [
        (
            ("/usr/bin/sudo", "/usr/bin/loginctl", "enable-linger", str(os.getuid())),
            {"check": False},
        )
    ]


@pytest.mark.parametrize(
    "payload",
    [
        b"",
        b"[]",
        b"not-json",
        b'{"error":"unknown","message":"private secret"}',
        b'{"error":"persistent_identity_mismatch","message":"private secret"}',
    ],
)
def test_controller_rejects_invalid_replies_without_echoing_remote_data(
    payload: bytes,
) -> None:
    async def mux(_command: str, _timeout: float) -> tuple[int, bytes, bytes]:
        return 1, payload, b"private stderr"

    async def interactive(_command: str) -> None:
        pytest.fail("unexpected interactive mutation")

    async def scenario() -> None:
        with pytest.raises(SSHError) as raised:
            await persistent.PersistentSession(mux, interactive, 1).call("probe", {})
        assert "private" not in str(raised.value)

    asyncio.run(scenario())


def test_no_terminal_cannot_consent(monkeypatch: pytest.MonkeyPatch) -> None:
    def unavailable(*_args: Any) -> int:
        raise OSError("no controlling terminal")

    monkeypatch.setattr(terminal.os, "open", unavailable)
    with pytest.raises(SSHError) as raised:
        asyncio.run(persistent.confirm_linger())
    assert raised.value.code == "persistent_linger_consent_required"


def test_probe_fails_closed_without_systemd(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(agent.os, "access", lambda _path, _mode: False)
    assert agent.main(["source", "probe", agent.encode({})]) == 1
    assert (
        json.loads(capsys.readouterr().out)["error"] == "persistent_systemd_unavailable"
    )
    monkeypatch.setattr(agent.os, "access", lambda _path, _mode: True)
    monkeypatch.setattr(
        agent,
        "run",
        lambda *argv: subprocess.CompletedProcess(argv, 1, "", "private diagnostic"),
    )
    with pytest.raises(agent.AgentError, match="cannot query"):
        agent.linger_enabled()
    with pytest.raises(agent.AgentError, match="cannot inspect"):
        agent.unit_state("a" * 64)


@pytest.mark.asyncio
@pytest.mark.parametrize("recorded", (False, True))
async def test_missing_persistence_only_falls_back_without_recorded_state(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], recorded: bool
) -> None:
    async def mux(_command: str, _timeout: float) -> tuple[int, bytes, bytes]:
        pytest.fail("unexpected SSH command")

    async def interactive(_command: str) -> None:
        pytest.fail("missing prerequisites never grant consent")

    controller = persistent.PersistentSession(
        mux, interactive, 1, application_environment=(("PATH", "/application-bin"),)
    )
    calls = []

    async def call(action: str, request: dict[str, Any]) -> dict[str, Any]:
        calls.append(action)
        if action == "probe":
            raise SSHError("persistent_systemd_unavailable", "missing")
        assert action == "ordinary-fallback" and request["application"] == [
            "application"
        ]
        assert request["application_environment"] == {"PATH": "/application-bin"}
        return {"allowed": not recorded}

    monkeypatch.setattr(controller, "call", call)
    try:
        if recorded:
            with pytest.raises(SSHError, match="missing"):
                await controller.prepare(("application",))
        else:
            assert await controller.prepare(("application",)) is False
        assert calls == ["probe", "ordinary-fallback"]
        output = capsys.readouterr().err
        assert (
            "no duplicate" if recorded else "libpam-systemd dbus-user-session"
        ) in output
        if not recorded:
            assert "disconnecting the client or SSH will stop" in output
    finally:
        controller.journal.close()


def account_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Stand in for this account's directory below /run/user."""
    monkeypatch.setattr(agent, "RUNTIME_BASE", tmp_path)
    monkeypatch.setenv("XDG_RUNTIME_DIR", "")
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "")
    runtime = tmp_path / str(os.getuid())
    runtime.mkdir(mode=0o700)
    return runtime


def test_a_runtime_directory_without_sessions_refuses_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A container can have one of root, where its host's sockets are mounted."""
    runtime = account_runtime(tmp_path, monkeypatch)
    request = {"xpra": "~/.local/bin/xpra"}
    payload = {"application": [sys.executable, "-c", "pass"]}
    runtime.chmod(0o755)
    assert agent.list_sessions(request) == {"running": []}
    assert agent.ordinary_fallback(payload) == {"allowed": True}
    # Recorded sessions in an open directory of this account stay an error.
    (runtime / "elsewindow-persistent").mkdir(mode=0o700)
    with pytest.raises(agent.AgentError, match="unsafe"):
        agent.list_sessions(request)
    # Whatever another owner keeps there is not this account's.
    owner = os.getuid() + 1
    monkeypatch.setattr(agent.os, "getuid", lambda: owner)
    runtime.rename(tmp_path / str(owner))
    assert agent.list_sessions(request) == {"running": []}
    assert agent.ordinary_fallback(payload) == {"allowed": True}


def test_ordinary_fallback_checks_current_secure_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = account_runtime(tmp_path, monkeypatch) / "elsewindow-persistent"
    root.mkdir(mode=0o700)
    application = [sys.executable, "-c", "pass"]
    payload = {"application": application}
    key = agent.digest(agent.canonical_application(application))
    assert agent.ordinary_fallback(payload) == {"allowed": True}
    agent.write_record(root, {"schema": agent.SCHEMA, "key": key, "token": "a" * 32})
    assert agent.ordinary_fallback(payload) == {"allowed": False}
    (root / f"{key}.json").chmod(0o644)
    with pytest.raises(agent.AgentError, match="unsafe"):
        agent.ordinary_fallback(payload)


def test_client_record_checks_the_listener_and_fixes_ssh_servers_at_once() -> None:
    base = {
        "key": "a" * 64,
        "log_session": "d" * 64,
        "token": "b" * 32,
        "argv_sha256": "c" * 64,
        "session_name": "elsewindow-" + "a" * 16,
        "display": None,
        "created": True,
    }

    async def mux(_command: str, _timeout: float) -> tuple[int, bytes, bytes]:
        return 0, json.dumps(base).encode(), b""

    async def interactive(_command: str) -> None:
        raise AssertionError("unexpected interactive command")

    async def scenario() -> None:
        listener = {
            "directory": "/run/user/1/elsewindow-quic/" + "a" * 64,
            "binds": ["::"],
            "port": None,
            "cert_sha256": None,
        }
        for transport, quic, valid in (
            ("ssh", None, True),
            ("quic", listener, True),
            ("quic", None, False),
            ("ssh", listener, False),
            ("udp", listener, False),
            ("quic", listener | {"port": "14600"}, False),
            ("quic", listener | {"cert_sha256": "short"}, False),
        ):
            controller = persistent.PersistentSession(mux, interactive, 0.01)
            controller.journal.flush(await controller.identify(("application",)))
            result = base | {"transport": transport, "quic": quic}
            if not valid:
                with pytest.raises(
                    SSHError, match="invalid persistent session metadata"
                ):
                    controller._record(result)
                continue
            controller._record(result)
            moved = result | {"argv_sha256": "e" * 64}
            if transport == "ssh":
                # An SSH-only server never changes its command.
                with pytest.raises(SSHError, match="recorded ownership"):
                    controller._record(moved)
                continue
            # A QUIC service may move to another port until its display is up.
            controller._record(moved)
            controller._record(moved | {"display": "wayland-3"})
            with pytest.raises(SSHError, match="recorded ownership"):
                controller._record(
                    moved | {"display": "wayland-3", "argv_sha256": "f" * 64}
                )

    asyncio.run(scenario())


def _recorded(root: Path, application: str, xpra: str) -> dict[str, Any]:
    key = agent.digest([application, xpra])
    record = {
        "schema": agent.SCHEMA,
        "key": key,
        "token": "b" * 32,
        "application": [application],
        "server": ["env", "XPRA_WAYLAND_GPU=auto", xpra, "seamless"],
    }
    agent.write_record(root, record)
    return record


def test_only_owned_sessions_on_the_replaced_xpra_are_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", "/home/user")
    runtime = account_runtime(tmp_path, monkeypatch)
    request = {"xpra": "~/.local/bin/xpra"}
    # An account that never ran a persistent session has no registry.
    assert agent.stop_all(request) == {"stopped": []}

    root = runtime / "elsewindow-persistent"
    root.mkdir(mode=0o700)
    editor = _recorded(root, "/usr/bin/editor", "~/.local/bin/xpra")
    player = _recorded(root, "/usr/bin/player", "/home/user/.local/bin/xpra")
    other = _recorded(root, "/usr/bin/other", "/opt/xpra/xpra")
    ended = _recorded(root, "/usr/bin/ended", "~/.local/bin/xpra")
    states = {
        record["key"]: {"Description": agent.description(record)}
        for record in (editor, player, other)
    }
    monkeypatch.setattr(agent, "unit_state", lambda key: states.get(key, {}))
    commands: list[tuple[str, ...]] = []
    status = 0

    def run(*argv: str) -> subprocess.CompletedProcess[str]:
        commands.append(argv)
        return subprocess.CompletedProcess(argv, status, "", "")

    monkeypatch.setattr(agent, "run", run)
    assert set(agent.list_sessions(request)["running"]) == {"editor", "player"}
    assert commands == []
    # A session on another Xpra is no obstacle, whatever its unit looks like.
    states[other["key"]] = {"Description": "someone else's service"}
    assert set(agent.stop_all(request)["stopped"]) == {"editor", "player"}
    assert commands[0][:3] == ("/usr/bin/systemctl", "--user", "stop")
    assert set(commands[0][3:]) == {
        agent.unit_name(record["key"]) for record in (editor, player)
    }
    assert ended["key"] not in str(commands)

    status = 1
    with pytest.raises(agent.AgentError) as raised:
        agent.stop_all(request)
    assert raised.value.code == "persistent_stop_failed"
    # A unit that is not the recorded one is never touched.
    states[editor["key"]] = {"Description": "someone else's service"}
    commands.clear()
    with pytest.raises(agent.AgentError, match="does not match"):
        agent.stop_all(request)
    assert commands == []


def test_a_linked_directory_is_the_same_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real, link = tmp_path / "real", tmp_path / "link"
    real.mkdir()
    link.symlink_to(real)
    assert agent.xpra_place(f"{link}/xpra") == agent.xpra_place(f"{real}/xpra")
    # The file itself may be a link, which a replacement does not follow.
    (real / "xpra").symlink_to(tmp_path / "elsewhere")
    assert agent.xpra_place(f"{link}/xpra") == real / "xpra"


def test_the_client_accepts_only_a_list_of_stopped_applications() -> None:
    replies = iter(({"stopped": ["editor"]}, {"stopped": "editor"}, {"stopped": [1]}))

    async def mux(command: str, _timeout: float) -> tuple[int, bytes, bytes]:
        request = json.loads(base64.b64decode(shlex.split(command)[-1]))
        assert request["xpra"] == "/opt/xpra/xpra"
        return 0, json.dumps(next(replies)).encode(), b""

    async def interactive(_command: str) -> None:
        pytest.fail("stopping needs no terminal")

    async def scenario() -> None:
        sessions = persistent.PersistentSession(mux, interactive, 1)
        assert await sessions.stop_all("/opt/xpra/xpra") == ("editor",)
        for _reply in range(2):
            with pytest.raises(SSHError, match="stopped sessions"):
                await sessions.stop_all("/opt/xpra/xpra")
        replies_running = {"running": ["editor"]}, {"running": ["\x1b"]}
        nonlocal replies
        replies = iter(replies_running)
        assert await sessions.running("/opt/xpra/xpra") == ("editor",)
        with pytest.raises(SSHError, match="running sessions"):
            await sessions.running("/opt/xpra/xpra")

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("list_status", "users", "expected"),
    [
        (0, "", False),
        (0, "4242424 someone\n", False),
        # Known to logind, so the first failure has another reason.
        (0, f"{os.getuid()} me\n", None),
        (1, "", None),
    ],
)
def test_an_account_that_never_logged_in_does_not_linger(
    list_status: int,
    users: str,
    expected: bool | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def run(*argv: str) -> subprocess.CompletedProcess[str]:
        if "list-users" in argv:
            return subprocess.CompletedProcess(argv, list_status, users, "")
        return subprocess.CompletedProcess(argv, 1, "", "not logged in or lingering")

    monkeypatch.setattr(agent, "run", run)
    if expected is None:
        with pytest.raises(agent.AgentError):
            agent.linger_enabled()
    else:
        assert agent.linger_enabled() is expected
