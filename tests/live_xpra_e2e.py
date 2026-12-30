# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Run one real Xpra lifecycle case through production SSH and profile code."""

from __future__ import annotations

import argparse
import asyncio
import importlib.metadata
import ipaddress
import json
import os
import shlex
import shutil
import signal
import socket
import sys
import tempfile
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from ssh_wrapper.connection import ConnectionSpec
from ssh_wrapper.errors import SSHError

from elsewindow import cli, quic
from elsewindow.config import (
    DEFAULT_CLIPBOARD_POLICY,
    DEFAULT_GRACE_TIMEOUT,
    XpraConfig,
)
from elsewindow.journal import XPRA_LOCATION, xpra_executable
from elsewindow.live_config import (
    DEFAULT_ENCODING_PROFILE,
    load_network_profiles,
    production_transport_options,
    static_cli_options,
)
from elsewindow.session import (
    XpraSession,
    build_xpra_command_argv,
    owned_xpra_program,
)
from tests.live_support.agent_notification import (
    LocalDesktop,
    verify_agent_notification,
)
from tests.live_support.audio import (
    SoundServer,
    application_sound,
    verify_connections,
    verify_playback,
)
from tests.live_support.gui import (
    application_state,
    save_screen,
    verify_gui_defaults,
)
from tests.live_support.journal import LIVE_LOG_LEVELS
from tests.live_support.process import (
    CLIENT_XPRA_PYTHON,
    FAILURE_INFO,
    FAILURE_SCREEN,
    FORWARDING_ALIAS,
    FORWARDING_PORT,
    LIVE_EVIDENCE_PREFIX,
    PROXIED_ALIAS,
    QUIC_BUSY_PORTS,
    TARGET_ALIAS,
)
from tests.live_support.xpra_target import (
    ABRUPT_MARKER,
    AGENT_CASE,
    AGENT_MARKER,
    AGENT_PROBE,
    APPLICATION_ENVIRONMENT,
    AUDIO_CASE,
    AUDIO_MARKER,
    GUI_CASE,
    OWNED_MARKER,
    OWNED_TITLE,
    PERSISTENT_DISCONNECTS,
    PERSISTENT_MARKER,
    QUIC_CASE,
    QUIC_MARKER,
    REMOTE_APP,
    transport_marker,
)

ATTACH_TIMEOUT = 60.0
CLEANUP_TIMEOUT = 20.0
# Below CLEANUP_TIMEOUT, and far below aioquic's 60 s idle timeout.
CLIENT_END_TIMEOUT = 10.0
# Longer than aioquic's 60-second idle timeout.
QUIC_IDLE_SECONDS = 70.0
# GTK stops blinking an idle text cursor after 10 seconds.
QUIC_SETTLE_SECONDS = 15.0
RAW_ATTACH_TIMEOUT = 40.0
LIVE_DIAGNOSTIC_CHARACTERS = 8 * 1024
# The repeated GUI case opens many dialogs in one session.
GUI_DIALOGS = 10
# The operator's Zed invocation; the probe replaces only the application argv.
AGENT_OPERATOR_OPTIONS = (
    "--encoding-profile",
    "h264",
    "--network-profile",
    "gigabit_lan",
    "--persistent",
)
AGENT_NOTIFY_MODE = "all_screens"


def verify_packaged_product() -> None:
    """Fail unless this live case runs the unpacked standalone Elsewindow."""
    import elsewindow

    installed = Path(os.environ["ELSEWINDOW_LIVE_INSTALLED_ROOT"]).resolve()
    package = Path(elsewindow.__file__).resolve()
    if not package.is_relative_to(installed):
        raise RuntimeError("live case did not import the standalone Elsewindow")
    if importlib.metadata.version("elsewindow") != elsewindow.__version__:
        raise RuntimeError("live package metadata and runtime version differ")


def parse_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--case",
        choices=(
            "detach",
            GUI_CASE,
            "abrupt",
            "linger-declined",
            "linger",
            "persistent",
            AGENT_CASE,
            AUDIO_CASE,
            QUIC_CASE,
        ),
        required=True,
    )
    parser.add_argument("--transport", choices=quic.TRANSPORTS, required=True)
    parser.add_argument("--ssh-path", type=Path, required=True)
    parser.add_argument("--false-path", type=Path, required=True)
    parser.add_argument(
        "--target-ssh-port", type=int, choices=range(1, 65536), required=True
    )
    parser.add_argument("--verify-local-window", action="store_true")
    return parser.parse_args()


def session_config(arguments: argparse.Namespace) -> XpraConfig:
    marker = case_marker(arguments.case, arguments.transport)
    return XpraConfig(
        connection=ConnectionSpec.from_alias(TARGET_ALIAS),
        application=(REMOTE_APP, marker, OWNED_TITLE),
        application_environment=APPLICATION_ENVIRONMENT,
        encoding_profile=DEFAULT_ENCODING_PROFILE,
        network_profile=load_network_profiles()[0],
        clipboard=DEFAULT_CLIPBOARD_POLICY,
        connect_timeout=30,
        ready_timeout=45,
        probe_timeout=8,
        poll_interval=1,
        heartbeat_interval=2,
        lease_timeout=8,
        # Never tighter than the product: Xpra needs it to remove its files.
        grace_timeout=DEFAULT_GRACE_TIMEOUT,
        ssh_path=arguments.ssh_path,
        false_path=arguments.false_path,
        xpra_path=xpra_executable(),
        persistent=arguments.case
        not in {
            "detach",
            GUI_CASE,
            "abrupt",
            AUDIO_CASE,
            QUIC_CASE,
        },
        log_level=LIVE_LOG_LEVELS[arguments.case],
        transport=arguments.transport,
    )


