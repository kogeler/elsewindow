# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Lifecycle and exact-argv tests for remote Xpra sessions."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import shlex
import socket
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from ssh_wrapper.errors import SSHError

import elsewindow.session as session_module
from elsewindow import journal
from elsewindow.desktop import application_argv
from elsewindow.journal import XPRA_LOCATION, xpra_environment
from elsewindow.live_config import (
    DEFAULT_ENCODING_PROFILE,
    command_cli_options,
    encoding_profile_names,
    load_live_cli,
    load_network_profiles,
    network_profile,
    production_encoding,
    production_transport_options,
    static_cli_options,
)
from elsewindow.session import XpraSession, build_xpra_command_argv
from tests.live_xpra_e2e import verify_no_remote_tcp_listener
from tests.session_fixtures import session_config as _config


@pytest.mark.asyncio
async def test_live_listener_failure_identifies_unexpected_ports() -> None:
    class Session:
        async def _run_mux(self, command: str) -> tuple[int, bytes, bytes]:
            assert command == "ss -Hltn"
            return (
                0,
                (
                    b"LISTEN 0 128 0.0.0.0:22 0.0.0.0:*\n"
                    b"LISTEN 0 128 127.0.0.1:5353 0.0.0.0:*\n"
                ),
                b"",
            )

    with pytest.raises(RuntimeError, match=r"127\.0\.0\.1:5353"):
        await verify_no_remote_tcp_listener(Session(), 22)


def _native_video_profile() -> str:
    return next(
        name for name in encoding_profile_names() if production_encoding(name) == "h264"
    )


@pytest.mark.parametrize("persistent", (False, True))
def test_server_child_receives_configured_application_environment(
    tmp_path: Path, persistent: bool
) -> None:
    values = (("APP_MODE", "literal $HOME; value=one"), ("EMPTY", ""))
    application = (
        sys.executable,
        "-c",
        "import json,os;print(json.dumps({k:os.environ[k] for k in ('APP_MODE','EMPTY')}))",
    )
    session = XpraSession(
        replace(
            _config(tmp_path),
            application=application,
            application_environment=values,
            persistent=persistent,
        )
    )
    option = "--start-child=" if persistent else "--start-child-after-connect="
    child = next(
        arg.partition("=")[2] for arg in session.server_argv() if arg.startswith(option)
    )
    completed = subprocess.run(
        shlex.split(child), capture_output=True, timeout=10, check=False
    )
    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout) == dict(values)


def test_exact_server_metadata_probe_and_mirrored_default_profiles(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path)
    session = XpraSession(config)
    session._wrapper = Path("/private/xpra-ssh")
    session._remote_display = "wayland-3"

    server = session.server_argv()
    probe = session.readiness_probe()
    attach = session.attach_argv()

    assert server == (
        "env",
        f"XPRA_WAYLAND_GPU={session_module._gpu_mode(config.encoding_profile)}",
        XPRA_LOCATION,
        "seamless",
        *session_module._production_server_base_options(),
        f"--session-name={session.session_name}",
        f"--start-child-after-connect={shlex.join(application_argv(session.config.application))}",
        *static_cli_options("server", "lifecycle"),
        *production_transport_options("server", config.encoding_profile),
        *session_module.clipboard_options(config.clipboard),
        *session_module.SERVER_GUI_OPTIONS,
        *session_module.SERVER_SECURITY_OPTIONS,
    )
    assert not any(option.startswith("--start-child=") for option in server)
    assert not any(value.startswith(":") for value in server)
    assert session_module.SESSION_METADATA_PROBE in probe
    probe_argv = shlex.split(probe)
    assert probe_argv[-4:-1] == ["ready", "wayland-3", session.session_name]
    assert len(probe_argv[-1]) == 64
    assert "xpra id" not in probe
    assert "subprocess" not in session_module.SESSION_METADATA_PROBE
    assert attach == [
        str(config.xpra_path),
        "attach",
        session._uri(),
        f"--ssh={session._wrapper}",
        f"--remote-xpra={XPRA_LOCATION}",
        *static_cli_options("client", "base"),
        *network_profile(config.network_profile).client_options(),
        *production_transport_options("client", config.encoding_profile),
        *session_module.clipboard_options(config.clipboard),
        *session_module.CLIENT_GUI_OPTIONS,
        *session_module.CLIENT_SECURITY_OPTIONS,
    ]
    combined = " ".join((*server, probe, *attach))
    assert "--debug=" not in combined
    assert "15000" not in combined
    assert "bind-tcp" not in combined
    assert all(token not in combined for token in (" -L ", " -R ", " -D "))
    assert not set(static_cli_options("server", "diagnostics")) & set(server)
    assert not set(static_cli_options("client", "diagnostics")) & set(attach)


