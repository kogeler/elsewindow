# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Owned Xpra server, client, and SSH lifecycle orchestration."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import sys
import tempfile
from pathlib import Path
from typing import Any, cast

from ssh_wrapper.connection import OpenSSHMaster, SSHMasterSettings, validate_ssh_host
from ssh_wrapper.errors import SSHError
from ssh_wrapper.remote_process import BoundedTail, OwnedRemoteProcess

from . import audio, quic
from .config import DEFAULT_ENCODING_PROFILE, SUPPORTED_CLIPBOARD_POLICIES, XpraConfig
from .container import COMMAND_TIMEOUT, ContainerMaster, ContainerSpec
from .container_lifecycle import private_runtime
from .desktop import NOTIFICATION_PACKAGES, application_argv, probe_argv, probe_result
from .journal import (
    PRIORITIES,
    REMOTE_LOADER,
    XPRA_LOCATION,
    XPRA_MISSING,
    XPRA_NAME,
    Journal,
    XpraLogStream,
    remote_argv,
    remote_source,
    xpra_directory,
    xpra_environment,
)
from .live_config import (
    command_cli_options,
    load_live_cli,
    network_profile,
    production_encoding,
    production_transport_options,
    static_cli_options,
)
from .log_transport import LogTransportError, RemoteLogChannel
from .persistent import ERRORS as PERSISTENT_ERRORS
from .persistent import PersistentSession
from .provision import LocalHost, MuxHost, Provisioner, provide_python, terminal
from .shared_memory import SharedMemoryError, SharedPixels, release_reason

LOCAL_PROCESS_STOP_TIMEOUT = 5.0
# A stopping container ends all its processes, but not in a fixed order.
CONTAINER_LOSS_GRACE = 2.0
SSH_CONFIGURATION_TIMEOUT = 15.0
QUIC_PACKAGES = "openssl"
CAPABILITY_TIMEOUT = 15.0
# The first start of an Xpra release unpacks it into the account's cache.
XPRA_START_TIMEOUT = 60.0
OPENGL_CAPABILITY_TIMEOUT = 45.0
RGB_OPENGL_TIMEOUT = 10.0
CLIENT_DIAGNOSTIC_LINES = 8
CLIENT_DIAGNOSTIC_CHARACTERS = 2 * 1024
CLIENT_DIAGNOSTIC_MARKERS = (
    "drm",
    "error",
    "failed",
    "failure",
    "connection",
    "disconnect",
    "handshake",
    "invalid",
    "metadata",
    "protocol",
    "renderer",
    "segmentation",
    "socket",
    "timeout",
    "unsupported",
    "warning",
    "wayland",
)
ANSI_ESCAPE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|[@-_])")
DISPLAY_PATTERN = re.compile(r"wayland-[0-9]+")
# Lines of the public `xpra info` output: the attached-client count, and the
# random session ID of each attached client. A client's `uuid` identifies its
# user, not the client instance.
CLIENT_COUNT = re.compile(r"^clients=[0-9]+$", re.MULTILINE)
CLIENT_SESSION = re.compile(
    r"^client\.[0-9]+\.session-id=([0-9a-f]{32})$", re.MULTILINE
)
REMOTE_SESSIONS_DIR = "$XDG_RUNTIME_DIR/xpra"
REMOTE_SOCKET_DIR = "$XDG_RUNTIME_DIR/xpra"
SERVER_RUNTIME_PATHS = {
    "--socket-dir": REMOTE_SOCKET_DIR,
    "--socket-dirs": REMOTE_SOCKET_DIR,
    "--sessions-dir": REMOTE_SESSIONS_DIR,
}
# The canonical live base is intentionally minimal. Restore ordinary GUI
# semantics without changing its transport policy or unrelated auxiliary I/O.
SERVER_GUI_OPTIONS = (
    "--cursors=yes",
    "--dpi=0",
    "--notifications=yes",
)
CLIENT_GUI_OPTIONS = (
    *SERVER_GUI_OPTIONS,
    "--keyboard-sync=yes",
    "--desktop-scaling=on",
    # The fork's notification presenter uses a helper from this client module.
    # Server-side tray forwarding remains explicitly disabled below.
    "--system-tray=yes",
)
NOTIFICATION_BUS_OPTIONS = (
    "--dbus=keep",
    "--dbus-launch=no",
    "--dbus-control=no",
)
SERVER_SECURITY_OPTIONS = (
    "--start-new-commands=no",
    *NOTIFICATION_BUS_OPTIONS,
    "--system-tray=no",
    "--mdns=no",
    "--ssh-upgrade=no",
    "--audio=no",
    "--webcam=no",
    "--printing=no",
    "--file-transfer=no",
    "--open-files=no",
    "--open-url=no",
)
CLIENT_SECURITY_OPTIONS = (
    *NOTIFICATION_BUS_OPTIONS,
    "--title=@title@",
    "--remote-logging=no",
    "--tray=no",
    "--splash=no",
    "--audio=no",
    "--webcam=no",
    "--printing=no",
    "--file-transfer=no",
    "--open-files=no",
    "--open-url=no",
)


def clipboard_options(policy: str) -> tuple[str, ...]:
    """Return the explicit Xpra options for one public clipboard policy."""
    if policy not in SUPPORTED_CLIPBOARD_POLICIES:
        raise RuntimeError("the clipboard policy is invalid")
    # The fork's client clipboard gate also isolates unrelated X11 features.
    # Apply only the symmetric server policy, not those test-only workarounds.
    return tuple(load_live_cli()["server"]["clipboard"][policy])


def gui_options(role: str, notifications: bool) -> tuple[str, ...]:
    options = CLIENT_GUI_OPTIONS if role == "client" else SERVER_GUI_OPTIONS
    return tuple(
        option
        if notifications
        else option.replace("--notifications=yes", "--notifications=no").replace(
            "--system-tray=yes", "--system-tray=no"
        )
        for option in options
    )


def _translate_server_runtime_options(
    options: tuple[str, ...],
) -> tuple[tuple[str, ...], frozenset[str]]:
    """Translate canonical container-private paths without copying their values."""
    translated: list[str] = []
    replaced: set[str] = set()
    for option in options:
        name, separator, _value = option.partition("=")
        replacement = SERVER_RUNTIME_PATHS.get(name)
        if replacement is None:
            translated.append(option)
            continue
        if not separator or name in replaced:
            raise RuntimeError("the mirrored server runtime-path contract changed")
        translated.append(f"{name}={replacement}")
        replaced.add(name)
    return tuple(translated), frozenset(replaced)


def _production_server_base_options() -> tuple[str, ...]:
    """Translate only the fork's container-private paths to the owned runtime."""
    translated, replaced = _translate_server_runtime_options(
        static_cli_options("server", "base")
    )
    if replaced != set(SERVER_RUNTIME_PATHS):
        raise RuntimeError("the mirrored server runtime-path contract changed")
    return translated


def _production_server_info_options(
    display: str, options: tuple[str, ...]
) -> tuple[str, ...]:
    """Translate the canonical server-info target to the owned live session."""
    if DISPLAY_PATTERN.fullmatch(display) is None:
        raise RuntimeError("the remote Xpra display is invalid")
    translated_options, replaced = _translate_server_runtime_options(options)
    positional = tuple(
        index
        for index, option in enumerate(translated_options)
        if not option.startswith("-")
    )
    if len(positional) != 1 or not replaced:
        raise RuntimeError("the mirrored server info command contract changed")
    translated = list(translated_options)
    translated[positional[0]] = display
    return tuple(translated)


def build_xpra_command_argv(
    role: str,
    command: str,
    xpra_path: str | Path,
    *,
    display: str | None = None,
    uri: str | None = None,
    ssh_wrapper: str | Path | None = None,
    server_xpra: str = XPRA_LOCATION,
) -> tuple[str, ...]:
    """Build one canonical auxiliary Xpra command for production or live use."""
    options = command_cli_options(role, command)
    if command == "version" and display is None and uri is None and ssh_wrapper is None:
        return (str(xpra_path), *options)
    if (
        role == "server"
        and command == "info"
        and display is not None
        and uri is None
        and ssh_wrapper is None
    ):
        return (
            str(xpra_path),
            command,
            *_production_server_info_options(display, options),
        )
    if (
        role == "client"
        and command == "detach"
        and display is None
        and uri is not None
        and ssh_wrapper is not None
    ):
        return (
            str(xpra_path),
            command,
            uri,
            f"--ssh={ssh_wrapper}",
            f"--remote-xpra={server_xpra}",
            *options,
        )
    raise RuntimeError("the mirrored auxiliary Xpra command context is invalid")


def owned_xpra_program(argv: tuple[str, ...]) -> str:
    """Quote one direct remote Xpra command; the remote shell expands its home.

    The standalone Xpra runs its own Python, which must not see the account's
    module paths.
    """
    directory, _separator, name = argv[0].rpartition("/")
    if name != XPRA_NAME or xpra_directory(directory) != directory:
        raise RuntimeError("the remote command does not run the owned Xpra")
    clean = "env -u PYTHONHOME -u PYTHONPATH"
    return " ".join((clean, argv[0], shlex.join(argv[1:])))


def _gpu_mode(profile: str) -> str:
    return "yes" if production_encoding(profile) == "h264" else "auto"