def agent_session_config(arguments: argparse.Namespace) -> XpraConfig:
    """Parse the operator's command line with only live-topology timing added."""
    timing = session_config(arguments)
    config = XpraConfig.from_namespace(
        cli.parse_arguments(
            cli.build_parser(),
            [
                "--ssh-alias",
                TARGET_ALIAS,
                *AGENT_OPERATOR_OPTIONS,
                f"--transport={arguments.transport}",
                f"--log-level={timing.log_level}",
                f"--connect-timeout={timing.connect_timeout}",
                f"--ready-timeout={timing.ready_timeout}",
                f"--probe-timeout={timing.probe_timeout}",
                f"--poll-interval={timing.poll_interval}",
                f"--heartbeat-interval={timing.heartbeat_interval}",
                f"--lease-timeout={timing.lease_timeout}",
                f"--cleanup-grace={timing.grace_timeout}",
                "--",
                AGENT_PROBE,
                case_marker(AGENT_CASE, arguments.transport),
                OWNED_TITLE,
                AGENT_NOTIFY_MODE,
            ],
        )[0]
    )
    if (config.ssh_path, config.false_path, config.xpra_path) != (
        timing.ssh_path,
        timing.false_path,
        timing.xpra_path,
    ):
        raise RuntimeError("the production parser resolved different local programs")
    return config


def case_marker(case: str, transport: str) -> str:
    if case == QUIC_CASE:
        return QUIC_MARKER
    if case == "abrupt":
        marker = ABRUPT_MARKER
    elif case == AGENT_CASE:
        marker = AGENT_MARKER
    elif case == AUDIO_CASE:
        marker = AUDIO_MARKER
    else:
        marker = OWNED_MARKER if case in {"detach", GUI_CASE} else PERSISTENT_MARKER
    return transport_marker(marker, transport)


def print_session_diagnostics(session: XpraSession) -> None:
    """Print bounded local-only tails without exposing private runtime paths."""
    streams = {
        "client stderr": session.client_stderr.text(),
        "client stdout": session.client_stdout.text(),
    }
    if session.remote is not None:
        streams["remote stderr"] = session.remote.stderr_tail.text()
        streams["remote stdout"] = session.remote.stdout_tail.text()
    private_paths = tuple(
        str(path)
        for path in (
            session._wrapper,
            session.master.control_path,
            session.master.runtime_dir,
            session.quic_local,
        )
        if path is not None
    )
    for label, raw in streams.items():
        if not raw:
            continue
        for private_path in private_paths:
            raw = raw.replace(private_path, "<private-path>")
        printable = "\n".join(
            "".join(character for character in line if character.isprintable())
            for line in raw.splitlines()
        )
        print(
            f"live Xpra {label} tail:\n{printable[-LIVE_DIAGNOSTIC_CHARACTERS:]}",
            file=sys.stderr,
        )


def verify_master_argv(session: XpraSession) -> None:
    process = session.master.process
    if process is None or process.returncode is not None:
        raise RuntimeError("the owned SSH master is not running")
    argv = Path(f"/proc/{process.pid}/cmdline").read_bytes().split(b"\0")
    if any(item.startswith((b"-L", b"-R", b"-D")) for item in argv):
        raise RuntimeError("the owned SSH master contains a forwarding option")
    for required in (
        b"ClearAllForwardings=yes",
        b"ForwardAgent=no",
        b"ForwardX11=no",
    ):
        if required not in argv:
            raise RuntimeError("the owned SSH master lacks an isolation option")


async def remote_identity_ready(
    session: XpraSession,
    marker: str,
    expected_display: str,
    *,
    diagnostic: dict[str, bool | int | str] | None = None,
) -> bool:
    command = shlex.join(
        (
            "python3",
            "-c",
            """\
import os
import sys

marker, expected_display = sys.argv[1:]
try:
    fields = open(marker, encoding="ascii").read().split()
    pid_text, recorded_start, display = fields
    pid = int(pid_text)
    stat_text = open(f"/proc/{pid}/stat", encoding="ascii").read()
    closing = stat_text.rfind(")")
    actual_start = stat_text[closing + 2:].split()[19]
    command = open(f"/proc/{pid}/cmdline", "rb").read().split(b"\\0", 1)[0]
except (FileNotFoundError, OSError, ValueError, IndexError) as error:
    print(type(error).__name__)
    raise SystemExit(1)
print(f"display={display}, start-match={recorded_start == actual_start}, command={os.path.basename(os.fsdecode(command))}")
raise SystemExit(
    0 if display == expected_display and recorded_start == actual_start
    and os.path.basename(os.fsdecode(command)) == "python3" else 1
)
""",
            marker,
            expected_display,
        )
    )
    status, stdout, _stderr = await session._run_mux(command)
    if diagnostic is not None:
        diagnostic["remote_identity"] = stdout.decode(
            "utf-8", errors="replace"
        ).strip()[:256]
    return status == 0


async def account_udp_sockets(session: XpraSession) -> list[list[object]]:
    """List the remote account's UDP sockets with ss, independent of the product."""
    status, stdout, _stderr = await session._run_mux("ss -Hlune")
    if status:
        raise RuntimeError("cannot inspect remote UDP sockets")
    uid = None
    sockets: list[list[object]] = []
    for line in stdout.decode("utf-8", errors="replace").splitlines():
        fields = line.split()
        owner = next((field for field in fields if field.startswith("uid:")), None)
        if len(fields) < 5 or owner is None:
            continue
        if uid is None:
            status, own, _stderr = await session._run_mux("id -u")
            uid = own.decode().strip()
        if owner != f"uid:{uid}":
            continue
        address, _separator, port = fields[3].rpartition(":")
        # ss prints a dual-stack wildcard socket as "*".
        address = "::" if address == "*" else address.strip("[]").partition("%")[0]
        sockets.append([ipaddress.ip_address(address).compressed, int(port)])
    return sorted(sockets)


async def verify_remote_listeners(session: XpraSession, target_ssh_port: int) -> None:
    """Allow no Xpra listener over SSH, and exactly the planned one over QUIC."""
    await verify_no_remote_tcp_listener(session, target_ssh_port)
    sockets = await account_udp_sockets(session)
    binds, port = session.quic_binds, session.quic_port
    if session.persistent is not None:
        # The server keeps the transport it started with, whatever attaches.
        listener = session.persistent.record.get("quic")
        binds, port = (
            (tuple(listener["binds"]), listener["port"]) if listener else ((), None)
        )
    elif not session.quic:
        binds, port = (), None
    if binds and port is None:
        raise RuntimeError("the QUIC session has no verified listener")
    expected = sorted([address, port] for address in binds)
    # Concurrent QUIC sessions of the same case hold other ports of the range;
    # without a listener the account holds no UDP socket at all.
    if (
        [item for item in sockets if item[1] == port] != expected
        or port is None
        and sockets
        or any(item[1] not in session.config.quic_ports for item in sockets)
    ):
        raise RuntimeError(f"the remote account's UDP sockets differ: {sockets}")