def test_every_canonical_auxiliary_command_flows_to_runtime_argv() -> None:
    configured = load_live_cli()
    display = "wayland-7"
    uri = "ssh://example/wayland-7"
    wrapper = Path("/private/xpra-ssh")
    xpra = Path("/usr/bin/xpra")

    assembled = {
        ("server", "version"): build_xpra_command_argv("server", "version", xpra),
        ("server", "info"): build_xpra_command_argv(
            "server", "info", xpra, display=display
        ),
        ("client", "version"): build_xpra_command_argv("client", "version", xpra),
        ("client", "detach"): build_xpra_command_argv(
            "client", "detach", xpra, uri=uri, ssh_wrapper=wrapper
        ),
    }
    assert set(assembled) == {
        (role, command)
        for role, blocks in configured.items()
        for command in blocks["commands"]
    }
    assert assembled[("server", "version")] == (
        str(xpra),
        *command_cli_options("server", "version"),
    )
    assert assembled[("client", "version")] == (
        str(xpra),
        *command_cli_options("client", "version"),
    )
    assert assembled[("client", "detach")] == (
        str(xpra),
        "detach",
        uri,
        f"--ssh={wrapper}",
        f"--remote-xpra={XPRA_LOCATION}",
        *command_cli_options("client", "detach"),
    )

    info = assembled[("server", "info")]
    canonical_info = command_cli_options("server", "info")
    assert info[:2] == (str(xpra), "info")
    assert len(info[2:]) == len(canonical_info)
    for canonical, production in zip(canonical_info, info[2:], strict=True):
        name = canonical.partition("=")[0]
        if name in session_module.SERVER_RUNTIME_PATHS:
            assert production == f"{name}={session_module.SERVER_RUNTIME_PATHS[name]}"
        elif not canonical.startswith("-"):
            assert production == display
        else:
            assert production == canonical


@pytest.mark.parametrize(
    ("role", "command", "context"),
    (
        ("server", "version", {"display": "wayland-1"}),
        ("server", "info", {}),
        ("client", "detach", {"uri": "ssh://example/wayland-1"}),
    ),
)
def test_canonical_auxiliary_commands_reject_incomplete_context(
    role: str, command: str, context: dict[str, str]
) -> None:
    with pytest.raises(RuntimeError, match="command context"):
        build_xpra_command_argv(role, command, "xpra", **context)


def test_h264_uses_the_mirrored_adaptive_alpha_and_selected_network_profile(
    tmp_path: Path,
) -> None:
    encoding_profile = _native_video_profile()
    default_network, profiles = load_network_profiles()
    selected_network = next(name for name in profiles if name != default_network)
    config = replace(
        _config(tmp_path),
        encoding_profile=encoding_profile,
        network_profile=selected_network,
    )
    session = XpraSession(config)
    session._wrapper = Path("/private/xpra-ssh")
    session._remote_display = "wayland-7"

    server = session.server_argv()
    attach = session.attach_argv()

    assert server == (
        "env",
        f"XPRA_WAYLAND_GPU={session_module._gpu_mode(encoding_profile)}",
        XPRA_LOCATION,
        "seamless",
        *session_module._production_server_base_options(),
        f"--session-name={session.session_name}",
        f"--start-child-after-connect={shlex.join(application_argv(session.config.application))}",
        *static_cli_options("server", "lifecycle"),
        *production_transport_options("server", encoding_profile),
        *session_module.clipboard_options(config.clipboard),
        *session_module.SERVER_GUI_OPTIONS,
        *session_module.SERVER_SECURITY_OPTIONS,
    )
    assert attach == [
        str(config.xpra_path),
        "attach",
        session._uri(),
        f"--ssh={session._wrapper}",
        f"--remote-xpra={XPRA_LOCATION}",
        *static_cli_options("client", "base"),
        *network_profile(selected_network).client_options(),
        *production_transport_options("client", encoding_profile),
        *session_module.clipboard_options(config.clipboard),
        *session_module.CLIENT_GUI_OPTIONS,
        *session_module.CLIENT_SECURITY_OPTIONS,
    ]


@pytest.mark.parametrize("profile", encoding_profile_names())
@pytest.mark.parametrize("persistent", (False, True))
def test_gui_defaults_are_restored_for_every_profile_and_lifetime(
    tmp_path: Path, profile: str, persistent: bool
) -> None:
    session = XpraSession(
        replace(_config(tmp_path), encoding_profile=profile, persistent=persistent)
    )
    session._wrapper = Path("/private/xpra-ssh")
    session._remote_display = "wayland-7"
    for argv, gui, required in (
        (
            session.server_argv(),
            session_module.SERVER_GUI_OPTIONS,
            session._remote_required_options(),
        ),
        (
            session.attach_argv(),
            session_module.CLIENT_GUI_OPTIONS,
            session._local_required_options(),
        ),
    ):
        assert "--cursors=yes" in argv
        assert "--dpi=0" in argv
        assert "--notifications=yes" in argv
        assert {
            "--dbus=keep",
            "--dbus-launch=no",
            "--dbus-control=no",
        }.issubset(argv)
        assert all(option in argv for option in gui)
        assert all(option.partition("=")[0] in required for option in gui)
        for disabled in (
            "audio",
            "webcam",
            "printing",
            "file-transfer",
            "open-files",
            "open-url",
        ):
            assert f"--{disabled}=no" in argv
    assert {
        "--mousewheel=on",
        "--keyboard-sync=yes",
        "--desktop-scaling=on",
        "--system-tray=yes",
    }.issubset(session.attach_argv())
    assert "--system-tray=no" in session.server_argv()
    assert "--tray=no" in session.attach_argv()


@pytest.mark.parametrize("policy", load_live_cli()["server"]["clipboard"])
def test_clipboard_policy_is_explicit_on_both_peers(
    tmp_path: Path, policy: str
) -> None:
    expected = load_live_cli()["server"]["clipboard"][policy]
    session = XpraSession(replace(_config(tmp_path), clipboard=policy))
    session._wrapper = Path("/private/xpra-ssh")
    session._remote_display = "wayland-7"

    for argv in (session.server_argv(), session.attach_argv()):
        clipboard = tuple(option for option in argv if option.startswith("--clipboard"))
        assert clipboard == expected