def _option_names(*blocks: tuple[str, ...]) -> tuple[str, ...]:
    """Return unique long-option names in source order, without copying tables."""
    names: list[str] = []
    for option in (value for block in blocks for value in block):
        if not option.startswith("--"):
            continue
        name = option.partition("=")[0].replace("_", "-")
        if name not in names:
            names.append(name)
    return tuple(names)


def build_server_argv(
    application: tuple[str, ...],
    session_name: str,
    encoding_profile: str,
    clipboard: str,
    *,
    persistent: bool = False,
    notifications: bool = True,
    application_environment: tuple[tuple[str, str], ...] = (),
    xpra: str = XPRA_LOCATION,
    sound: dict[str, str] | None = None,
    pixels: str | None = None,
) -> tuple[str, ...]:
    """Build one production Wayland server command from the mirrored profile."""
    child = application_argv(
        application,
        notifications,
        application_environment=application_environment,
        audio=sound,
    )
    return (
        "env",
        f"XPRA_WAYLAND_GPU={_gpu_mode(encoding_profile)}",
        xpra,
        "seamless",
        *_production_server_base_options(),
        f"--session-name={session_name}",
        f"{'--start-child' if persistent else '--start-child-after-connect'}={shlex.join(child)}",
        *static_cli_options("server", "lifecycle"),
        *production_transport_options("server", encoding_profile),
        *clipboard_options(clipboard),
        *gui_options("server", notifications),
        *SERVER_SECURITY_OPTIONS,
        *(() if pixels is None else (f"--mmap={pixels}",)),
    )


SESSION_METADATA_PROBE = r"""\
import hashlib
import json
import os
import stat
import sys

NOT_FOUND = 1
MISMATCH = 2
INVALID_RUNTIME = 3
MAX_FILE_SIZE = 65536
PROC_ROOT = "/proc"

def fail(status, reason):
    if status != NOT_FOUND:
        print(f"metadata-{reason}", file=sys.stderr)
    raise SystemExit(status)

def owned_stat(path, kind):
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError:
        fail(MISMATCH, "stat-failed")
    if info.st_uid != os.getuid() or info.st_mode & 0o022:
        fail(MISMATCH, "unsafe-owner-or-mode")
    if kind == "directory" and not stat.S_ISDIR(info.st_mode):
        fail(MISMATCH, "not-directory")
    if kind == "file" and not stat.S_ISREG(info.st_mode):
        fail(MISMATCH, "not-file")
    if kind == "socket" and not stat.S_ISSOCK(info.st_mode):
        fail(MISMATCH, "not-socket")
    return info

def read_file(path):
    if owned_stat(path, "file") is None:
        return None
    try:
        with open(path, "rb") as source:
            value = source.read(MAX_FILE_SIZE + 1)
    except OSError:
        fail(MISMATCH, "read-failed")
    if len(value) > MAX_FILE_SIZE or b"\0" in value:
        fail(MISMATCH, "invalid-file-content")
    try:
        return value.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        fail(MISMATCH, "invalid-file-encoding")

def load_session(directory):
    if owned_stat(directory, "directory") is None:
        return None
    config_text = read_file(os.path.join(directory, "config"))
    command_text = read_file(os.path.join(directory, "cmdline"))
    pid_text = read_file(os.path.join(directory, "server.pid"))
    socket_info = owned_stat(os.path.join(directory, "socket"), "socket")
    if None in (config_text, command_text, pid_text, socket_info):
        return None
    try:
        pid = int(pid_text.strip())
    except ValueError:
        fail(MISMATCH, "invalid-pid")
    if pid <= 0:
        fail(MISMATCH, "invalid-pid")
    process_dir = os.path.join(PROC_ROOT, str(pid))
    try:
        process_info = os.stat(process_dir)
        with open(os.path.join(process_dir, "cmdline"), "rb") as source:
            process_command = source.read(MAX_FILE_SIZE + 1)
    except (FileNotFoundError, ProcessLookupError):
        return None
    except OSError:
        fail(MISMATCH, "process-read-failed")
    if process_info.st_uid != os.getuid() or len(process_command) > MAX_FILE_SIZE:
        fail(MISMATCH, "process-owner-or-size")
    recorded_argv = tuple(command_text.splitlines())
    try:
        process_argv = tuple(
            value.decode("utf-8", errors="strict")
            for value in process_command.rstrip(b"\0").split(b"\0")
        )
    except UnicodeDecodeError:
        fail(MISMATCH, "invalid-process-encoding")
    interpreter_prefix = (
        len(process_argv) == len(recorded_argv) + 1
        and os.path.basename(process_argv[0]).startswith("python")
        and process_argv[1:] == recorded_argv
    )
    same_process = (
        recorded_argv == process_argv
        or process_argv == (" ".join(recorded_argv),)
        or interpreter_prefix
    )
    if not same_process or len(recorded_argv) < 2:
        fail(MISMATCH, "process-arguments")
    if os.path.basename(recorded_argv[0]) != "xpra":
        fail(MISMATCH, "unexpected-program")
    if recorded_argv[1] != "seamless":
        fail(MISMATCH, "unexpected-mode-argument")
    fields = {}
    identity_fields = {"mode", "session-name", "backend"}
    for line in config_text.splitlines():
        key, separator, value = line.partition("=")
        if separator:
            key = key.strip().replace("_", "-")
            if key in fields and key in identity_fields:
                fail(MISMATCH, "duplicate-config-field")
            fields[key] = value.strip()
    if fields.get("mode") != "seamless":
        fail(MISMATCH, "unexpected-config-mode")
    return fields, recorded_argv

def sessions_root():
    runtime = os.environ.get("XDG_RUNTIME_DIR", "")
    if not runtime:
        runtime = f"/run/user/{os.getuid()}"
    if not os.path.isabs(runtime):
        fail(INVALID_RUNTIME, "relative-runtime")
    try:
        runtime_info = os.lstat(runtime)
    except FileNotFoundError:
        fail(INVALID_RUNTIME, "missing-runtime")
    except OSError:
        fail(INVALID_RUNTIME, "runtime-stat-failed")
    if not stat.S_ISDIR(runtime_info.st_mode) or runtime_info.st_uid != os.getuid():
        fail(INVALID_RUNTIME, "unsafe-runtime")
    return os.path.join(runtime, "xpra")

operation = sys.argv[1]
root = sessions_root()
if operation == "ready" and len(sys.argv) == 5:
    actual_display, session_name, expected_argv_sha256 = sys.argv[2:]
    # A QUIC session may bind any of its candidate ports.
    expected = expected_argv_sha256.split(",")
    component = actual_display
    if (
        not component.startswith("wayland-")
        or not component[8:].isdigit()
        or "/" in component
    ):
        fail(MISMATCH, "invalid-display")
    session = load_session(os.path.join(root, component))
    if session is None:
        fail(NOT_FOUND, "session-not-ready")
    fields, argv = session
    positionals = tuple(value for value in argv[2:] if not value.startswith("--"))
    if positionals:
        fail(MISMATCH, "unexpected-display-argument")
    normalized_argv = (
        "xpra",
        *argv[1:],
    )
    argv_sha256 = hashlib.sha256(
        json.dumps(
            list(normalized_argv),
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    if argv_sha256 not in expected:
        fail(MISMATCH, "arguments")
    if fields.get("session-name") != session_name:
        fail(MISMATCH, "session-name")
    if fields.get("backend") != "wayland":
        fail(MISMATCH, "backend")
    # Name the matching candidate: it fixes the port of a QUIC server.
    print(expected.index(argv_sha256))
    raise SystemExit(0)
fail(MISMATCH, "invalid-operation")
"""


def _succeeded(waiting: asyncio.Task[int]) -> bool:
    """Whether a process has ended already, and well."""
    return (
        waiting.done()
        and not waiting.cancelled()
        and waiting.exception() is None
        and waiting.result() == 0
    )


async def _terminate_local(process: asyncio.subprocess.Process | None) -> None:
    if process is None or process.returncode is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        await asyncio.wait_for(process.wait(), timeout=LOCAL_PROCESS_STOP_TIMEOUT)
    except TimeoutError:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await process.wait()


class ReportedSSHError(SSHError):
    """A runtime failure already sent to the journal and filtered terminal sink."""