async def verify_no_remote_tcp_listener(
    session: XpraSession, target_ssh_port: int
) -> None:
    status, stdout, _stderr = await session._run_mux("ss -Hltn")
    if status != 0:
        raise RuntimeError("cannot inspect remote TCP listeners")
    listeners = stdout.decode("utf-8", errors="replace")
    expected = tuple(f":{port} " for port in (target_ssh_port, FORWARDING_PORT))
    unexpected = [
        line
        for line in listeners.splitlines()
        if not any(suffix in f"{line} " for suffix in expected)
    ]
    if unexpected or "15000" in listeners:
        details = repr(unexpected or listeners.splitlines())[:1024]
        raise RuntimeError(
            f"the Xpra target exposes an unexpected TCP listener: {details}"
        )


async def local_window_state(session: XpraSession) -> tuple[bool, str]:
    status, stdout, _stderr = await session._run_local(
        ["xwininfo", "-root", "-tree"], session.config.probe_timeout
    )
    text = stdout.decode("utf-8", errors="replace")
    named_windows = " | ".join(
        line.strip() for line in text.splitlines() if '"' in line
    )[-2048:]
    return status == 0 and OWNED_TITLE in text, named_windows


def window_pixels_sent(output: bytes) -> bool:
    for raw_line in output.decode("utf-8", errors="replace").splitlines():
        key, separator, value = raw_line.partition("=")
        if not separator or not key.endswith(".damage.packets_sent"):
            continue
        try:
            if int(value) > 0:
                return True
        except ValueError:
            continue
    return False


def window_title_present(output: bytes) -> bool:
    return any(
        separator and key.endswith(".title") and value == OWNED_TITLE
        for raw_line in output.decode("utf-8", errors="replace").splitlines()
        for key, separator, value in (raw_line.partition("="),)
    )


async def wait_for_attach(
    session: XpraSession,
    task: asyncio.Task[int],
    *,
    marker: str,
    verify_local_window: bool,
    target_ssh_port: int,
) -> None:
    deadline = asyncio.get_running_loop().time() + ATTACH_TIMEOUT
    state: dict[str, bool | int | str] = {
        "client_running": False,
        "local_window": False,
        "remote_application": False,
    }
    while asyncio.get_running_loop().time() < deadline:
        if task.done():
            await task
            raise RuntimeError("the Xpra session exited before attach verification")
        client = session.client
        state["client_running"] = client is not None and client.returncode is None
        display = session._remote_display or ""
        if state["client_running"] and display:
            state["remote_application"] = await remote_identity_ready(
                session, marker, display, diagnostic=state
            )
        if state["client_running"] and state["remote_application"]:
            wrapper = session._wrapper
            if wrapper is None:
                raise RuntimeError("the Xpra session did not create its mux wrapper")
            status, stdout, _stderr = await session._run_mux(
                owned_xpra_program(
                    build_xpra_command_argv(
                        "server",
                        "info",
                        XPRA_LOCATION,
                        display=display,
                    )
                ),
                session.config.probe_timeout,
            )
            state["info_status"] = status
            state["info_title"] = window_title_present(stdout)
            state["pixels_sent"] = window_pixels_sent(stdout)
            local_window, local_tree = await local_window_state(session)
            state["local_window"] = not verify_local_window or local_window
            if verify_local_window:
                state["local_tree"] = local_tree
            if (
                status == 0
                and state["info_title"]
                and state["pixels_sent"]
                and state["local_window"]
            ):
                observation = await application_state(session, marker)
                if observation.get("application_environment") != dict(
                    session.config.application_environment
                ):
                    raise RuntimeError("the remote application environment changed")
                verify_master_argv(session)
                await verify_remote_listeners(session, target_ssh_port)
                return
        await asyncio.sleep(0.2)
    raise RuntimeError(
        "timed out waiting for the Xpra client on "
        f"{session._remote_display or 'unknown display'}: "
        f"{json.dumps(state, sort_keys=True)}"
    )


async def disconnect(session: XpraSession, task: asyncio.Task[int], mode: str) -> None:
    """Exercise the same disconnect operations in both lifetime modes."""
    if mode == "detach":
        if session._wrapper is None:
            raise RuntimeError("the detach case has no mux wrapper")
        status, _stdout, _stderr = await session._run_local(
            list(
                build_xpra_command_argv(
                    "client",
                    "detach",
                    session.config.xpra_path,
                    uri=session._uri(),
                    ssh_wrapper=session._wrapper,
                )
            ),
            session.config.probe_timeout,
        )
        if status != 0 or await asyncio.wait_for(task, CLEANUP_TIMEOUT) != 0:
            raise RuntimeError("the real Xpra client could not detach cleanly")
        return
    if mode == "cancel":
        task.cancel()
        try:
            await asyncio.wait_for(task, CLEANUP_TIMEOUT)
        except asyncio.CancelledError:
            return
        raise RuntimeError("session cancellation was ignored")
    if mode == "master-close":
        await session.master.close()
    else:
        process = session.client if mode == "client-kill" else session.master.process
        if process is None:
            raise RuntimeError("the loss case has no owned process")
        os.killpg(process.pid, signal.SIGKILL)
    try:
        await asyncio.wait_for(task, CLEANUP_TIMEOUT)
    except SSHError as error:
        if error.code not in {
            "connection_lost",
            "xpra_client_failed",
            "xpra_server_exited",
            "persistent_operation_failed",
        }:
            raise
    else:
        raise RuntimeError("process loss did not fail the local session")