def test_unknown_clipboard_policy_fails_closed() -> None:
    with pytest.raises(RuntimeError, match="clipboard policy"):
        session_module.clipboard_options("unreviewed")


def test_logging_uses_an_explicit_environment_without_mutating_inherited_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XPRA_CLIPBOARD_DEBUG", "inherited")
    monkeypatch.setenv("XPRA_X11_DEBUG_EVENTS", "inherited")
    config = replace(_config(tmp_path), log_level="debug-clipboard")
    environment = xpra_environment(config.log_level)
    assert environment["XPRA_CLIPBOARD_DEBUG"] == "1"
    assert environment["XPRA_X11_DEBUG_EVENTS"] == "XFSelectionNotify"
    assert xpra_environment("warning")["XPRA_CLIPBOARD_DEBUG"] == "0"
    assert os.environ["XPRA_CLIPBOARD_DEBUG"] == "inherited"
    assert os.environ["XPRA_X11_DEBUG_EVENTS"] == "inherited"


@pytest.mark.asyncio
async def test_clipboard_debug_mirrors_the_filtered_client_tail(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    stream = asyncio.StreamReader()
    stream.feed_data(b"ELSEWINDOW_LOG|DEBUG|xpra.clipboard|clipboard debug marker\n")
    stream.feed_eof()
    session = XpraSession(replace(_config(tmp_path), log_level="debug-clipboard"))

    await session._drain_client(stream, session.client_stderr)

    assert capsys.readouterr().out == (
        f"elsewindow-xpra-local: [session={session.session_id}] clipboard debug marker\n"
    )
    assert session.client_stderr.text().endswith("clipboard debug marker\n")
    session.journal.close()


@pytest.mark.asyncio
async def test_the_answer_of_a_local_probe_is_not_logged(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    session = XpraSession(replace(_config(tmp_path), log_level="debug"))

    answer = await session._run_local(
        ["/bin/sh", "-c", "echo Options:; echo a problem >&2; exit 3"], 10
    )

    assert answer == (3, b"Options:\n", b"a problem\n")
    captured = capsys.readouterr()
    assert "Options:" not in captured.out + captured.err
    assert "a problem" in captured.err
    session.journal.close()


def assert_remote_capability_probe(calls: list[str]) -> None:
    assert len(calls) == 1
    argv = shlex.split(calls[0])
    assert argv[:2] == ["python3", "-c"]
    command = (XPRA_LOCATION, "seamless", "--help")
    assert json.loads(base64.b64decode(argv[-1])) == list(command)
    level, session = argv[-3:-1]
    assert tuple(argv) == journal.remote_argv(command, level, session, probe=True)


def test_session_name_uses_the_normalized_application_basename(tmp_path: Path) -> None:
    config = replace(
        _config(tmp_path),
        application=("/opt/zed.app/libexec/Zed Editor", "--foreground"),
    )

    session = XpraSession(config)

    assert session.application_name == "zed-editor"
    assert session.session_name == "zed-editor"


@pytest.mark.parametrize("process_style", ("direct", "interpreter", "title"))
def test_session_metadata_probe_validates_identity_without_connecting(
    tmp_path: Path, process_style: str
) -> None:
    runtime = tmp_path / "runtime"
    session_dir = runtime / "xpra" / "wayland-3"
    process_dir = tmp_path / "proc" / "4242"
    session_dir.mkdir(parents=True)
    process_dir.mkdir(parents=True)
    session_dir.chmod(0o750)

    owned = XpraSession(_config(tmp_path))
    session_name = owned.session_name
    argv = owned.server_argv()[2:]
    owned._remote_display = "wayland-3"
    expected_argv_sha256 = shlex.split(owned.readiness_probe())[-1]
    files = {
        "config": (
            f"mode=seamless\nsession-name={session_name}\nbackend=wayland\n"
            "unrelated=first\nunrelated=second\n"
        ),
        "cmdline": "\n".join(argv) + "\n",
        "server.pid": "4242\n",
    }
    for name, content in files.items():
        path = session_dir / name
        path.write_text(content, encoding="utf-8")
        path.chmod(0o640)
    process_argv = argv
    if process_style == "interpreter":
        process_argv = ("/usr/bin/python3", *argv)
    if process_style == "title":
        process_argv = (" ".join(argv),)
    (process_dir / "cmdline").write_bytes(
        b"\0".join(value.encode() for value in process_argv) + b"\0"
    )

    probe = session_module.SESSION_METADATA_PROBE.replace(
        'PROC_ROOT = "/proc"', f"PROC_ROOT = {str(tmp_path / 'proc')!r}", 1
    )
    environment = os.environ.copy()
    environment["XDG_RUNTIME_DIR"] = str(runtime)

    def run(*arguments: str) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            (sys.executable, "-c", probe, *arguments),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            env=environment,
            check=False,
        )

    with socket.socket(socket.AF_UNIX) as server_socket:
        socket_path = session_dir / "socket"
        server_socket.bind(str(socket_path))
        socket_path.chmod(0o600)

        ready = run(
            "ready",
            "wayland-3",
            session_name,
            expected_argv_sha256,
        )
        mismatch = run(
            "ready",
            "wayland-3",
            "elsewindow-other",
            expected_argv_sha256,
        )
        (session_dir / "config").write_text(
            f"mode=seamless\nsession-name={session_name}\n"
            "backend=wayland\nbackend=wayland\n",
            encoding="utf-8",
        )
        (session_dir / "config").chmod(0o640)
        ambiguous = run(
            "ready",
            "wayland-3",
            session_name,
            expected_argv_sha256,
        )

    assert (ready.returncode, ready.stdout, ready.stderr) == (0, b"0\n", b"")
    assert mismatch.returncode == 2
    assert ambiguous.returncode == 2
    assert ambiguous.stderr == b"metadata-duplicate-config-field\n"


def test_wayland_displayfd_selects_the_actual_session_uri(tmp_path: Path) -> None:
    session = XpraSession(_config(tmp_path))
    session._wrapper = Path("/private/xpra-ssh")
    tail = session_module.BoundedTail()
    remote = type(
        "Remote",
        (),
        {
            "returncode": None,
            "stdout_head": b"wayland-3\napplication output\n",
            "stdout_tail": tail,
        },
    )()
    session.remote = remote  # type: ignore[assignment]

    session._capture_remote_display()

    readiness = session.readiness_probe()
    assert " ready wayland-3 " in readiness
    assert f" {session.session_name} " in readiness
    assert session.attach_argv()[2] == "ssh://workstation/wayland-3"


@pytest.mark.asyncio
async def test_readiness_uses_remote_metadata_without_an_xpra_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = XpraSession(_config(tmp_path))
    session._wrapper = tmp_path / "wrapper"
    session.remote = type(
        "Remote",
        (),
        {
            "returncode": None,
            "stdout_head": b"wayland-3\n",
            "stdout_tail": session_module.BoundedTail(),
        },
    )()  # type: ignore[assignment]

    programs: list[str] = []

    async def probe(program: str, _timeout: float) -> tuple[int, bytes, bytes]:
        programs.append(program)
        return 0, b"", b""

    async def local(_argv: list[str], _timeout: float) -> tuple[int, bytes, bytes]:
        raise AssertionError("readiness must not start an Xpra client")

    monkeypatch.setattr(session, "_run_mux", probe)
    monkeypatch.setattr(session, "_run_local", local)
    await session._wait_ready()
    assert len(programs) == 1
    assert session_module.SESSION_METADATA_PROBE in programs[0]

    async def wrong(_program: str, _timeout: float) -> tuple[int, bytes, bytes]:
        return 2, b"", b""

    monkeypatch.setattr(session, "_run_mux", wrong)
    with pytest.raises(SSHError, match="metadata does not match"):
        await session._wait_ready()


def _answering_late(
    session: XpraSession, monkeypatch: pytest.MonkeyPatch, seconds: float
) -> list[float]:
    """Let every remote command of the session take so long; return its limits."""
    limits: list[float] = []

    async def ready() -> None:
        return None

    async def run(_argv: list[str], timeout: float, _data: bytes | None = None) -> Any:
        limits.append(timeout)
        await asyncio.wait_for(asyncio.sleep(seconds), timeout)
        return 0, b"", b""

    session._remote_display = "wayland-3"
    monkeypatch.setattr(session.master, "ensure_ready", ready)
    monkeypatch.setattr(session.master, "command_argv", lambda program: [program])
    monkeypatch.setattr(session, "_run_argv", run)
    monkeypatch.setattr(session, "readiness_probe", lambda: "probe")
    session.remote = SimpleNamespace(  # type: ignore[assignment]
        returncode=None, stdout_head=b"", stdout_tail=session_module.BoundedTail()
    )
    return limits


@pytest.mark.asyncio
async def test_a_late_answer_does_not_end_the_wait_for_xpra(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = replace(_config(tmp_path), ready_timeout=10, probe_timeout=0.01)
    session = XpraSession(config)
    _answering_late(session, monkeypatch, 0.1)

    await session._wait_ready()


@pytest.mark.asyncio
async def test_a_missing_answer_ends_the_wait_for_xpra_in_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = XpraSession(replace(_config(tmp_path), ready_timeout=0.1))
    _answering_late(session, monkeypatch, 60)

    with pytest.raises(SSHError) as raised:
        await session._wait_ready()
    assert raised.value.code == "xpra_ready_timeout"


@pytest.mark.asyncio
async def test_a_container_runtime_gets_more_time_for_its_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = XpraSession(_config(tmp_path))
    limits = _answering_late(session, monkeypatch, 0)

    await session._run_mux("true")
    monkeypatch.setattr(session, "container", object())
    await session._run_mux("true")
    await session._run_mux("true", 3)
    assert limits[0] < limits[1]
    assert limits[2] == 3


@pytest.mark.asyncio
async def test_capability_checks_use_public_cli_instead_of_version_numbers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = XpraSession(_config(tmp_path))
    local_help = " ".join(session._local_required_options()).encode()

    local_calls: list[list[str]] = []

    async def local(argv: list[str], _timeout: float) -> tuple[int, bytes, bytes]:
        local_calls.append(argv)
        return 0, local_help, b""

    monkeypatch.setattr(session, "_run_local", local)
    await session._check_local_capabilities()

    remote_calls: list[str] = []

    async def remote(program: str, _timeout: float = 15) -> tuple[int, bytes, bytes]:
        remote_calls.append(program)
        return 0, " ".join(session._remote_required_options()).encode(), b""

    monkeypatch.setattr(session, "_run_mux", remote)
    await session._check_remote_capabilities()

    assert local_calls == [
        [str(session.config.xpra_path), "attach", "--help"],
        [str(session.config.xpra_path), "opengl"],
    ]
    assert_remote_capability_probe(remote_calls)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "code", "reason"),
    (
        (journal.XPRA_MISSING, "xpra_missing", "start the session again"),
        (1, "xpra_incompatible", "capability probe failed"),
    ),
)
async def test_a_failed_remote_probe_names_what_is_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    code: str,
    reason: str,
) -> None:
    session = XpraSession(_config(tmp_path))

    async def remote(_program: str, _timeout: float = 15) -> tuple[int, bytes, bytes]:
        return status, b"", b""

    monkeypatch.setattr(session, "_run_mux", remote)
    with pytest.raises(SSHError, match=reason) as raised:
        await session._check_remote_capabilities()
    assert raised.value.code == code