class XpraSession:
    """Own one new remote Xpra session and one local attaching client."""

    def __init__(self, config: XpraConfig) -> None:
        self.config = config
        self.session_id = secrets.token_hex(16)
        self.journal = Journal(
            config.log_level, "client", self.session_id, deferred=config.persistent
        )
        executable_name = config.application[0].rsplit("/", maxsplit=1)[-1]
        safe_name = re.sub(r"[^A-Za-z0-9._-]+", "-", executable_name).strip(".-")
        self.application_name = (safe_name[:64] or "application").lower()
        self.session_name = self.application_name
        self.container: ContainerMaster | None = None
        if isinstance(config.connection, ContainerSpec):
            self.container = ContainerMaster(
                config.connection,
                connect_timeout=config.connect_timeout,
                persistent=config.persistent,
                say=self._say,
                warn=lambda message: self.journal.emit(PRIORITIES["warning"], message),
            )
            # It has every member that a session and its channels use.
            self.master = cast(OpenSSHMaster, self.container)
        else:
            self.master = OpenSSHMaster(
                SSHMasterSettings(
                    ssh_path=config.ssh_path,
                    false_path=config.false_path,
                    connect_timeout=config.connect_timeout,
                    runtime_prefix="elsewindow",
                ),
                config.connection,
            )
        self.remote: OwnedRemoteProcess | None = None
        self.persistent: PersistentSession | None = None
        self.persistent_enabled = config.persistent
        self.client: asyncio.subprocess.Process | None = None
        self.client_stdout = BoundedTail()
        self.client_stderr = BoundedTail()
        self._client_drains: tuple[asyncio.Task[None], ...] = ()
        self._wrapper: Path | None = None
        self._remote_display: str | None = None
        self._remote_logs: list[RemoteLogChannel] = []
        self.local_notifications = True
        self.remote_notifications = True
        self.client_encoding_profile = config.encoding_profile
        self.server_encoding_profile = config.encoding_profile
        self.client_opengl = False
        self.quic_host: str | None = None
        self.quic_binds: tuple[str, ...] = ()
        self.quic_ports: tuple[int, ...] = config.quic_ports
        self.quic_directory: str | None = None
        self.quic_port: int | None = None
        self.quic_local: Path | None = None
        self._quic_runtime: str | None = None
        self._quic_secret_pending = False
        self._quic_clients: frozenset[str] = frozenset()
        self._audio_relay: audio.AudioRelay | None = None
        self._audio_session: str | None = None
        self._audio_token = secrets.token_hex(16)
        self._audio_socket: str | None = None
        self._audio_environment: dict[str, str] | None = None
        self._audio_forwarded = False
        self._audio_channel: asyncio.subprocess.Process | None = None
        self._audio_service: asyncio.Task[None] | None = None
        self._pixels: SharedPixels | None = None
        self._xpra_versions: tuple[str, ...] = ()

    @property
    def quic(self) -> bool:
        """Whether the Xpra data plane uses the opt-in QUIC listener."""
        return self.config.transport == "quic"

    async def _subscribe_logs(self, session: str) -> None:
        channel = RemoteLogChannel(self.master, self.journal, session)
        self._remote_logs.append(channel)
        try:
            await channel.start()
        except (OSError, LogTransportError):
            await channel.close()
            self._remote_logs.remove(channel)
            self.journal.emit(
                PRIORITIES["warning"],
                "Remote log forwarding disabled for this connection: its private log "
                "channel is unavailable. Check remote runtime-directory permissions; "
                "no extra system package is required. Application lifetime is unchanged.",
            )

    @staticmethod
    def _require_options(output: bytes, options: tuple[str, ...], side: str) -> None:
        normalized = output.decode("utf-8", errors="replace").replace("_", "-")
        missing = [option for option in options if option not in normalized]
        if missing:
            raise SSHError(
                "xpra_incompatible",
                f"{side} Xpra does not expose the required lifecycle options",
            )

    def _local_required_options(self) -> tuple[str, ...]:
        return _option_names(
            quic.CLIENT_OPTION_NAMES
            if self.quic
            else ("--ssh=owned", "--remote-xpra=owned"),
            static_cli_options("client", "base"),
            network_profile(self.config.network_profile).client_options(),
            production_transport_options("client", self.client_encoding_profile),
            clipboard_options(self.config.clipboard),
            CLIENT_GUI_OPTIONS,
            CLIENT_SECURITY_OPTIONS,
        )

    def _remote_required_options(self) -> tuple[str, ...]:
        return _option_names(
            _production_server_base_options(),
            (
                "--session-name=owned",
                f"{'--start-child' if self.persistent_enabled else '--start-child-after-connect'}=owned",
            ),
            static_cli_options("server", "lifecycle"),
            production_transport_options("server", self.server_encoding_profile),
            clipboard_options(self.config.clipboard),
            SERVER_GUI_OPTIONS,
            SERVER_SECURITY_OPTIONS,
            quic.SERVER_OPTION_NAMES if self.quic else (),
        )

    async def _run_local(
        self, argv: list[str], timeout: float
    ) -> tuple[int, bytes, bytes]:
        """Run a local probe; its output is an answer, and only its errors are logged."""
        try:
            process = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
                env=xpra_environment(self.config.log_level),
            )
        except OSError as error:
            raise SSHError(
                "xpra_start_failed", "cannot start the local Xpra client"
            ) from error
        assert process.stdout is not None and process.stderr is not None
        output = (bytearray(), bytearray())

        async def capture(stream: asyncio.StreamReader, index: int) -> None:
            log = XpraLogStream(self.journal, stderr=bool(index), pid=process.pid)
            try:
                while chunk := await stream.read(4096):
                    output[index].extend(
                        chunk[: max(0, 128 * 1024 - len(output[index]))]
                    )
                    if index:
                        log.feed(chunk)
            finally:
                log.finish()

        drains = (
            asyncio.create_task(capture(process.stdout, 0)),
            asyncio.create_task(capture(process.stderr, 1)),
        )
        try:
            await asyncio.wait_for(process.wait(), timeout=timeout)
        except TimeoutError:
            await _terminate_local(process)
            return 124, bytes(output[0]), bytes(output[1])
        except asyncio.CancelledError:
            await _terminate_local(process)
            raise
        finally:
            await asyncio.gather(*drains)
        return process.returncode or 0, bytes(output[0]), bytes(output[1])

    async def _run_mux(
        self,
        remote_program: str,
        timeout: float | None = None,
        data: bytes | None = None,
    ) -> tuple[int, bytes, bytes]:
        if timeout is None:
            # A commit or a pull of another container can hold up this runtime.
            timeout = CAPABILITY_TIMEOUT if self.container is None else COMMAND_TIMEOUT
        await self.master.ensure_ready()
        try:
            return await self._run_argv(
                self.master.command_argv(remote_program), timeout, data
            )
        except TimeoutError:
            raise SSHError(
                "xpra_probe_timeout", "remote Xpra probe timed out"
            ) from None

    @staticmethod
    async def _run_argv(
        argv: list[str], timeout: float, data: bytes | None = None
    ) -> tuple[int, bytes, bytes]:
        process = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL
            if data is None
            else asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(data), timeout=timeout
            )
        except (TimeoutError, asyncio.CancelledError):
            await _terminate_local(process)
            raise
        return process.returncode or 0, stdout, stderr

    async def _run_mux_interactive(self, remote_program: str) -> int:
        """Give remote sudo, or the container's root, the operator's terminal."""
        await self.master.ensure_ready()
        if self.container is not None:
            argv = self.container.root_terminal_argv(remote_program)
        else:
            assert not isinstance(self.config.connection, ContainerSpec)
            argv = [
                *self.master.mux_transport_argv(),
                "-tt",
                "--",
                self.config.connection.destination,
                remote_program,
            ]
        descriptor = terminal()
        process = None
        try:
            os.set_blocking(descriptor, True)
            process = await asyncio.create_subprocess_exec(
                *argv,
                stdin=descriptor,
                stdout=descriptor,
                stderr=descriptor,
                start_new_session=True,
            )
            return await process.wait()
        finally:
            await _terminate_local(process)
            os.close(descriptor)

    async def _enable_linger(self, remote_program: str) -> None:
        if self.container is not None:
            # Its root needs no sudo. Nobody has logged in there, so the user
            # manager has to be started, too.
            assert self.container.account is not None
            uid = self.container.account.uid
            await self.container.ensure_ready()
            status: int | None = None
            with contextlib.suppress(TimeoutError):
                status, _stdout, _stderr = await self._run_argv(
                    self.container.root_argv(
                        f"/usr/bin/loginctl enable-linger {uid} && "
                        f"/usr/bin/systemctl start user@{uid}.service"
                    ),
                    CAPABILITY_TIMEOUT,
                )
            if status != 0:
                code = "persistent_linger_failed"
                raise SSHError(code, PERSISTENT_ERRORS[code])
            return
        if await self._run_mux_interactive(remote_program) != 0:
            code = "persistent_linger_failed"
            raise SSHError(code, PERSISTENT_ERRORS[code])

    def _say(self, message: str) -> None:
        """Show a change of the hosts now, whatever the log level.

        A persistent session holds its records back until its identity is known,
        which can be after a long download.
        """
        limit = PRIORITIES.get(self.config.log_level, PRIORITIES["warning"])
        shown = self.journal.deferred or limit < PRIORITIES["info"]
        if shown:
            with contextlib.suppress(OSError, ValueError):
                print(f"elsewindow: {message}", file=sys.stderr, flush=True)
        self.journal.emit(PRIORITIES["info"], message, shown=shown)

    def _account_sessions(self) -> PersistentSession:
        return PersistentSession(
            self._run_mux,
            self._enable_linger,
            self.config.poll_interval,
            log_level=self.config.log_level,
            journal=self.journal,
        )

    async def _replaced_sessions(self) -> tuple[str, ...]:
        """Name the persistent sessions that a replacement would stop."""
        return await self._account_sessions().running(self.config.server_xpra)

    async def _stop_replaced_sessions(self) -> None:
        """Stop the persistent sessions whose Xpra is about to be replaced."""
        stopped = await self._account_sessions().stop_all(self.config.server_xpra)
        if stopped:
            self._say(
                "stopped the persistent sessions that used the replaced remote "
                f"Xpra: {', '.join(stopped)}"
            )

    async def _provide_xpra(self) -> None:
        """Make both hosts run one release of the standalone Xpra."""
        provisioner = Provisioner(
            LocalHost(self.config.client_xpra_directory),
            MuxHost(
                self.config.server_xpra_directory,
                self._run_mux,
                self._run_mux_interactive,
                root=self.container is not None,
            ),
            upgrade=self.config.xpra_upgrade,
            say=self._say,
            warn=lambda message: self.journal.emit(PRIORITIES["warning"], message),
            running_sessions=self._replaced_sessions,
            stop_sessions=self._stop_replaced_sessions,
            audio=self.config.audio,
        )
        await provisioner.run()
        self._xpra_versions = provisioner.versions

    async def _check_local_capabilities(self) -> None:
        # Both start the whole Xpra, so they run at the same time.
        opengl = asyncio.create_task(self._check_local_opengl())
        try:
            help_status, stdout, stderr = await self._run_local(
                [str(self.config.xpra_path), "attach", "--help"], XPRA_START_TIMEOUT
            )
            opengl_error = await opengl
        finally:
            opengl.cancel()
            await asyncio.gather(opengl, return_exceptions=True)
        if help_status != 0:
            raise SSHError("xpra_incompatible", "local Xpra capability probe failed")
        self._require_options(stdout + stderr, self._local_required_options(), "local")
        if (
            opengl_error is not None
            and production_encoding(self.client_encoding_profile) == "h264"
        ):
            self._disable_video("local", opengl_error)

    async def _check_local_opengl(self) -> str | None:
        """Run the public Xpra OpenGL check and return why it failed.

        RGB windows also need a real GPU and the native backend: software OpenGL
        costs more than painting without it. They can do without, so they wait less.
        """
        video = production_encoding(self.client_encoding_profile) == "h264"
        try:
            status, stdout, _stderr = await self._run_local(
                [str(self.config.xpra_path), "opengl"],
                OPENGL_CAPABILITY_TIMEOUT if video else RGB_OPENGL_TIMEOUT,
            )
        except SSHError as error:
            if error.code not in {"xpra_probe_timeout", "xpra_start_failed"}:
                raise
            status, stdout = 1, b""
        properties = {}
        for line in stdout.decode("utf-8", errors="replace").splitlines():
            key, separator, value = line.partition("=")
            if separator:
                properties[key.strip()] = value.strip()
        if (
            status == 0
            and properties.get("success", "").lower() == "true"
            and properties.get("safe", "").lower() == "true"
        ):
            self.client_opengl = (
                properties.get("enable", "true").lower() == "true"
                and properties.get("module", "native") == "native"
            )
            return None
        reason = "the public Xpra OpenGL check failed"
        diagnostic = properties.get("error") or properties.get("message", "")
        diagnostic = " ".join(
            "".join(
                character if character.isprintable() else " "
                for character in diagnostic
            ).split()
        )[:256]
        return f"{reason}: {diagnostic}" if diagnostic else reason

    def _disable_video(self, side: str, reason: str, *, fixable: bool = True) -> None:
        self.client_encoding_profile = DEFAULT_ENCODING_PROFILE
        if side == "remote":
            self.server_encoding_profile = DEFAULT_ENCODING_PROFILE
        advice = (
            f" On the {side} host, check GPU access "
            "and install libva-drm2 and the appropriate VA-API driver "
            "(mesa-va-drivers for supported AMD GPUs or intel-media-va-driver for "
            "supported Intel GPUs on Debian/Ubuntu)."
            if fixable
            else ""
        )
        self.journal.emit(
            PRIORITIES["warning"],
            f"H.264 acceleration disabled for this connection: {reason}; using the "
            f"{DEFAULT_ENCODING_PROFILE} profile.{advice}",
        )

    async def _check_desktop_prerequisites(self, side: str) -> None:
        argv = probe_argv(side)
        try:
            if side == "client":
                status, output, _stderr = await self._run_local(
                    list(argv), CAPABILITY_TIMEOUT
                )
            else:
                status, output, _stderr = await self._run_mux(shlex.join(argv))
            result = probe_result(status, output)
        except (OSError, ValueError):
            result = {"notifications": False, "render": False, "video": True}
        except SSHError as error:
            if error.code not in {"xpra_probe_timeout", "xpra_start_failed"}:
                raise
            result = {"notifications": False, "render": False, "video": True}
        label = "local" if side == "client" else "remote"
        if side == "client":
            self.local_notifications = result["notifications"]
        else:
            self.remote_notifications = result["notifications"]
        if not result["notifications"]:
            advice = (
                " A running desktop notification service is also required; "
                "if your desktop does not provide one, install and start dunst."
                if side == "client"
                else ""
            )
            self.journal.emit(
                PRIORITIES["warning"],
                f"Notification delivery disabled for this connection: the {label} "
                f"notification prerequisites are unavailable. On Debian/Ubuntu, install "
                f"on the {label} host: {NOTIFICATION_PACKAGES}.{advice} "
                "The application will continue without notification delivery.",
            )
        if (
            not (result["render"] and result["video"])
            and production_encoding(
                self.client_encoding_profile
                if side == "client"
                else self.server_encoding_profile
            )
            == "h264"
        ):
            if result["video"]:
                self._disable_video(
                    label, f"no accessible DRM render device on the {label} host"
                )
            else:
                self._disable_video(
                    label,
                    f"the Xpra build for the {label} host's architecture has no "
                    "hardware video",
                    fixable=False,
                )

    async def _check_remote_capabilities(self) -> None:
        status, stdout, stderr = await self._run_mux(
            shlex.join(
                remote_argv(
                    (self.config.server_xpra, "seamless", "--help"),
                    self.config.log_level,
                    self.session_id,
                    probe=True,
                )
            ),
            XPRA_START_TIMEOUT,
        )
        if status == XPRA_MISSING:
            raise SSHError(
                "xpra_missing",
                f"Xpra disappeared from {self.config.server_xpra} of the remote "
                "account; start the session again to install it",
            )
        if status != 0:
            detail = self._diagnostic(stderr.decode("utf-8", errors="replace"))
            raise SSHError(
                "xpra_incompatible",
                "remote Xpra capability probe failed"
                + (f": {detail}" if detail else ""),
            )
        self._require_options(
            stdout + stderr, self._remote_required_options(), "remote"
        )

    def server_argv(self) -> tuple[str, ...]:
        """Return the exact foreground remote Xpra server argv."""
        return build_server_argv(
            self.config.application,
            self.session_name,
            self.server_encoding_profile,
            self.config.clipboard,
            persistent=self.persistent_enabled,
            notifications=self.remote_notifications,
            application_environment=self.config.application_environment,
            xpra=self.config.server_xpra,
            sound=self._audio_environment,
            pixels=self._pixels_link(),
        )

    def _pixels_link(self) -> str | None:
        """Return where a container's server looks for the area of its client.

        It is there also for a client without an area, because a later one of a
        persistent server may have one.
        """
        if self.container is None:
            return None
        return f"{self.container.xdg_runtime_dir}/elsewindow-pixels-{self.session_id}"

    async def _open_shared_memory(self) -> None:
        """Give a container's pixels a shared area; without one they take the pipe."""
        link = self._pixels_link()
        if link is None or not self.config.shared_memory:
            return
        assert self.container is not None
        self._pixels = SharedPixels(self.container, link, private_runtime())
        try:
            if (reason := release_reason(self._xpra_versions)) is not None:
                raise SharedMemoryError(reason)
            await self._pixels.open()
        except SharedMemoryError as error:
            self.journal.emit(
                PRIORITIES["warning"],
                f"Shared memory is not available: {error}. The session continues "
                "without it and needs more CPU time; --no-shared-memory avoids the "
                "attempt.",
            )
            await self._close_shared_memory()
        else:
            self.journal.emit(
                PRIORITIES["info"], "the pixels of the container use shared memory"
            )

    async def _close_shared_memory(self) -> None:
        pixels, self._pixels = self._pixels, None
        if pixels is not None and (warning := await pixels.close()) is not None:
            self.journal.emit(PRIORITIES["warning"], warning)

    def _capture_remote_display(self) -> None:
        """Capture the selected display published by Xpra."""
        if self._remote_display is not None:
            return
        remote = self.remote
        if remote is None:
            return
        raw = getattr(remote, "stdout_head", b"") or remote.stdout_tail.data
        for line in raw.decode("utf-8", errors="replace").splitlines():
            candidate = line.strip()
            if DISPLAY_PATTERN.fullmatch(candidate):
                self._remote_display = candidate
                return

    def _uri(self) -> str:
        """Return the owned session URI after its actual display is known."""
        display = self._remote_display
        if display is None:
            raise RuntimeError("remote Xpra display is not initialized")
        return f"{self.config.authority_uri}/{display}"

    def readiness_probe(self) -> str:
        """Return the non-connecting remote session-readiness probe."""
        display = self._remote_display
        if display is None:
            raise RuntimeError("remote Xpra display is not initialized")
        server = self.server_argv()
        candidates = [server]
        if self.quic and self.quic_directory is not None:
            # The remote relay binds the first free candidate port.
            candidates = [
                (
                    *server,
                    *quic.server_options(self.quic_binds, port, self.quic_directory),
                )
                for port in self.quic_ports
            ]
        argv_sha256 = ",".join(
            hashlib.sha256(
                json.dumps(
                    ["xpra", *candidate[3:]],
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
            for candidate in candidates
        )
        if self.persistent is not None:
            argv_sha256 = self.persistent.record["argv_sha256"]
        return shlex.join(
            (
                "python3",
                "-c",
                SESSION_METADATA_PROBE,
                "ready",
                display,
                self.session_name,
                argv_sha256,
            )
        )

    def attach_argv(self) -> list[str]:
        """Return the exact mirrored production attach profile."""
        transport: tuple[str, ...] = ()
        if not self.quic:
            if self._wrapper is None:
                raise RuntimeError("SSH wrapper is not initialized")
            target: tuple[str, ...] = (
                self._uri(),
                f"--ssh={self._wrapper}",
                # The remote shell expands the location in its own account.
                f"--remote-xpra={self.config.server_xpra}",
            )
        else:
            if (
                self.quic_host is None
                or self.quic_port is None
                or self.quic_local is None
            ):
                raise RuntimeError("the QUIC listener is not initialized")
            target = (quic.uri(self.quic_host, self.quic_port),)
            # After the base profile, so its keepalive overrides --minimal.
            transport = quic.client_options(
                self.quic_local / quic.CERTIFICATE_NAME,
                self.quic_local / quic.SECRET_NAME,
            )
        return [
            str(self.config.xpra_path),
            "attach",
            *target,
            *static_cli_options("client", "base"),
            *network_profile(self.config.network_profile).client_options(),
            *production_transport_options(
                "client", self.client_encoding_profile, opengl=self.client_opengl
            ),
            *clipboard_options(self.config.clipboard),
            *gui_options(
                "client", self.local_notifications and self.remote_notifications
            ),
            *CLIENT_SECURITY_OPTIONS,
            *(() if self._pixels is None else (f"--mmap={self._pixels.client_path}",)),
            *transport,
        ]

    async def _wait_ready(self) -> None:
        deadline = asyncio.get_running_loop().time() + self.config.ready_timeout
        while (left := deadline - asyncio.get_running_loop().time()) > 0:
            remote = self.remote
            if self.persistent is not None:
                running = await self.persistent.refresh()
                self._remote_display = self.persistent.record["display"]
            else:
                running = remote is not None and remote.returncode is None
            if not running:
                outcome = None
                if self.persistent is not None:
                    outcome = self.persistent.outcome
                elif self.quic and remote is not None:
                    outcome = {
                        quic.PORTS_EXHAUSTED: "quic_ports_exhausted",
                        quic.SOCKET_CREATION_ERROR: "quic_listener_failed",
                    }.get(remote.returncode or 0)
                if outcome == "quic_ports_exhausted":
                    raise SSHError(outcome, self._exhausted_message())
                if outcome == "quic_listener_failed":
                    raise self._listener_failed()
                diagnostic = self._remote_diagnostic()
                message = "remote Xpra exited before becoming ready"
                if diagnostic:
                    message = f"{message}: {diagnostic}"
                raise SSHError(
                    "xpra_start_failed",
                    message,
                )
            self._capture_remote_display()
            if self._remote_display is None:
                await asyncio.sleep(self.config.poll_interval)
                continue
            try:
                # A busy host may answer late; only the whole wait has a limit.
                status, stdout, stderr = await self._run_mux(
                    self.readiness_probe(), left
                )
            except SSHError as error:
                if error.code != "xpra_probe_timeout":
                    raise
                break
            if status == 0:
                if self.quic and self.persistent is None:
                    # The server's own verified argv names its listener port.
                    try:
                        self.quic_port = self.quic_ports[int(stdout)]
                    except (ValueError, IndexError):
                        raise SSHError(
                            "xpra_identity_mismatch",
                            "remote Xpra readiness named no QUIC candidate",
                        ) from None
                return
            if status != 1:
                detail = self._diagnostic(stderr.decode("utf-8", errors="replace"))
                message = "remote Xpra session metadata does not match the owned server"
                if detail:
                    message = f"{message}: {detail}"
                raise SSHError(
                    "xpra_identity_mismatch",
                    message,
                )
            await asyncio.sleep(self.config.poll_interval)
        raise SSHError(
            "xpra_ready_timeout", "remote Xpra did not become ready before the deadline"
        )

    async def _drain_client(
        self,
        stream: asyncio.StreamReader,
        destination: BoundedTail,
    ) -> None:
        log = XpraLogStream(
            self.journal,
            stderr=destination is self.client_stderr,
            pid=self.client.pid if self.client is not None else 0,
        )
        try:
            while chunk := await stream.read(4096):
                destination.append(chunk)
                log.feed(chunk)
        finally:
            log.finish()

    async def _start_client(self) -> None:
        try:
            self.client = await asyncio.create_subprocess_exec(
                *self.attach_argv(),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
                env=xpra_environment(self.config.log_level),
            )
        except OSError as error:
            raise SSHError(
                "xpra_start_failed", "cannot attach the local Xpra client"
            ) from error
        assert self.client.stdout is not None and self.client.stderr is not None
        self._client_drains = (
            asyncio.create_task(
                self._drain_client(
                    self.client.stdout,
                    self.client_stdout,
                )
            ),
            asyncio.create_task(
                self._drain_client(
                    self.client.stderr,
                    self.client_stderr,
                )
            ),
        )

    async def _finish_client_drains(self) -> None:
        if not self._client_drains:
            return
        drains, self._client_drains = self._client_drains, ()
        await asyncio.gather(*drains, return_exceptions=True)

    def _diagnostic(self, raw: str) -> str:
        """Bound one diagnostic line and remove owned private local paths."""
        for path in (
            self._wrapper,
            self.master.control_path,
            self.master.runtime_dir,
            self.quic_local,
            self.quic_directory,
        ):
            if path is not None:
                raw = raw.replace(str(path), "<private-path>")

        selected: list[str] = []
        for raw_line in raw.splitlines():
            line = ANSI_ESCAPE.sub("", raw_line)
            line = "".join(character for character in line if character.isprintable())
            line = " ".join(line.split())
            lowered = line.lower()
            if line and any(marker in lowered for marker in CLIENT_DIAGNOSTIC_MARKERS):
                selected.append(line)
        diagnostic = " | ".join(selected[-CLIENT_DIAGNOSTIC_LINES:])
        return diagnostic[-CLIENT_DIAGNOSTIC_CHARACTERS:]

    def _client_diagnostic(self) -> str:
        raw = self.client_stderr.text() or self.client_stdout.text()
        return self._diagnostic(raw)

    def _remote_diagnostic(self) -> str:
        remote = self.remote
        if remote is None:
            return ""
        stderr = getattr(remote, "stderr_tail", None)
        stdout = getattr(remote, "stdout_tail", None)
        raw = stderr.text() if stderr is not None else ""
        if not raw and stdout is not None:
            raw = stdout.text()
        return self._diagnostic(raw)

    def _quic_command(self, *arguments: str) -> str:
        return shlex.join(
            (
                "python3",
                "-c",
                REMOTE_LOADER,
                remote_source(
                    "from elsewindow.quic import main\n"
                    "raise SystemExit(main(sys.argv[2:]))"
                ),
                *arguments,
            )
        )

    async def _quic_call(
        self, *arguments: str, data: bytes | None = None
    ) -> dict[str, Any]:
        status, stdout, _stderr = await self._run_mux(
            self._quic_command(*arguments), data=data
        )
        try:
            result = json.loads(stdout)
            if status or not isinstance(result, dict) or "error" in result:
                raise ValueError("failed QUIC operation")
        except (ValueError, UnicodeDecodeError):
            raise SSHError(
                "quic_operation_failed", "a remote QUIC operation failed"
            ) from None
        return result

    async def _start_persistent(
        self, persistent: PersistentSession, features: dict[str, Any]
    ) -> None:
        """Create or resume the service, and offer it the local sound server."""

        async def start(*, existing: bool = False) -> bool:
            return await persistent.start(
                self.config.application,
                self.server_argv(),
                requested_server=build_server_argv(
                    self.config.application,
                    self.session_name,
                    self.config.encoding_profile,
                    self.config.clipboard,
                    persistent=True,
                    application_environment=self.config.application_environment,
                    xpra=self.config.server_xpra,
                    pixels=self._pixels_link(),
                ),
                server_features=features,
                quic_listener=None
                if not self.quic
                else {
                    "ports": list(self.config.quic_ports),
                    "binds": list(self.quic_binds),
                },
                audio=self.config.audio,
                existing=existing,
            )

        # A new application needs the sound socket at its start. That of a running one
        # may serve another client, so it changes hands only once this one is accepted.
        resumed = self.config.audio and await start(existing=True)
        await self._open_audio(self.session_id)
        if not resumed:
            await start()

    def _find_local_audio(self) -> None:
        """Require a local sound server before SSH asks for anything."""
        try:
            server, ignored = audio.local_server(os.environ)
        except ValueError as error:
            raise SSHError("audio_unavailable", str(error)) from error
        if ignored:
            self.journal.emit(
                PRIORITIES["warning"],
                "PULSE_SERVER does not name a Unix socket and is ignored; --audio uses "
                "the sound server of this desktop session.",
            )
        if self.config.audio_by_alias:
            self.journal.emit(
                PRIORITIES["warning"],
                "ELSEWINDOW_AUDIO gives this remote account the local sound server, "
                "including the microphone; --no-audio prevents that.",
            )
        self._audio_relay = audio.AudioRelay(server)

    def _audio_command(self, action: str, *arguments: str) -> str:
        assert self._audio_session is not None
        return shlex.join(
            (
                "python3",
                "-c",
                REMOTE_LOADER,
                remote_source(
                    "from elsewindow.audio import main\n"
                    "raise SystemExit(main(sys.argv[2:]))"
                ),
                action,
                self._audio_session,
                *arguments,
            )
        )

    async def _audio_call(self, action: str, *arguments: str) -> dict[str, Any]:
        try:
            status, stdout, _stderr = await self._run_mux(
                self._audio_command(action, *arguments)
            )
            result = json.loads(stdout)
            if status or not isinstance(result, dict) or "error" in result:
                raise ValueError("failed audio operation")
        except (SSHError, ValueError, UnicodeDecodeError) as error:
            if isinstance(error, SSHError) and error.code != "xpra_probe_timeout":
                raise
            raise SSHError(
                "audio_failed",
                "the remote host cannot prepare the sound socket; check the account's "
                "runtime directory (XDG_RUNTIME_DIR)",
            ) from None
        return result

    async def _audio_control(self, operation: str) -> int:
        """Ask the running master for the forwarding, or for its end."""
        relay = self._audio_relay
        assert relay is not None and relay.path is not None
        assert self._audio_socket is not None
        assert not isinstance(self.config.connection, ContainerSpec)
        try:
            argv = audio.control_argv(
                self.master.mux_transport_argv(),
                self.config.connection.destination,
                operation,
                self._audio_socket,
                relay.path,
            )
        except ValueError as error:
            raise SSHError("audio_failed", str(error)) from error
        try:
            status, _stdout, _stderr = await self._run_argv(argv, CAPABILITY_TIMEOUT)
        except TimeoutError:
            raise SSHError(
                "audio_failed", "SSH did not answer the request for the sound socket"
            ) from None
        return status

    async def _require_sound(self, relay: audio.AudioRelay) -> None:
        """The connection of the remote check must have come to the sound server."""
        try:
            await asyncio.wait_for(relay.reached.wait(), audio.CONNECT_TIMEOUT)
        except TimeoutError:
            raise SSHError(
                "audio_failed", "the sound socket does not reach the local sound server"
            ) from None

    async def _open_audio(self, session: str) -> None:
        """Offer the local sound server to the application before it starts."""
        relay = self._audio_relay
        if relay is None:
            return
        assert self.master.runtime_dir is not None
        await relay.start(self.master.runtime_dir)
        self._audio_session = session
        if self.container is not None:
            await self._serve_container_audio(relay)
            return
        place = (await self._audio_call("prepare", self._audio_token)).get("directory")
        self._use_audio_directory(place)
        self._audio_forwarded = True
        status = await self._audio_control("forward")
        # ssh can report success without a socket, so only the remote host decides.
        if status or (await self._audio_call("check")).get("listening") is not True:
            raise SSHError(
                "audio_failed",
                "SSH did not forward the sound socket; the remote sshd must allow "
                "remote forwarding in both AllowStreamLocalForwarding and "
                "AllowTcpForwarding, without DisableForwarding",
            )
        await self._require_sound(relay)
        self.journal.emit(PRIORITIES["info"], "sound is forwarded through SSH")

    def _use_audio_directory(self, place: Any) -> None:
        if not isinstance(place, str) or not place.startswith("/"):
            raise SSHError("audio_failed", "invalid remote audio directory")
        self._audio_environment = audio.environment(Path(place))
        self._audio_socket = f"{place}/{audio.SOCKET_NAME}"

    async def _serve_container_audio(self, relay: audio.AudioRelay) -> None:
        """Carry the container's sound socket through one more exec channel."""
        await self.master.ensure_ready()
        process = await asyncio.create_subprocess_exec(
            *self.master.command_argv(self._audio_command("serve", self._audio_token)),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )
        self._audio_channel = process
        assert process.stdin is not None and process.stdout is not None
        try:
            line = await asyncio.wait_for(process.stdout.readline(), CAPABILITY_TIMEOUT)
            self._use_audio_directory(json.loads(line)["directory"])
        except (TimeoutError, ValueError, KeyError, TypeError):
            raise SSHError(
                "audio_failed", "the container cannot prepare the sound socket"
            ) from None
        path = relay.path
        assert path is not None
        channel = audio.Multiplexer(
            process.stdout, process.stdin, lambda: audio.connect_streams(path)
        )
        self._audio_service = asyncio.create_task(self._watch_audio(channel))
        if (await self._audio_call("check")).get("listening") is not True:
            raise SSHError(
                "audio_failed", "the container's sound socket does not answer"
            )
        await self._require_sound(relay)
        self.journal.emit(PRIORITIES["info"], "sound is forwarded from the container")

    async def _watch_audio(self, channel: audio.Multiplexer) -> None:
        """Sound never owns the application's lifetime, but its loss is reported."""
        with contextlib.suppress(ValueError):
            await channel.run()
        # A refused helper has to end, too: its socket would keep applications waiting.
        await self._end_audio_helper()
        master = self.master.process
        if master is not None:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(master.wait(), CONTAINER_LOSS_GRACE)
                return  # the whole container stopped, which the session reports
        self.journal.emit(
            PRIORITIES["warning"],
            "The sound channel of the container ended; the application continues "
            "without sound.",
        )

    async def _close_audio_channel(self) -> None:
        if self._audio_service is not None:
            self._audio_service.cancel()
            await asyncio.gather(self._audio_service, return_exceptions=True)
        await self._end_audio_helper()

    async def _end_audio_helper(self) -> None:
        process = self._audio_channel
        if process is not None:
            if process.stdin is not None:
                process.stdin.close()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(process.wait(), LOCAL_PROCESS_STOP_TIMEOUT)
            await _terminate_local(process)

    async def _close_audio(self) -> None:
        """Withdraw the forwarding and this connection's own remote files."""
        relay = self._audio_relay
        if relay is None:
            return
        try:
            if self._audio_session is not None and not self._master_lost():
                if self._audio_forwarded:
                    await self._audio_control("cancel")
                # A persistent application keeps its settings for the next attach;
                # its service removes them when it ends.
                keep = self.persistent is not None and bool(
                    self.persistent.record.get("audio")
                )
                await self._audio_call(
                    "release" if keep else "discard", self._audio_token
                )
        except (OSError, SSHError):
            self.journal.emit(
                PRIORITIES["warning"],
                "The remote sound socket could not be removed now. It is unusable "
                "without this connection, and the next one replaces it.",
            )
        finally:
            await self._close_audio_channel()
            await relay.close()

    async def _resolve_quic_host(self) -> str:
        """Use --quic-host, or the host name OpenSSH itself connects to."""
        if self.config.quic_host is not None:
            return self.config.quic_host
        connection = self.config.connection
        assert not isinstance(connection, ContainerSpec)
        required = (
            "set --quic-host to an address of the remote host that the client "
            "can reach over UDP"
        )
        process = None
        try:
            # -G only prints the resolved configuration; it never connects.
            # OpenSSH configuration applies to direct hosts too.
            process = await asyncio.create_subprocess_exec(
                str(self.config.ssh_path),
                "-G",
                *connection.ssh_options,
                "--",
                connection.destination,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True,
            )
            stdout, _stderr = await asyncio.wait_for(
                process.communicate(), timeout=SSH_CONFIGURATION_TIMEOUT
            )
        except (OSError, TimeoutError):
            await _terminate_local(process)
            raise SSHError(
                "quic_host_required",
                f"cannot read the OpenSSH configuration of this host; {required}",
            ) from None
        output = stdout.decode("utf-8", errors="replace")
        if process.returncode != 0:
            raise SSHError(
                "quic_host_required",
                f"cannot read the OpenSSH configuration of this host; {required}",
            )
        host = quic.connect_host(output)
        if host is None:
            raise SSHError(
                "quic_host_required",
                "OpenSSH reaches this host through ProxyJump or ProxyCommand, "
                f"which QUIC cannot follow; {required}",
            )
        try:
            if "%" in host:
                raise SSHError("invalid_connection", "scoped address")
            return validate_ssh_host(host)
        except SSHError:
            raise SSHError(
                "quic_host_required",
                "the OpenSSH HostName is not a plain host name or unscoped "
                f"address; {required}",
            ) from None

    async def _check_remote_quic(self) -> None:
        facts = await self._quic_call("facts", json.dumps(list(self.config.quic_binds)))
        runtime, busy, unusable = (
            facts.get("runtime"),
            facts.get("busy"),
            facts.get("unusable"),
        )
        if (
            not isinstance(runtime, str)
            or not runtime.startswith("/")
            or not isinstance(busy, list)
            or any(type(port) is not int for port in busy)
            or not isinstance(unusable, list)
            or any(not isinstance(address, str) for address in unusable)
            or any(type(facts.get(name)) is not bool for name in ("ipv6", "bindv6only"))
        ):
            raise SSHError("quic_operation_failed", "invalid remote QUIC host facts")
        if facts.get("openssl") is not True:
            raise SSHError(
                "quic_unavailable",
                "the remote host cannot create a QUIC certificate: it needs OpenSSL "
                f"3.4 or newer at {quic.OPENSSL}; on Debian/Ubuntu install "
                f"{QUIC_PACKAGES} there, or use --transport=ssh",
            )
        self._quic_runtime = runtime
        if unusable:
            raise SSHError(
                "quic_bind_unavailable",
                "the remote host cannot listen on "
                f"{', '.join(unusable)}; choose its own addresses with --quic-bind",
            )
        conflict = quic.bind_conflict(self.config.quic_binds, facts["bindv6only"])
        if conflict is not None:
            raise SSHError(
                "quic_bind_unavailable",
                f"--quic-bind addresses {conflict} cannot share one UDP port on "
                "the remote host; a wildcard address already covers the other",
            )
        self.quic_binds = quic.bind_plan(
            self.config.quic_binds, facts["ipv6"], facts["bindv6only"]
        )
        if not self.config.quic_binds and not facts["ipv6"]:
            self.journal.emit(
                PRIORITIES["info"],
                "IPv6 is unavailable on the remote host; QUIC listens on IPv4 only",
            )
        if self.persistent is None:
            # A persistent service may already hold one of these ports itself;
            # a new service skips busy ports when it creates its listener.
            self.quic_ports = tuple(
                port for port in self.config.quic_ports if port not in set(busy)
            )
            if not self.quic_ports:
                raise SSHError("quic_ports_exhausted", self._exhausted_message())

    def _exhausted_message(self) -> str:
        return (
            "every remote UDP port in "
            f"{quic.format_ports(self.config.quic_ports)} is in use; "
            "choose free ports with --quic-ports or use --transport=ssh"
        )

    def _listener_failed(self) -> SSHError:
        diagnostic = self._remote_diagnostic()
        message = "the remote Xpra server could not create its QUIC listener"
        return SSHError(
            "quic_listener_failed",
            f"{message}: {diagnostic}" if diagnostic else message,
        )

    async def _attached_clients(self, timeout: float | None = None) -> frozenset[str]:
        """Return the random session IDs of the clients attached to the server."""
        display = self._remote_display
        if display is None:
            raise RuntimeError("remote Xpra display is not initialized")
        status, stdout, _stderr = await self._run_mux(
            owned_xpra_program(
                build_xpra_command_argv(
                    "server", "info", self.config.server_xpra, display=display
                )
            ),
            timeout or self.config.probe_timeout,
        )
        text = stdout.decode("utf-8", errors="replace")
        if status != 0 or CLIENT_COUNT.search(text) is None:
            raise SSHError(
                "quic_operation_failed", "cannot read the remote Xpra clients"
            )
        return frozenset(CLIENT_SESSION.findall(text))

    def _resume_notices(self, listener: dict[str, Any]) -> None:
        """Say when a resumed service keeps settings this invocation differs from."""
        binds, port = tuple(listener["binds"]), listener["port"]
        if self.quic and self.config.quic_binds and self.config.quic_binds != binds:
            self.journal.emit(
                PRIORITIES["warning"],
                "The resumed session keeps its QUIC listener on "
                f"{', '.join(binds)}; --quic-bind applies only to new sessions.",
            )
        if self.quic and port not in self.config.quic_ports:
            self.journal.emit(
                PRIORITIES["warning"],
                f"The resumed session keeps its QUIC listener on UDP port {port}, "
                "outside --quic-ports; --quic-ports applies only to new sessions.",
            )
        if not self.quic:
            self.journal.emit(
                PRIORITIES["warning"],
                f"The resumed session keeps its QUIC listener on UDP port {port} "
                "until the application exits, although this attach uses SSH.",
            )

    async def _prepare_quic_attach(self) -> None:
        """Verify the listener, pin its certificate, and stage a one-time secret."""
        display = self._remote_display
        if display is None:
            raise RuntimeError("remote Xpra display is not initialized")
        expected_port: int | None = None
        expected_certificate: str | None = None
        if self.persistent is not None:
            listener = self.persistent.record.get("quic")
            if self.persistent.record.get("transport") != "quic" or not listener:
                raise SSHError(
                    "quic_transport_mismatch",
                    "the existing persistent session was started with "
                    "--transport=ssh and has no QUIC listener; resume it with "
                    "--transport=ssh or exit the application first",
                )
            self._resume_notices(listener)
            self.quic_directory = listener["directory"]
            self.quic_binds = tuple(listener["binds"])
            expected_port = listener["port"]
            expected_certificate = listener["cert_sha256"]
        if self.quic_directory is None:
            raise RuntimeError("the QUIC listener is not initialized")
        port = expected_port if self.persistent is not None else self.quic_port
        if port is None:
            raise SSHError(
                "quic_listener_mismatch", "the remote Xpra server has no QUIC port"
            )
        reply = await self._quic_call("inspect", self.quic_directory, str(port))
        udp, certificate = reply.get("udp", ()), reply.get("certificate")
        try:
            bound = sorted((str(address), int(number)) for address, number in udp)
            fingerprint = quic.certificate_sha256(str(certificate))
        except (TypeError, ValueError):
            raise SSHError(
                "quic_operation_failed", "invalid remote QUIC listener report"
            ) from None
        # The kernel names this account's sockets on the port; the hardened
        # server's own descriptors are not readable. Its verified argv binds
        # no TCP port.
        if bound != sorted((address, port) for address in self.quic_binds):
            raise SSHError(
                "quic_listener_mismatch",
                "the remote UDP sockets differ from the QUIC listener's "
                f"addresses {', '.join(self.quic_binds)} on port {port}",
            )
        if expected_certificate not in {None, fingerprint}:
            raise SSHError(
                "quic_certificate_mismatch",
                "the remote QUIC certificate differs from the one recorded for "
                "this persistent session",
            )
        self.quic_port = port
        self.quic_local = Path(
            tempfile.mkdtemp(prefix="elsewindow-quic-", dir=private_runtime())
        )
        token = secrets.token_hex(quic.SECRET_BYTES).encode("ascii")
        for name, content in (
            (quic.CERTIFICATE_NAME, str(certificate).encode("ascii")),
            (quic.SECRET_NAME, token),
        ):
            descriptor = os.open(
                self.quic_local / name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
            )
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(content)
        # It starts the whole Xpra, and nothing repeats this first question.
        self._quic_clients = await self._attached_clients(XPRA_START_TIMEOUT)
        self._quic_secret_pending = True
        await self._quic_call("secret-write", self.quic_directory, data=token)

    async def _discard_quic_secret(self) -> None:
        token = None
        if self.quic_local is not None:
            path = self.quic_local / quic.SECRET_NAME
            with contextlib.suppress(FileNotFoundError):
                token = path.read_bytes()
            path.unlink(missing_ok=True)
        if not self._quic_secret_pending or self.quic_directory is None:
            return
        self._quic_secret_pending = False
        try:
            # Remove only this attach's own pending secret.
            await self._quic_call("secret-remove", self.quic_directory, data=token)
        except (OSError, SSHError):
            self.journal.emit(
                PRIORITIES["warning"],
                "The one-time QUIC credential could not be removed now; the "
                "remote session removes it within two minutes.",
            )

    def _master_lost(self) -> bool:
        process = self.master.process
        return process is not None and process.returncode is not None

    async def _server_ended(self) -> bool:
        """Whether the remote server ended, in either lifetime mode."""
        if self.persistent is not None:
            try:
                return not await self.persistent.refresh()
            except SSHError:
                return False
        return self.remote is not None and self.remote.returncode is not None

    def _ended_normally(self) -> bool:
        """Whether an ended remote server reported no failure of its own."""
        if self.persistent is not None:
            return self.persistent.outcome is None
        return self.remote is not None and self.remote.returncode == 0

    async def _confirm_quic_attach(self) -> None:
        """Consume the one-time secret as soon as the server counts the client."""
        client = self.client
        assert client is not None
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.config.ready_timeout
        failure: SSHError | None = None
        try:
            while loop.time() < deadline and client.returncode is None:
                if self._master_lost():
                    raise SSHError("connection_lost", "SSH master was lost")
                if await self._server_ended():
                    # An application that exits at once ends the server before
                    # a poll sees the client. An ordinary server starts the
                    # application only for an attached client, so its status 0
                    # proves the attach. The client may still miss the
                    # disconnect, because an ended server does not resend a
                    # lost UDP packet: it then reports a lost connection, or
                    # still waits. A lost master also ends the server and
                    # stays an error.
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(
                            client.wait(), timeout=LOCAL_PROCESS_STOP_TIMEOUT
                        )
                    if self._master_lost():
                        raise SSHError("connection_lost", "SSH master was lost")
                    if client.returncode == 0 or (
                        client.returncode in {None, quic.CLIENT_CONNECTION_LOST}
                        and self._ended_normally()
                    ):
                        if self.persistent is not None and client.returncode != 0:
                            # Its application may also have ended unseen.
                            self.journal.emit(
                                PRIORITIES["warning"],
                                "The persistent session ended before this QUIC "
                                "attach was confirmed.",
                            )
                        return
                    diagnostic = self._remote_diagnostic()
                    state = (
                        "is still running"
                        if client.returncode is None
                        else f"exited with status {client.returncode}"
                    )
                    message = (
                        "remote Xpra exited before the QUIC client attached; "
                        f"the local client {state}"
                    )
                    raise SSHError(
                        "xpra_server_exited",
                        f"{message}: {diagnostic}" if diagnostic else message,
                    )
                try:
                    # A new client may replace a stale one: compare identities.
                    if await self._attached_clients() - self._quic_clients:
                        return
                    failure = None
                except SSHError as error:
                    # A busy server may answer one query late; keep waiting.
                    if error.code not in {
                        "quic_operation_failed",
                        "xpra_probe_timeout",
                    }:
                        raise
                    failure = error
                await asyncio.sleep(self.config.poll_interval)
        finally:
            await self._discard_quic_secret()
        if self._master_lost():
            raise SSHError("connection_lost", "SSH master was lost")
        status = client.returncode
        if status == 0:
            return
        if status is None and failure is not None:
            raise failure
        code = quic.CLIENT_FAILURES.get(status) if status is not None else None
        if status is None or code == "quic_unreachable":
            code = "quic_unreachable"
            message = (
                f"cannot reach {self.quic_host} UDP port {self.quic_port} over QUIC; "
                "allow that UDP port through firewalls and NAT between the hosts, "
                "or use --transport=ssh"
            )
        elif code == "quic_certificate_rejected":
            message = (
                "the QUIC client rejected the server certificate; only the "
                "certificate pinned over SSH is accepted"
            )
        elif code == "quic_authentication_failed":
            message = "the QUIC server rejected the one-time session credential"
        else:
            code = "xpra_client_failed"
            message = f"local Xpra client exited with status {status}"
        await self._finish_client_drains()
        diagnostic = self._client_diagnostic()
        raise SSHError(code, f"{message}: {diagnostic}" if diagnostic else message)

    async def _close_quic(self) -> None:
        await self._discard_quic_secret()
        if self.quic_local is not None:
            shutil.rmtree(self.quic_local, ignore_errors=True)

    async def _wait_lifecycle(self) -> int:
        remote = self.persistent or self.remote
        client = self.client
        master_process = self.master.process
        assert remote is not None and client is not None and master_process is not None
        client_wait = asyncio.create_task(client.wait())
        remote_wait = asyncio.create_task(remote.wait())
        master_wait = asyncio.create_task(master_process.wait())
        waits = {client_wait, remote_wait, master_wait}
        try:
            done, _pending = await asyncio.wait(
                waits, return_when=asyncio.FIRST_COMPLETED
            )
            if self.container is not None and not _succeeded(client_wait):
                if _succeeded(remote_wait):
                    # The client of a server that simply ended follows it at once.
                    await asyncio.wait(
                        {master_wait, client_wait},
                        timeout=CONTAINER_LOSS_GRACE,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                if not (_succeeded(remote_wait) and _succeeded(client_wait)):
                    await asyncio.wait({master_wait}, timeout=CONTAINER_LOSS_GRACE)
                if master_wait.done():
                    done = done | {master_wait}
            # Master loss stops the remote server, which a QUIC client
            # observes as an ordinary disconnect; it is never a normal end.
            if master_wait in done:
                raise SSHError(
                    "connection_lost",
                    "SSH master was lost"
                    if self.container is None
                    else self.container.lost_message,
                )
            if client_wait in done and client_wait.result() == 0:
                return 0
            if remote_wait in done:
                status = remote_wait.result()
                if status == 0:
                    return 0
                diagnostic = self._remote_diagnostic()
                message = f"remote Xpra exited with status {status}"
                if diagnostic:
                    message = f"{message}: {diagnostic}"
                raise SSHError(
                    "xpra_server_exited",
                    message,
                )
            status = client_wait.result()
            await self._finish_client_drains()
            diagnostic = self._client_diagnostic()
            message = f"local Xpra client exited with status {status}"
            if diagnostic:
                message = f"{message}: {diagnostic}"
            raise SSHError(
                "xpra_client_failed",
                message,
            )
        finally:
            for task in waits:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*waits, return_exceptions=True)

    async def run(self) -> int:
        """Start, attach, wait, and clean every owned process in order."""
        try:
            self.journal.open_optional()
            if self.config.log_level in {"debug", "debug-clipboard"}:
                message = "debug logging is enabled on both hosts; system journals may contain clipboard contents and other sensitive data"
                self.journal.emit(PRIORITIES["warning"], message)
            if self.quic:
                self.quic_host = await self._resolve_quic_host()
            if self.config.audio:
                self._find_local_audio()
            self.journal.emit(
                PRIORITIES["info"],
                "opening the owned SSH master"
                if self.container is None
                else "opening the container",
            )
            await self.master.start()
            if self.container is not None:
                await self.container.require_application(
                    self.config.application[0],
                    dict(self.config.application_environment),
                )
                if not self.container.python:
                    await provide_python(
                        self.container.system, self._run_mux_interactive
                    )
            self._wrapper = self.master.create_mux_wrapper("xpra-ssh")
            await self._subscribe_logs(self.session_id)
            await self._provide_xpra()
            self.journal.emit(PRIORITIES["info"], "checking local Xpra capabilities")
            await self._check_local_capabilities()
            await self._check_desktop_prerequisites("client")
            if self.config.persistent:
                self.persistent = PersistentSession(
                    self._run_mux,
                    self._enable_linger,
                    self.config.poll_interval,
                    log_level=self.config.log_level,
                    journal=self.journal,
                    application_environment=self.config.application_environment,
                )
                if not await self.persistent.prepare(self.config.application):
                    self.persistent = None
                    self.persistent_enabled = False
                    self.journal.flush()
                elif self.container is not None:
                    self.container.use_login_runtime()
                    self._wrapper = self.container.create_mux_wrapper("xpra-persistent")
            if self.persistent is not None:
                session_id = await self.persistent.identify(self.config.application)
                # Finish the provisional observer before releasing startup logs
                # under the stable, host/account-qualified persistent identity.
                if self._remote_logs:
                    await self._remote_logs[-1].close()
                    self._remote_logs.pop()
                self.session_id = session_id
                self.journal.flush(session_id)
                await self._subscribe_logs(session_id)
            await self._check_remote_capabilities()
            await self._check_desktop_prerequisites("server")
            if self.quic:
                await self._check_remote_quic()
            if self.persistent is not None:
                features = {
                    "notifications": self.remote_notifications,
                    "encoding_profile": self.server_encoding_profile,
                }
                await self._start_persistent(self.persistent, features)
                if self.persistent.record.get("audio") and not self.config.audio:
                    self.journal.emit(
                        PRIORITIES["warning"],
                        "This application was started with --audio, but this connection "
                        "has none: it stays silent until you reconnect with --audio.",
                    )
                recorded = self.persistent.record.get("server_features")
                if (
                    not isinstance(recorded, dict)
                    or set(recorded) != set(features)
                    or type(recorded["notifications"]) is not bool
                    or recorded["encoding_profile"]
                    not in {DEFAULT_ENCODING_PROFILE, self.config.encoding_profile}
                ):
                    raise SSHError(
                        "persistent_operation_failed",
                        "invalid persistent feature policy",
                    )
                if recorded != features:
                    self.journal.emit(
                        PRIORITIES["warning"],
                        "Resuming the existing session with its original optional server "
                        "features; package changes take effect when a new session starts.",
                    )
                self.remote_notifications = recorded["notifications"]
                self.server_encoding_profile = recorded["encoding_profile"]
                if self.server_encoding_profile == DEFAULT_ENCODING_PROFILE:
                    self.client_encoding_profile = DEFAULT_ENCODING_PROFILE
                self.session_name = self.persistent.record["session_name"]
            else:
                listener = None
                if self.quic:
                    assert self._quic_runtime is not None
                    self.quic_directory = quic.material_directory(
                        self._quic_runtime, self.session_id
                    )
                    listener = {
                        "ports": list(self.quic_ports),
                        "binds": list(self.quic_binds),
                        "directory": self.quic_directory,
                    }
                await self._open_audio(self.session_id)
                self.remote = OwnedRemoteProcess(
                    self.master,
                    remote_argv(
                        self.server_argv(),
                        self.config.log_level,
                        self.session_id,
                        with_session_bus=True,
                        quic_request=listener,
                        with_audio=self.config.audio,
                    ),
                    heartbeat_interval=self.config.heartbeat_interval,
                    lease_timeout=self.config.lease_timeout,
                    grace_timeout=self.config.grace_timeout,
                )
                await self.remote.start()
            await self._wait_ready()
            if self.quic:
                await self._prepare_quic_attach()
            elif self.persistent is not None and self.persistent.record.get("quic"):
                self._resume_notices(self.persistent.record["quic"])
            await self._open_shared_memory()
            if self.container is not None:
                self.container.application_started()
            await self._start_client()
            if self.quic:
                await self._confirm_quic_attach()
            self.journal.emit(PRIORITIES["info"], "Xpra client attached")
            return await self._wait_lifecycle()
        except asyncio.CancelledError:
            self.journal.emit(PRIORITIES["info"], "session cancelled")
            raise
        except SSHError as error:
            self.journal.emit(PRIORITIES["error"], f"{error.code}: {error.message}")
            raise ReportedSSHError(error.code, error.message, error.details) from None
        except Exception as error:  # noqa: BLE001 - public journal diagnostics stay sanitized.
            self.journal.emit(
                PRIORITIES["error"], f"session_failed: {type(error).__name__}"
            )
            raise ReportedSSHError("session_failed", type(error).__name__) from None
        finally:
            await _terminate_local(self.client)
            await self._finish_client_drains()
            await self._close_shared_memory()
            if self.remote is not None:
                await self.remote.close()
            if self.quic:
                await self._close_quic()
            await self._close_audio()
            for channel in reversed(self._remote_logs):
                await channel.close()
            close_error = await self._close_master()
            self.journal.flush()
            if close_error is None:
                self.journal.emit(PRIORITIES["info"], "local session resources closed")
            self.journal.close()
            # An error or cancellation already propagating keeps precedence;
            # the close failure is in the journal either way.
            if close_error is not None and sys.exc_info()[1] is None:
                raise close_error

    async def _close_master(self) -> ReportedSSHError | None:
        """Close the owned master and journal a path-free close failure."""
        try:
            await self.master.close()
        except SSHError as error:
            # The master still ends closed; only its private runtime directory
            # could not be removed.
            self.journal.emit(PRIORITIES["error"], f"{error.code}: {error.message}")
            return ReportedSSHError(error.code, error.message, error.details)
        return None