async def persistent_identity(session: XpraSession, marker: str) -> dict[str, object]:
    persistent = session.persistent
    if persistent is None or not await persistent.refresh():
        raise RuntimeError("the persistent user service is not running")
    status, stdout, _stderr = await session._run_mux(shlex.join(("cat", marker)))
    if status:
        raise RuntimeError("the persistent application marker is missing")
    record = persistent.record
    app_pid = stdout.decode().split()[0]
    bus = (await application_state(session, marker))["bus"]
    unit = f"elsewindow-{record['key']}.service"
    for pid in (
        app_pid,
        str(record["xpra_pid"]),
        str(bus["pid"]),
        *(str(service["pid"]) for service in bus["services"]),
    ):
        status, cgroup, _stderr = await session._run_mux(
            shlex.join(("cat", f"/proc/{pid}/cgroup"))
        )
        if status or unit not in cgroup.decode():
            raise RuntimeError(
                "the persistent application is outside its owned user-service cgroup"
            )
    return {
        "application": stdout.decode().strip(),
        "bus": bus,
        **{
            name: record[name]
            for name in ("key", "token", "xpra_pid", "xpra_start", "display")
        },
    }


async def exit_application(
    session: XpraSession, task: asyncio.Task[int], marker: str, code: int
) -> None:
    if not await remote_identity_ready(session, marker, session._remote_display or ""):
        raise RuntimeError("refusing to signal an unverified fixture")
    status, _stdout, _stderr = await session._run_mux(
        shlex.join(
            (
                "python3",
                "-c",
                "import sys;open(sys.argv[1], 'x').write(sys.argv[2]+'\\n')",
                f"{marker}.exit",
                str(code),
            )
        )
    )
    if status or await asyncio.wait_for(task, CLEANUP_TIMEOUT) != 0:
        raise RuntimeError("application exit did not close the persistent session")


async def cancel_driver(task: asyncio.Task[int]) -> None:
    if not task.done():
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, SSHError):
            pass


async def concurrent_session(
    config: XpraConfig, arguments: argparse.Namespace
) -> tuple[str, str, dict, int | None]:
    """Reuse the same fixture and production lifecycle alongside the first copy."""
    marker = case_marker(arguments.case, arguments.transport) + "-concurrent"
    session = XpraSession(
        replace(config, application=(REMOTE_APP, marker, OWNED_TITLE))
    )
    task = asyncio.create_task(session.run())
    try:
        await wait_for_attach(
            session,
            task,
            marker=marker,
            verify_local_window=arguments.verify_local_window,
            target_ssh_port=arguments.target_ssh_port,
        )
        display = session._remote_display
        if display is None:
            raise RuntimeError("concurrent session did not publish its display")
        bus = (await application_state(session, marker))["bus"]
        await exit_application(session, task, marker, 0)
        return session.session_id, display, bus, session.quic_port
    except Exception:
        print_session_diagnostics(session)
        raise
    finally:
        await cancel_driver(task)


async def run_agent_case(arguments: argparse.Namespace) -> dict[str, object]:
    """Resume the operator's persistent command and finish agent turns."""
    config = agent_session_config(arguments)
    marker = case_marker(AGENT_CASE, arguments.transport)
    sessions: list[str] = []
    provisional_sessions: list[str] = []
    displays: list[str] = []
    buses: list[dict] = []
    notifications: list[dict] = []
    identity: dict[str, object] | None = None
    desktop: LocalDesktop | None = None
    try:
        for mode in ("detach", "exit-zero"):
            session = XpraSession(config)
            initial_id = session.session_id
            task = asyncio.create_task(session.run())
            try:
                await wait_for_attach(
                    session,
                    task,
                    marker=marker,
                    verify_local_window=arguments.verify_local_window,
                    target_ssh_port=arguments.target_ssh_port,
                )
                display = session._remote_display
                if display is None or session.persistent is None:
                    raise RuntimeError(
                        "the operator command did not attach persistently"
                    )
                if session.session_id != initial_id:
                    provisional_sessions.append(initial_id)
                if sessions and session.session_id != sessions[0]:
                    raise RuntimeError(
                        "persistent reconnect changed the shared log identity"
                    )
                sessions.append(session.session_id)
                displays.append(display)
                current = await persistent_identity(session, marker)
                if identity is not None and current != identity:
                    raise RuntimeError(
                        "reconnect replaced the running application or server"
                    )
                identity = current
                if current["bus"] not in buses:
                    buses.append(current["bus"])
                if desktop is None:
                    desktop = LocalDesktop(session)
                    await desktop.start()
                desktop.session = session
                notifications.append(
                    await verify_agent_notification(
                        session, desktop, marker, OWNED_TITLE
                    )
                )
                if mode == "detach":
                    await disconnect(session, task, mode)
                    await asyncio.sleep(config.lease_timeout + config.grace_timeout + 1)
                else:
                    await exit_application(session, task, marker, 0)
            except Exception as error:
                print_session_diagnostics(session)
                raise RuntimeError(f"{AGENT_CASE}/{mode}: {error}") from error
            finally:
                await cancel_driver(task)
    finally:
        if desktop is not None:
            await desktop.close()
    return {
        "declined": False,
        "display": displays[-1],
        "displays": displays,
        "identity": identity,
        "connections": len(sessions),
        "sessions": sessions,
        "provisional_sessions": provisional_sessions,
        "log_level": config.log_level,
        "buses": buses,
        "notifications": notifications,
    }


def overheard(session: XpraSession) -> list[str]:
    """Collect what a session reports, without keeping it from its journal."""
    messages: list[str] = []
    emit = session.journal.emit

    def listen(priority: int, message: str | bytes, **options: Any) -> None:
        messages.append(str(message))
        emit(priority, message, **options)

    session.journal.emit = listen  # type: ignore[method-assign]
    return messages