@pytest.mark.asyncio
async def test_h264_capabilities_add_the_public_local_opengl_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    encoding_profile = _native_video_profile()
    session = XpraSession(replace(_config(tmp_path), encoding_profile=encoding_profile))
    local_help = " ".join(session._local_required_options()).encode()
    local_calls: list[list[str]] = []
    local_responses = iter(
        (
            (0, local_help, b""),
            (0, b"success=True\nsafe=True\n", b""),
        )
    )

    async def local(argv: list[str], _timeout: float) -> tuple[int, bytes, bytes]:
        local_calls.append(argv)
        return next(local_responses)

    monkeypatch.setattr(session, "_run_local", local)
    await session._check_local_capabilities()

    assert local_calls == [
        [str(session.config.xpra_path), "attach", "--help"],
        [str(session.config.xpra_path), "opengl"],
    ]

    remote_calls: list[str] = []

    async def remote(program: str, _timeout: float = 15) -> tuple[int, bytes, bytes]:
        remote_calls.append(program)
        return 0, " ".join(session._remote_required_options()).encode(), b""

    monkeypatch.setattr(session, "_run_mux", remote)
    await session._check_remote_capabilities()

    assert_remote_capability_probe(remote_calls)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "probe_output",
    (
        b"success=False\nsafe=True\n",
        b"success=True\nsafe=False\n",
        b"unrelated=value\n",
        b"timeout",
    ),
)
async def test_native_video_local_opengl_failure_falls_back_without_changing_server(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    probe_output: bytes,
    capsys: pytest.CaptureFixture[str],
) -> None:
    session = XpraSession(
        replace(_config(tmp_path), encoding_profile=_native_video_profile())
    )
    responses = iter(
        (
            (0, " ".join(session._local_required_options()).encode(), b""),
            (0, probe_output, b"private diagnostic"),
        )
    )

    async def local(_argv: list[str], _timeout: float) -> tuple[int, bytes, bytes]:
        result = next(responses)
        if result[1] == b"timeout":
            raise SSHError("xpra_probe_timeout", "optional OpenGL timed out")
        return result

    monkeypatch.setattr(session, "_run_local", local)
    server = session.server_argv()
    await session._check_local_capabilities()
    assert session.client_encoding_profile == DEFAULT_ENCODING_PROFILE
    assert session.server_argv() == server
    warning = capsys.readouterr().err
    assert "H.264 acceleration disabled" in warning
    assert "libva-drm2" in warning and "private diagnostic" not in warning


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("probe_output", "opengl"),
    (
        (b"success=True\nsafe=True\nmodule=native\n", True),
        (b"success=True\nsafe=True\nenable=True\nmodule=native\n", True),
        # software rendering, and the backend of a Wayland desktop:
        (b"success=True\nsafe=True\nenable=False\nmodule=native\n", False),
        (b"success=True\nsafe=True\nmodule=glarea\n", False),
        (b"success=True\nsafe=False\nmodule=native\n", False),
        (b"error=no display\nsuccess=False\n", False),
        (b"timeout", False),
    ),
)
async def test_rgb_client_uses_opengl_only_after_its_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    probe_output: bytes,
    opengl: bool,
) -> None:
    session = XpraSession(_config(tmp_path))
    session._wrapper = Path("/private/xpra-ssh")
    session._remote_display = "wayland-3"
    server = session.server_argv()
    plain = session.attach_argv()
    responses = iter(
        (
            (0, " ".join(session._local_required_options()).encode(), b""),
            (0, probe_output, b""),
        )
    )

    async def local(_argv: list[str], _timeout: float) -> tuple[int, bytes, bytes]:
        result = next(responses)
        if result[1] == b"timeout":
            raise SSHError("xpra_probe_timeout", "optional OpenGL timed out")
        return result

    monkeypatch.setattr(session, "_run_local", local)
    await session._check_local_capabilities()

    options = production_transport_options(
        "client", DEFAULT_ENCODING_PROFILE, opengl=opengl
    )
    attach = session.attach_argv()
    assert set(options) <= set(attach)
    assert (attach == plain) is not opengl
    assert session.server_argv() == server
    assert capsys.readouterr().err == ""


@pytest.mark.asyncio
async def test_failed_local_capability_probe_ends_the_opengl_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = XpraSession(_config(tmp_path))
    ended: list[bool] = []

    async def local(argv: list[str], _timeout: float) -> tuple[int, bytes, bytes]:
        if argv[-1] != "opengl":
            await asyncio.sleep(0)
            raise SSHError("xpra_start_failed", "no Xpra")
        try:
            await asyncio.sleep(60)
        finally:
            ended.append(True)
        raise AssertionError("the check must not finish")

    monkeypatch.setattr(session, "_run_local", local)
    with pytest.raises(SSHError, match="no Xpra"):
        await session._check_local_capabilities()
    assert ended == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ("error", "message"))
async def test_opengl_fallback_reports_the_public_failure_reason(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    field: str,
) -> None:
    session = XpraSession(
        replace(_config(tmp_path), encoding_profile=_native_video_profile())
    )
    diagnostic = (
        "'FakeWindowSubsystem' object has no attribute 'video_decoders_changed'"
    )
    responses = iter(
        (
            (0, " ".join(session._local_required_options()).encode(), b""),
            (
                0,
                f"{field}={diagnostic}\nsuccess=False\nsafe=False\n".encode(),
                b"private diagnostic",
            ),
        )
    )

    async def local(_argv: list[str], _timeout: float) -> tuple[int, bytes, bytes]:
        return next(responses)

    monkeypatch.setattr(session, "_run_local", local)
    await session._check_local_capabilities()

    assert session.client_encoding_profile == DEFAULT_ENCODING_PROFILE
    warning = capsys.readouterr().err
    assert f"the public Xpra OpenGL check failed: {diagnostic}" in warning
    assert "private diagnostic" not in warning