async def run_audio_case(arguments: argparse.Namespace) -> dict[str, object]:
    """Play exact sound in both lifetimes, across a lost connection and without it."""
    banned = session_config(arguments)
    config = replace(banned, connection=ConnectionSpec.from_alias(FORWARDING_ALIAS))
    marker = case_marker(AUDIO_CASE, arguments.transport)
    evidence: dict[str, list] = {
        name: []
        for name in (
            "sessions",
            "refused_sessions",
            "shared_sessions",
            "provisional_sessions",
            "buses",
            "displays",
        )
    }
    ordinary = (("pulseaudio", False, True, "exit"),)
    resumed = (
        # The same application plays again after its connection broke.
        ("pipewire", True, True, "abrupt"),
        ("pipewire", True, True, "detach"),
        ("pipewire", True, False, "exit"),
    )
    # A running application cannot gain what it was not started with.
    silent = (
        ("pulseaudio", True, False, "detach"),
        ("pulseaudio", True, True, "refused"),
        ("pulseaudio", True, False, "exit"),
    )
    async with SoundServer("pulseaudio") as server:
        # The other port's sshd forbids it, and ssh alone would not say so.
        os.environ["PULSE_SERVER"] = f"unix:{server.socket}"
        session = XpraSession(replace(banned, persistent=False, audio=True))
        evidence["refused_sessions"].append(session.session_id)
        error = await refused_run(session, config.ready_timeout + 60)
        if error.code != "audio_failed" or "DisableForwarding" not in error.message:
            raise error
    place = None
    for kind, persistent, sound, end in (*ordinary, *resumed, *silent):
        async with SoundServer(kind) as server:
            os.environ["PULSE_SERVER"] = f"unix:{server.socket}"
            session = XpraSession(replace(config, persistent=persistent, audio=sound))
            initial_id = session.session_id
            messages = overheard(session)
            if end == "refused":
                error = await refused_run(session, config.ready_timeout + 60)
                if error.code != "persistent_audio_mismatch":
                    raise error
                if session.session_id != initial_id:
                    evidence["provisional_sessions"].append(initial_id)
                continue
            task = asyncio.create_task(session.run())
            try:
                await wait_for_attach(
                    session,
                    task,
                    marker=marker,
                    verify_local_window=arguments.verify_local_window,
                    target_ssh_port=arguments.target_ssh_port,
                )
                evidence["displays"].append(session._remote_display)
                evidence["sessions"].append(session.session_id)
                if session.session_id != initial_id:
                    evidence["provisional_sessions"].append(initial_id)
                bus = (await application_state(session, marker))["bus"]
                if bus not in evidence["buses"]:
                    evidence["buses"].append(bus)
                variables = await application_sound(session, marker)
                if sound:
                    if set(variables) != {"PULSE_SERVER", "PULSE_CLIENTCONFIG"}:
                        raise RuntimeError(f"wrong sound variables: {variables}")
                    if end == "detach" and variables != place:
                        raise RuntimeError("the sound socket moved on reconnect")
                    place = variables
                    await verify_playback(session, server, variables)
                    if end == "detach":
                        # A refused client must leave the sound of this one alone.
                        other = XpraSession(
                            replace(
                                config, persistent=True, clipboard="off", audio=True
                            )
                        )
                        evidence["provisional_sessions"].append(other.session_id)
                        evidence["shared_sessions"].append(session.session_id)
                        error = await refused_run(other, config.ready_timeout + 60)
                        if error.code != "persistent_configuration_mismatch":
                            raise error
                        await verify_playback(session, server, variables)
                    if not persistent:
                        await verify_connections(session, variables)
                elif bool(variables) != (kind == "pipewire"):
                    raise RuntimeError(f"unexpected sound variables: {variables}")
                # Only an application that could play is reported as silent.
                silenced = any("stays silent" in message for message in messages)
                if silenced != (not sound and bool(variables)):
                    raise RuntimeError(f"wrong report about silence: {messages}")
                if end == "exit":
                    await exit_application(session, task, marker, 0)
                else:
                    await disconnect(session, task, end)
            except Exception as error:
                await save_failure(session)
                print_session_diagnostics(session)
                raise RuntimeError(
                    f"{AUDIO_CASE}/{kind}/{end}: {error}\n{server.logs()}"
                ) from error
            finally:
                await cancel_driver(task)
    return evidence | {
        "display": evidence["displays"][-1],
        "log_level": config.log_level,
    }


async def run_case(
    arguments: argparse.Namespace, notifications: Path
) -> dict[str, object]:
    if arguments.case == AGENT_CASE:
        return await run_agent_case(arguments)
    if arguments.case == QUIC_CASE:
        return await run_quic_case(arguments)
    if arguments.case == AUDIO_CASE:
        return await run_audio_case(arguments)
    config = session_config(arguments)
    marker = case_marker(arguments.case, arguments.transport)
    sessions = []
    provisional_sessions = []
    buses = []
    modes = (
        (*PERSISTENT_DISCONNECTS, "exit-zero", "exit-error")
        if arguments.case == "persistent"
        else ("exit-zero",)
        if arguments.case in {"linger", "linger-declined"}
        else ("detach",)
        if arguments.case == GUI_CASE
        else (arguments.case,)
    )
    identity: dict[str, object] | None = None
    displays = []
    for index, mode in enumerate(modes):
        selected = config
        # A service started with a QUIC listener also resumes over SSH. The
        # reconnect after client-kill stays on QUIC: the killed QUIC client is
        # still listed on the server, and the new one must replace it.
        if arguments.case == "persistent" and config.transport == "quic" and index == 3:
            selected = replace(config, transport="ssh")
        session = XpraSession(selected)
        initial_id = session.session_id
        task = asyncio.create_task(session.run())
        try:
            await wait_for_attach(
                session,
                task,
                marker=marker,
                verify_local_window=arguments.verify_local_window,
                target_ssh_port=arguments.target_ssh_port,
            )
            display = session._remote_display
            if display is None:
                raise RuntimeError("the Xpra server did not publish its display")
            displays.append(display)
            if session.session_id != initial_id:
                provisional_sessions.append(initial_id)
            if arguments.case == "linger-declined" and (
                session.persistent is not None or session.session_id != initial_id
            ):
                raise RuntimeError(
                    "declining linger did not select an ordinary session"
                )
            if config.persistent and sessions and session.session_id != sessions[0]:
                raise RuntimeError(
                    "persistent reconnect changed the shared log identity"
                )
            sessions.append(session.session_id)
            bus = (await application_state(session, marker))["bus"]
            if bus not in buses:
                buses.append(bus)
            if arguments.case in {"detach", GUI_CASE} or (
                arguments.case == "persistent"
                and mode in {PERSISTENT_DISCONNECTS[0], "exit-zero", "exit-error"}
            ):
                await verify_gui_defaults(
                    session,
                    marker,
                    notifications,
                    dialogs=GUI_DIALOGS if arguments.case == GUI_CASE else 1,
                )
            if arguments.case == "detach":
                (
                    other_id,
                    other_display,
                    other_bus,
                    other_port,
                ) = await concurrent_session(config, arguments)
                if (
                    other_id == session.session_id
                    or other_display == display
                    or other_bus == bus
                    or session.quic
                    and (other_port is None or other_port == session.quic_port)
                ):
                    raise RuntimeError(
                        "concurrent sessions share a log, display, bus or QUIC port"
                    )
                if task.done() or not await remote_identity_ready(
                    session, marker, display
                ):
                    raise RuntimeError(
                        "closing the other session affected the first copy"
                    )
                sessions.append(other_id)
                displays.append(other_display)
                buses.append(other_bus)
            if session.persistent is not None:
                current = await persistent_identity(session, marker)
                if identity is not None:
                    if mode == "exit-error":
                        if current["token"] == identity["token"]:
                            raise RuntimeError("a completed session was reused")
                    elif current != identity:
                        raise RuntimeError(
                            "reconnect replaced the running application or server"
                        )
                identity = current
                if arguments.case == "persistent" and mode == PERSISTENT_DISCONNECTS[0]:
                    channel = session._remote_logs[-1]
                    if channel.process is None:
                        raise RuntimeError("the persistent log channel was not started")
                    channel.process.terminate()
                    await asyncio.wait_for(channel.process.wait(), 5)
                    if channel.reader is not None:
                        await asyncio.wait_for(channel.reader, 5)
                    if (
                        task.done()
                        or await persistent_identity(session, marker) != current
                    ):
                        raise RuntimeError(
                            "log channel loss changed the persistent application"
                        )
            if mode.startswith("exit-"):
                await exit_application(
                    session, task, marker, 0 if mode == "exit-zero" else 23
                )
            else:
                await disconnect(session, task, mode)
            if session.persistent is not None:
                # Exceed the ordinary ownership lease with every SSH channel gone.
                await asyncio.sleep(config.lease_timeout + config.grace_timeout + 1)
            if (
                arguments.case == "persistent"
                and config.transport == "ssh"
                and index == 0
            ):
                provisional_sessions.extend(await refuse_quic_resume(config))
        except Exception as error:
            await save_failure(session)
            print_session_diagnostics(session)
            raise RuntimeError(f"{arguments.case}/{mode}: {error}") from error
        finally:
            await cancel_driver(task)
    return {
        "declined": arguments.case == "linger-declined",
        "display": displays[-1],
        "displays": displays,
        "identity": identity,
        "connections": len(modes) + (arguments.case == "detach"),
        "sessions": sessions,
        "provisional_sessions": provisional_sessions,
        "log_level": config.log_level,
        "buses": buses,
    }


async def refuse_quic_resume(config: XpraConfig) -> list[str]:
    """A service started over SSH cannot gain a QUIC listener on resume.

    The next connection of the case proves that the service is unchanged.
    """
    session = XpraSession(replace(config, transport="quic"))
    initial_id = session.session_id
    error = await refused_run(session, config.ready_timeout + 60)
    if error.code != "quic_transport_mismatch":
        raise error
    return [initial_id] if session.session_id != initial_id else []


async def raw_attach(
    session: XpraSession, certificate: Path, secret: Path, scheme: str = "quic"
) -> int:
    """Attach like an outsider with chosen trust and secret; return its status."""
    if session.quic_host is None or session.quic_port is None:
        raise RuntimeError("the QUIC listener is unknown")
    _quic, separator, address = quic.uri(
        session.quic_host, session.quic_port
    ).partition("://")
    status, _stdout, _stderr = await session._run_local(
        [
            str(session.config.xpra_path),
            "attach",
            f"{scheme}{separator}{address}",
            *static_cli_options("client", "base"),
            *production_transport_options("client", DEFAULT_ENCODING_PROFILE),
            *quic.client_options(certificate, secret),
        ],
        RAW_ATTACH_TIMEOUT,
    )
    return status


async def attached_clients(session: XpraSession) -> frozenset[str]:
    return await session._attached_clients()


def damage_packets(output: bytes) -> int:
    """Sum the picture updates every window has sent, from public xpra info."""
    total = 0
    for raw_line in output.decode("utf-8", errors="replace").splitlines():
        key, separator, value = raw_line.partition("=")
        if separator and key.endswith(".damage.packets_sent") and value.isdigit():
            total += int(value)
    return total


async def save_failure(session: XpraSession) -> None:
    """Keep the screen and the server's state; never hide the real failure."""
    save_screen(FAILURE_SCREEN)
    with suppress(OSError, RuntimeError, SSHError, TimeoutError):
        Path(FAILURE_INFO).write_bytes(await server_info(session))


async def server_info(session: XpraSession) -> bytes:
    status, stdout, _stderr = await session._run_mux(
        owned_xpra_program(
            build_xpra_command_argv(
                "server", "info", XPRA_LOCATION, display=session._remote_display
            )
        ),
        session.config.probe_timeout,
    )
    if status:
        raise RuntimeError("the remote Xpra server did not answer xpra info")
    return stdout


async def refused_run(session: XpraSession, timeout: float) -> SSHError:
    """Run a session that must fail; never let a regression hang the matrix."""
    task = asyncio.create_task(session.run())
    try:
        await asyncio.wait_for(task, timeout)
    except SSHError as error:
        return error
    except TimeoutError:
        raise RuntimeError("a session that must be refused kept running") from None
    raise RuntimeError("a session that must be refused succeeded")