@pytest.mark.asyncio
@pytest.mark.parametrize("side", ("client", "server"))
@pytest.mark.parametrize(
    "response",
    (
        b'{"notifications": false, "render": false, "video": true}',
        b"{}",
        b"not-json",
    ),
)
async def test_optional_prerequisites_disable_only_features_and_preserve_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    side: str,
    response: bytes,
) -> None:
    config = replace(_config(tmp_path), encoding_profile=_native_video_profile())
    session = XpraSession(config)

    async def probe(*_args: Any) -> tuple[int, bytes, bytes]:
        return 0, response, b"private diagnostic"

    monkeypatch.setattr(session, "_run_local", probe)
    monkeypatch.setattr(session, "_run_mux", probe)
    try:
        await session._check_desktop_prerequisites(side)
        assert session.config == config
        assert session.client_encoding_profile == DEFAULT_ENCODING_PROFILE
        assert session.server_encoding_profile == (
            DEFAULT_ENCODING_PROFILE if side == "server" else config.encoding_profile
        )
        assert session.local_notifications is (side != "client")
        assert session.remote_notifications is (side != "server")
        session._wrapper = tmp_path / "mux"
        session._remote_display = "wayland-1"
        client = session.attach_argv()
        assert "--notifications=no" in client and "--system-tray=no" in client
        assert set(load_live_cli()["server"]["clipboard"][config.clipboard]).issubset(
            client
        )
        warnings = capsys.readouterr().err
        assert "python3-dbus" in warnings and "libva-drm2" in warnings
        assert "private diagnostic" not in warnings
    finally:
        session.journal.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("side", ("client", "server"))
async def test_a_host_without_hardware_video_gets_no_driver_advice(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    side: str,
) -> None:
    config = replace(_config(tmp_path), encoding_profile=_native_video_profile())
    session = XpraSession(config)

    async def probe(*_args: Any) -> tuple[int, bytes, bytes]:
        # An arm64 host with a GPU: the device exists, the codec does not.
        return 0, b'{"notifications": true, "render": true, "video": false}', b""

    monkeypatch.setattr(session, "_run_local", probe)
    monkeypatch.setattr(session, "_run_mux", probe)
    try:
        await session._check_desktop_prerequisites(side)
        assert session.client_encoding_profile == DEFAULT_ENCODING_PROFILE
        assert session.server_encoding_profile == (
            DEFAULT_ENCODING_PROFILE if side == "server" else config.encoding_profile
        )
        warning = capsys.readouterr().err
        assert "has no hardware video" in warning and "libva" not in warning
    finally:
        session.journal.close()


@pytest.mark.asyncio
async def test_optional_probe_never_hides_lost_ssh_authority(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = XpraSession(_config(tmp_path))

    async def lost(*_args: Any) -> tuple[int, bytes, bytes]:
        raise SSHError("connection_lost", "master ended")

    monkeypatch.setattr(session, "_run_mux", lost)
    with pytest.raises(SSHError, match="master ended"):
        await session._check_desktop_prerequisites("server")


class _WaitProcess:
    def __init__(self, status: int, delay: float) -> None:
        self.status = status
        self.delay = delay

    async def wait(self) -> int:
        await asyncio.sleep(self.delay)
        return self.status


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("client", "remote", "master", "message"),
    [
        ((0, 0), (0, 1), (0, 1), None),
        ((23, 1), (0, 0), (0, 1), None),
        ((0, 1), (23, 0), (0, 1), "remote Xpra exited"),
        ((0, 1), (0, 1), (255, 0), "SSH master was lost"),
        # A QUIC client leaves normally when master loss stops the server.
        ((0, 0), (0, 1), (255, 0), "SSH master was lost"),
    ],
)
async def test_first_lifecycle_exit_controls_result(
    tmp_path: Path,
    client: tuple[int, float],
    remote: tuple[int, float],
    master: tuple[int, float],
    message: str | None,
) -> None:
    session = XpraSession(_config(tmp_path))
    session.client = _WaitProcess(*client)  # type: ignore[assignment]
    session.remote = _WaitProcess(*remote)  # type: ignore[assignment]
    session.master.process = _WaitProcess(*master)  # type: ignore[assignment]

    if message is None:
        assert await session._wait_lifecycle() == 0
    else:
        with pytest.raises(SSHError, match=message):
            await session._wait_lifecycle()