def production_config(
    arguments: argparse.Namespace, options: tuple[str, ...], marker: str
) -> XpraConfig:
    """Parse an operator command line with only live-topology timing added."""
    timing = session_config(arguments)
    config = XpraConfig.from_namespace(
        cli.parse_arguments(
            cli.build_parser(),
            [
                "--ssh-alias",
                TARGET_ALIAS,
                *options,
                f"--log-level={timing.log_level}",
                f"--connect-timeout={timing.connect_timeout}",
                f"--ready-timeout={timing.ready_timeout}",
                f"--probe-timeout={timing.probe_timeout}",
                f"--poll-interval={timing.poll_interval}",
                f"--heartbeat-interval={timing.heartbeat_interval}",
                f"--lease-timeout={timing.lease_timeout}",
                f"--cleanup-grace={timing.grace_timeout}",
                "--",
                REMOTE_APP,
                marker,
                OWNED_TITLE,
            ],
        )[0]
    )
    if config.xpra_path != timing.xpra_path:
        raise RuntimeError("the production parser resolved a different local Xpra")
    return replace(config, application_environment=APPLICATION_ENVIRONMENT)


async def run_quic_case(arguments: argparse.Namespace) -> dict[str, object]:
    """Prove the QUIC listener's refusals and protections; never fall back."""
    # Reach the target by address through --quic-host, as an operator would
    # when the SSH host name does not lead to the UDP listener.
    target = socket.getaddrinfo("live-target", None, socket.AF_INET)[0][4][0]
    # Two explicit addresses: the listener needs one socket for each.
    config = production_config(
        arguments,
        (
            "--transport=quic",
            f"--quic-host={target}",
            "--quic-ports=14600-14603",
            f"--quic-bind={target}",
            "--quic-bind=127.0.0.1",
        ),
        QUIC_MARKER,
    )
    refused_limit = config.ready_timeout + 60
    sessions: list[str] = []
    displays: list[str] = []
    buses: list[dict] = []
    refusals: dict[str, object] = {}

    proxied = XpraSession(
        replace(
            config, connection=ConnectionSpec.from_alias(PROXIED_ALIAS), quic_host=None
        )
    )
    sessions.append(proxied.session_id)
    refusals["proxied"] = (await refused_run(proxied, refused_limit)).code
    if refusals["proxied"] != "quic_host_required":
        raise RuntimeError(f"a proxied alias was not refused: {refusals}")

    session = XpraSession(config)
    scratch = Path(tempfile.mkdtemp(prefix="elsewindow-live-quic-"))
    used = scratch / "used-secret"
    prepare = session._prepare_quic_attach

    async def capture() -> None:
        await prepare()
        assert session.quic_local is not None
        # Keep the consumed secret by a second name, without copying it.
        os.link(session.quic_local / quic.SECRET_NAME, used)

    session._prepare_quic_attach = capture  # type: ignore[method-assign]
    confirm = session._confirm_quic_attach
    confirmed = asyncio.Event()

    async def confirmation() -> None:
        try:
            await confirm()
        finally:
            confirmed.set()

    # The window can appear before the next poll confirms the attach.
    session._confirm_quic_attach = confirmation  # type: ignore[method-assign]
    lifecycle = session._wait_lifecycle

    async def ended() -> int:
        status = await lifecycle()
        # Elsewindow stops a client that outlives its server. Here the server's
        # own disconnect must end it, before that clean-up can.
        assert session.client is not None
        try:
            client = await asyncio.wait_for(session.client.wait(), CLIENT_END_TIMEOUT)
        except TimeoutError:
            raise SSHError(
                "xpra_client_failed", "the QUIC client was not told of the server's end"
            ) from None
        if client:
            raise SSHError(
                "xpra_client_failed", f"the QUIC client ended with status {client}"
            )
        return status

    session._wait_lifecycle = ended  # type: ignore[method-assign]
    task = asyncio.create_task(session.run())
    try:
        await wait_for_attach(
            session,
            task,
            marker=QUIC_MARKER,
            verify_local_window=arguments.verify_local_window,
            target_ssh_port=arguments.target_ssh_port,
        )
        sessions.append(session.session_id)
        if (
            session._remote_display is None
            or session.quic_local is None
            or session.quic_directory is None
            or session.client is None
        ):
            raise RuntimeError("the QUIC session did not publish its listener")
        displays.append(session._remote_display)
        buses.append((await application_state(session, QUIC_MARKER))["bus"])
        if session.quic_binds != (target, "127.0.0.1"):
            raise RuntimeError(f"unexpected QUIC binds {session.quic_binds}")
        command = Path(f"/proc/{session.client.pid}/cmdline").read_bytes()
        if f"quic://{target}:{session.quic_port}/".encode() not in command:
            raise RuntimeError("the attached client does not use the QUIC listener")
        await asyncio.wait_for(confirmed.wait(), config.ready_timeout)
        secret = f"{session.quic_directory}/{quic.SECRET_NAME}"
        status, _stdout, _stderr = await session._run_mux(
            shlex.join(("test", "!", "-e", secret))
        )
        if status or (session.quic_local / quic.SECRET_NAME).exists():
            raise RuntimeError("the one-time QUIC secret outlived its attach")
        foreign = scratch / "foreign"
        created = await asyncio.create_subprocess_exec(
            CLIENT_XPRA_PYTHON,
            "-I",
            "-c",
            "import importlib.util,pathlib,sys;"
            "spec=importlib.util.spec_from_file_location('q',sys.argv[1]);"
            "q=importlib.util.module_from_spec(spec);spec.loader.exec_module(q);"
            "q.create_material(pathlib.Path(sys.argv[2]))",
            quic.__file__,
            str(foreign),
        )
        if await created.wait():
            raise RuntimeError("cannot create a foreign QUIC certificate")
        # A valid pending credential leaves the certificate as the only obstacle.
        # It is generated straight into a private file by another process.
        valid = foreign / "valid"
        generated = await asyncio.create_subprocess_exec(
            CLIENT_XPRA_PYTHON,
            "-I",
            "-c",
            "import os,sys;"
            "fd=os.open(sys.argv[1],os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600);"
            "os.write(fd,os.urandom(int(sys.argv[2])).hex().encode())",
            str(valid),
            str(quic.SECRET_BYTES),
        )
        if await generated.wait():
            raise RuntimeError("cannot create the outsider's credential")
        staged = valid.read_bytes()
        await session._quic_call("secret-write", session.quic_directory, data=staged)
        try:
            status = await raw_attach(session, foreign / quic.CERTIFICATE_NAME, valid)
        finally:
            await session._quic_call(
                "secret-remove", session.quic_directory, data=staged
            )
        refusals["foreign-certificate"] = status
        pinned = session.quic_local / quic.CERTIFICATE_NAME
        refusals["used-secret"] = await raw_attach(session, pinned, used)
        # WebTransport sessions of the same listener need the same secret.
        refusals["used-secret-webtransport"] = await raw_attach(
            session, pinned, used, "wt"
        )
        if (
            quic.CLIENT_FAILURES.get(refusals["foreign-certificate"])  # type: ignore[arg-type]
            != "quic_certificate_rejected"
            or quic.CLIENT_FAILURES.get(refusals["used-secret"])  # type: ignore[arg-type]
            != "quic_authentication_failed"
            or quic.CLIENT_FAILURES.get(refusals["used-secret-webtransport"])  # type: ignore[arg-type]
            != "quic_authentication_failed"
        ):
            raise RuntimeError(f"an outsider QUIC attach was not refused: {refusals}")
        probe = await asyncio.create_subprocess_exec(
            CLIENT_XPRA_PYTHON,
            "-I",
            str(Path(__file__).with_name("live_support") / "quic_probe.py"),
            target,
            str(session.quic_port),
            str(pinned),
            quic.SERVER_NAME,
            stdout=asyncio.subprocess.PIPE,
        )
        try:
            output, _stderr = await asyncio.wait_for(probe.communicate(), 60)
        finally:
            if probe.returncode is None:
                probe.kill()
                await probe.wait()
        surface = json.loads(output)
        refusals["surface"] = surface
        # Every script name must reach Xpra's file handler and its 404, so the
        # request was handled and no info script answered it.
        paths = [name for name in surface if name.startswith("/")]
        if (
            surface.get("connected") is not True
            or "/Info" not in paths
            or any(
                surface[path].get("status") != "404"
                or surface[path].get("body") != "Path not found"
                for path in paths
            )
        ):
            raise RuntimeError(
                f"the QUIC listener served an anonymous request: {surface}"
            )
        if surface.get("webtransport") != {
            "statuses": ["200", "200", "503"],
            "ended": True,
            "again": "200",
        } or surface.get("unanswered"):
            raise RuntimeError(
                f"the QUIC listener mishandled a WebTransport request: {surface}"
            )
        # Outlast aioquic's idle timeout with keepalive pings only, once
        # GTK's cursor blinking has stopped.
        await asyncio.sleep(QUIC_SETTLE_SECONDS)
        before = damage_packets(await server_info(session))
        await asyncio.sleep(QUIC_IDLE_SECONDS)
        if (
            task.done()
            or session.client.returncode is not None
            or len(await attached_clients(session)) != 1
        ):
            raise RuntimeError("the attached QUIC client did not survive the checks")
        if damage_packets(await server_info(session)) != before:
            raise RuntimeError("the idle check carried picture updates")
        await verify_remote_listeners(session, arguments.target_ssh_port)
        await exit_application(session, task, QUIC_MARKER, 0)
    except Exception as error:
        print_session_diagnostics(session)
        raise RuntimeError(f"{QUIC_CASE}/attached: {error}") from error
    finally:
        await cancel_driver(task)
        shutil.rmtree(scratch, ignore_errors=True)

    for name, changes, expected in (
        # A loopback-only listener is unreachable for the client, like a
        # firewall, and proves that explicit binds are the only listeners.
        ("unreachable", {"quic_binds": ("127.0.0.1",)}, "quic_unreachable"),
        ("exhausted", {"quic_ports": QUIC_BUSY_PORTS}, "quic_ports_exhausted"),
        # On a dual-stack host [::] already covers IPv4: refused before Xpra.
        ("conflict", {"quic_binds": ("0.0.0.0", "::")}, "quic_bind_unavailable"),
    ):
        failing = XpraSession(replace(config, **changes))
        sessions.append(failing.session_id)
        refusals[name] = (await refused_run(failing, refused_limit)).code
        if failing._remote_display is not None:
            displays.append(failing._remote_display)
        # An error, never a silent SSH attach, ends a failed QUIC session.
        if refusals[name] != expected:
            raise RuntimeError(f"the {name} QUIC listener was not refused: {refusals}")
    return {
        "declined": False,
        "display": displays[0],
        "displays": displays,
        "identity": None,
        "connections": 4,
        "sessions": sessions,
        "provisional_sessions": [],
        "log_level": config.log_level,
        "buses": buses,
        "refusals": refusals,
    }


async def run_with_notifications(arguments: argparse.Namespace) -> dict[str, object]:
    with tempfile.TemporaryDirectory(prefix="elsewindow-live-gui-") as temporary:
        path = Path(temporary) / "notifications.json"
        recorder = await asyncio.create_subprocess_exec(
            "/usr/bin/python3",
            str(Path(__file__).with_name("live_support") / "notification_recorder.py"),
            str(path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            assert recorder.stdout is not None
            if await asyncio.wait_for(recorder.stdout.readline(), 10) != b"ready\n":
                raise RuntimeError(
                    "the disposable desktop notification service did not start"
                )
            return await run_case(arguments, path)
        finally:
            if recorder.returncode is None:
                recorder.terminate()
                try:
                    await asyncio.wait_for(recorder.wait(), 5)
                except TimeoutError:
                    recorder.kill()
                    await recorder.wait()


def main() -> int:
    try:
        verify_packaged_product()
        arguments = parse_arguments()
        evidence = asyncio.run(run_with_notifications(arguments))
        print("\n" + LIVE_EVIDENCE_PREFIX + json.dumps(evidence, sort_keys=True))
    except (OSError, RuntimeError, SSHError, ValueError) as error:
        print(f"live Xpra case failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