@pytest.mark.asyncio
async def test_client_failure_reports_bounded_redacted_diagnostic(
    tmp_path: Path,
) -> None:
    session = XpraSession(_config(tmp_path))
    private_runtime = tmp_path / "private-runtime"
    session.master.runtime_dir = private_runtime
    session.master.control_path = private_runtime / "mux.sock"
    session._wrapper = private_runtime / "xpra-ssh"
    session.client = _WaitProcess(18, 0)  # type: ignore[assignment]
    session.remote = _WaitProcess(0, 1)  # type: ignore[assignment]
    session.master.process = _WaitProcess(0, 1)  # type: ignore[assignment]
    session.client_stderr.append(
        (
            "\x1b[31mnoise without a useful marker\x1b[0m\n"
            f"Warning: socket {session.master.control_path} disconnected\n"
            f"Error: connection failed through {session._wrapper}\n"
        ).encode()
    )

    with pytest.raises(SSHError) as raised:
        await session._wait_lifecycle()

    assert raised.value.code == "xpra_client_failed"
    assert raised.value.message == (
        "local Xpra client exited with status 18: "
        "Warning: socket <private-path> disconnected | "
        "Error: connection failed through <private-path>"
    )
    assert str(private_runtime) not in raised.value.message
    assert "\x1b" not in raised.value.message


@pytest.mark.asyncio
async def test_early_remote_failure_reports_bounded_diagnostic(
    tmp_path: Path,
) -> None:
    session = XpraSession(_config(tmp_path))
    session.remote = type(
        "Remote",
        (),
        {
            "returncode": 1,
            "stderr_tail": session_module.BoundedTail(
                data=b"noise\nError: failed to create wayland GPU renderer\n"
            ),
        },
    )()  # type: ignore[assignment]

    with pytest.raises(SSHError) as raised:
        await session._wait_ready()

    assert raised.value.code == "xpra_start_failed"
    assert raised.value.message == (
        "remote Xpra exited before becoming ready: "
        "Error: failed to create wayland GPU renderer"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "persistent,available", ((False, True), (True, True), (True, False))
)
async def test_run_cleans_remote_and_master_after_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, persistent: bool, available: bool
) -> None:
    session = XpraSession(replace(_config(tmp_path), persistent=persistent))
    original_session_id = session.session_id
    events: list[str] = []

    async def record(name: str) -> None:
        events.append(name)

    monkeypatch.setattr(session, "_provide_xpra", lambda: record("xpra"))
    monkeypatch.setattr(session, "_check_local_capabilities", lambda: record("local"))
    monkeypatch.setattr(
        session, "_check_desktop_prerequisites", lambda side: record(f"optional-{side}")
    )
    monkeypatch.setattr(session.master, "start", lambda: record("master-start"))

    class FakeLogChannel:
        async def close(self) -> None:
            events.append("log-close")

    async def subscribe(_key: str) -> None:
        events.append("log-subscribe")
        session._remote_logs.append(FakeLogChannel())  # type: ignore[arg-type]

    monkeypatch.setattr(session, "_subscribe_logs", subscribe)
    monkeypatch.setattr(
        session.master,
        "create_mux_wrapper",
        lambda _name: tmp_path / "wrapper",
    )
    monkeypatch.setattr(
        session, "_check_remote_capabilities", lambda: record("remote-check")
    )
    monkeypatch.setattr(session, "_wait_ready", lambda: record("ready"))
    monkeypatch.setattr(session, "_start_client", lambda: record("client"))

    async def lifecycle() -> int:
        events.append("lifecycle")
        return 0

    monkeypatch.setattr(session, "_wait_lifecycle", lifecycle)
    monkeypatch.setattr(session.master, "close", lambda: record("master-close"))

    class FakeRemote:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            self.record = {"key": "a" * 64, "session_name": "persistent-fixture"}

        async def prepare(self, _application: tuple[str, ...]) -> bool:
            events.append("prepare")
            return available

        async def identify(self, _application: tuple[str, ...]) -> str:
            events.append("identify")
            return "d" * 64

        async def start(self, *_args: Any, **kwargs: Any) -> None:
            events.append("remote-start")
            self.record["server_features"] = kwargs.get("server_features")

        async def close(self) -> None:
            events.append("remote-close")

    monkeypatch.setattr(session_module, "OwnedRemoteProcess", FakeRemote)
    monkeypatch.setattr(session_module, "PersistentSession", FakeRemote)

    assert await session.run() == 0
    assert session.persistent_enabled is (persistent and available)
    if not available:
        assert session.session_id == original_session_id
        assert session.persistent is None
        assert any(
            arg.startswith("--start-child-after-connect=")
            for arg in session.server_argv()
        )
    assert events == [
        "master-start",
        "log-subscribe",
        "xpra",
        "local",
        "optional-client",
        *(("prepare",) if persistent else ()),
        *(
            ("identify", "log-close", "log-subscribe")
            if persistent and available
            else ()
        ),
        "remote-check",
        "optional-server",
        "remote-start",
        "ready",
        "client",
        "lifecycle",
        *(("remote-close",) if not persistent or not available else ()),
        "log-close",
        "master-close",
    ]


async def test_master_close_failure_is_journaled_and_reported_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = XpraSession(_config(tmp_path))
    emitted: list[str] = []
    closed: list[bool] = []
    monkeypatch.setattr(
        session.journal, "emit", lambda _priority, message: emitted.append(message)
    )
    monkeypatch.setattr(session.journal, "close", lambda: closed.append(True))

    async def fail_start() -> None:
        raise SSHError("connection_failed", "authentication failed")

    async def fail_close() -> None:
        # ssh-wrapper 0.2.0 ends the master closed and reports a path-free code.
        raise SSHError("connection_close_failed", "cannot remove the runtime")

    async def skip_local() -> None:
        return None

    async def skip_desktop(_side: str) -> None:
        return None

    monkeypatch.setattr(session, "_provide_xpra", skip_local)
    monkeypatch.setattr(session, "_check_local_capabilities", skip_local)
    monkeypatch.setattr(session, "_check_desktop_prerequisites", skip_desktop)
    monkeypatch.setattr(session.master, "close", fail_close)
    monkeypatch.setattr(session.master, "start", fail_start)

    # The earlier session failure keeps precedence over the close failure.
    with pytest.raises(session_module.ReportedSSHError) as raised:
        await session.run()
    assert raised.value.code == "connection_failed"
    assert "connection_close_failed: cannot remove the runtime" in emitted
    assert "local session resources closed" not in emitted
    assert closed == [True]

    async def no_start() -> None:
        return None

    async def subscribe(_key: str) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(session.master, "start", no_start)
    monkeypatch.setattr(session.master, "create_mux_wrapper", lambda _name: tmp_path)
    monkeypatch.setattr(session, "_subscribe_logs", subscribe)
    # Cancellation is never replaced by a cleanup failure.
    with pytest.raises(asyncio.CancelledError):
        await session.run()

    async def lifecycle() -> int:
        return 0

    async def nothing(*_arguments: object) -> None:
        return None

    monkeypatch.setattr(session, "_subscribe_logs", nothing)
    monkeypatch.setattr(session, "_check_remote_capabilities", nothing)
    monkeypatch.setattr(session, "_wait_ready", nothing)
    monkeypatch.setattr(session, "_start_client", nothing)
    monkeypatch.setattr(session, "_wait_lifecycle", lifecycle)

    class FakeRemote:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

        async def start(self) -> None:
            return None

        async def close(self) -> None:
            return None

    monkeypatch.setattr(session_module, "OwnedRemoteProcess", FakeRemote)
    # A session that otherwise succeeded reports the close failure exactly once.
    with pytest.raises(session_module.ReportedSSHError) as raised:
        await session.run()
    assert raised.value.code == "connection_close_failed"


def test_a_server_xpra_directory_reaches_every_remote_command(tmp_path: Path) -> None:
    default = XpraSession(_config(tmp_path))
    session = XpraSession(
        replace(_config(tmp_path), server_xpra_directory="~/tools/fork")
    )
    location = "~/tools/fork/xpra"
    session._wrapper = Path("/private/xpra-ssh")
    session._remote_display = "wayland-3"
    assert session.server_argv()[2] == location
    assert f"--remote-xpra={location}" in session.attach_argv()
    # The identity of a running server does not depend on where its Xpra is.
    default._remote_display = "wayland-3"
    assert session.readiness_probe() == default.readiness_probe()
    program = session_module.owned_xpra_program((location, "info", "a b"))
    assert program.endswith(f" {location} info 'a b'")
    for argv in (("xpra", "info"), ("~/a b/xpra", "info"), ("~/bin/other", "info")):
        with pytest.raises((RuntimeError, ValueError)):
            session_module.owned_xpra_program(argv)


@pytest.mark.asyncio
async def test_xpra_is_provided_with_the_session_policy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    session = XpraSession(
        replace(
            _config(tmp_path),
            client_xpra_directory="/opt/local",
            server_xpra_directory="/opt/remote",
            xpra_upgrade="latest",
            persistent=True,
            log_level="info",
        )
    )
    stopped: list[str] = []

    class Sessions:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        async def running(self, xpra: str) -> tuple[str, ...]:
            assert xpra == "/opt/remote/xpra"
            return ("editor",)

        async def stop_all(self, xpra: str) -> tuple[str, ...]:
            stopped.append(xpra)
            return ("editor",)

    class Provisioner:
        def __init__(self, local: Any, remote: Any, **options: Any) -> None:
            assert (local.directory, remote.directory) == ("/opt/local", "/opt/remote")
            assert options["upgrade"] == "latest"
            self.options = options
            self.versions = ("8.0-r1-1", "8.0-r1-1")

        async def run(self) -> None:
            self.options["say"]("installing")
            assert await self.options["running_sessions"]() == ("editor",)
            await self.options["stop_sessions"]()

    monkeypatch.setattr(session_module, "PersistentSession", Sessions)
    monkeypatch.setattr(session_module, "Provisioner", Provisioner)
    await session._provide_xpra()
    assert stopped == ["/opt/remote/xpra"]
    # A persistent session holds its records back, but not these messages.
    output = capsys.readouterr().err
    assert "elsewindow: installing" in output and "editor" in output
    # The records follow later, but the terminal does not repeat them.
    session.journal.flush()
    assert "installing" not in capsys.readouterr().err
