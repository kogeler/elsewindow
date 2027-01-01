# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Standard-library remote entry point, sent as inert source over the owned mux."""

from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import os
import re
import secrets
import selectors
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from elsewindow import audio, quic
from elsewindow.desktop import (
    APPLICATION_LOADER,
    application_argv,
    validate_application_environment,
)
from elsewindow.journal import (
    DEFAULT_LOG_LEVEL,
    LOG_LEVELS,
    PRIORITIES,
    REMOTE_LOADER,
    Journal,
    JournalError,
    XpraLogStream,
    source_label,
    xpra_command,
    xpra_environment,
    xpra_index,
    xpra_path,
)
from elsewindow.log_transport import LOG_PROTOCOL
from elsewindow.session_bus import OwnedSessionBus, SessionBusError

# Schema 2 records a QUIC listener. SSH-only services keep schema 1, which
# every earlier release can still read and resume.
SCHEMA = 1
QUIC_SCHEMA = 2
SCHEMAS = frozenset({SCHEMA, QUIC_SCHEMA})
MAX_BYTES = 128 * 1024
COMMAND_TIMEOUT = 15
RUNTIME_BASE = Path("/run/user")
LOADER = REMOTE_LOADER
APP_LOADER = APPLICATION_LOADER
IDENTITY = re.compile(r"[a-f0-9]{64}")
TOKEN = re.compile(r"[a-f0-9]{32}")
DISPLAY = re.compile(r"wayland-[0-9]+")


class AgentError(Exception):
    """Only these fixed diagnostics may cross the SSH boundary."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def encode(value: object) -> str:
    return base64.b64encode(json.dumps(value, ensure_ascii=False).encode()).decode()


def digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


def log_session(key: str) -> str:
    """Namespace application identity by the remote machine and account."""
    machine = Path("/etc/machine-id").read_text().strip()
    if TOKEN.fullmatch(machine) is None:
        raise AgentError(
            "persistent_systemd_unavailable", "remote machine identity is unavailable"
        )
    return digest(["elsewindow-log", machine, os.getuid(), key])


def run(*command: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=COMMAND_TIMEOUT,
        check=False,
    )


def secure_directory(path: Path, *, create: bool = False) -> Path:
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
    ):
        raise AgentError(
            "persistent_unsafe_state",
            "persistent runtime ownership or permissions are unsafe",
        )
    return path


def runtime_directory() -> Path:
    runtime = secure_directory(RUNTIME_BASE / str(os.getuid()))
    os.environ["XDG_RUNTIME_DIR"] = str(runtime)
    os.environ["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={runtime}/bus"
    return runtime


def linger_enabled() -> bool:
    result = run(
        "/usr/bin/loginctl",
        "show-user",
        str(os.getuid()),
        "--property=Linger",
        "--value",
    )
    if result.returncode:
        # logind does not know an account that has neither logged in nor lingers,
        # which is the ordinary state inside a container.
        users = run("/usr/bin/loginctl", "list-users", "--no-legend")
        if users.returncode == 0 and str(os.getuid()) not in {
            line.split()[0] for line in users.stdout.splitlines() if line.strip()
        }:
            return False
    if result.returncode or result.stdout.strip() not in {"yes", "no"}:
        raise AgentError(
            "persistent_systemd_unavailable",
            "cannot query the remote account through systemd-logind",
        )
    return result.stdout.strip() == "yes"


def prerequisites() -> dict[str, Any]:
    for name in ("loginctl", "systemctl", "systemd-run"):
        if not os.access(f"/usr/bin/{name}", os.X_OK):
            raise AgentError(
                "persistent_systemd_unavailable",
                "persistent sessions require systemd, loginctl and systemd-run on the remote host",
            )
    try:
        linger = linger_enabled()
        manager = False
        if linger:
            runtime_directory()
            manager = (
                run("/usr/bin/systemctl", "--user", "show-environment").returncode == 0
            )
            if not manager:
                raise AgentError(
                    "persistent_systemd_unavailable",
                    "the remote systemd user manager is not available",
                )
    except (OSError, subprocess.SubprocessError) as error:
        raise AgentError(
            "persistent_systemd_unavailable",
            "the remote systemd user manager is unavailable",
        ) from error
    return {"linger": linger, "manager": manager}


def enable_linger() -> dict[str, Any]:
    """Called only after the local terminal has supplied affirmative consent."""
    if not linger_enabled():
        command = ("/usr/bin/loginctl", "enable-linger", str(os.getuid()))
        direct = run(command[0], "--no-ask-password", *command[1:])
        if direct.returncode:
            if not os.access("/usr/bin/sudo", os.X_OK):
                raise AgentError(
                    "persistent_linger_failed",
                    "enabling remote linger requires permission and /usr/bin/sudo",
                )
            # stdin is the operator's remote PTY; passwords never enter Python.
            result = subprocess.run(("/usr/bin/sudo", *command), check=False)
            if result.returncode:
                raise AgentError(
                    "persistent_linger_failed",
                    "permission to enable remote linger was not granted",
                )
    if not linger_enabled():
        raise AgentError("persistent_linger_failed", "remote linger is still disabled")
    return {"linger": True}


def request_environment(request: dict[str, Any]) -> dict[str, str]:
    try:
        return validate_application_environment(
            request.get("application_environment", {})
        )
    except ValueError as error:
        raise AgentError(
            "invalid_application_environment", "the application environment is invalid"
        ) from error


def canonical_application(
    value: Any, environment: dict[str, str] | None = None
) -> list[str]:
    if (
        not isinstance(value, list)
        or not value
        or len(value) > 256
        or any(not isinstance(arg, str) or "\0" in arg for arg in value)
        or sum(len(arg.encode()) for arg in value) > 16 * 1024
    ):
        raise AgentError(
            "invalid_application", "persistent application arguments are invalid"
        )
    executable = value[0]
    if "/" not in executable:
        executable = (
            shutil.which(executable, path=(environment or {}).get("PATH")) or ""
        )
    if not executable:
        raise AgentError(
            "invalid_application", "the remote application executable was not found"
        )
    # Preserve invocation semantics: resolving a venv interpreter symlink would
    # launch the system interpreter, and resolving a versioned app link would
    # change the session key after an update. Keep '..' for kernel resolution too.
    path = Path(executable).absolute()
    if not path.is_file() or not os.access(path, os.X_OK):
        raise AgentError(
            "invalid_application", "the remote application is not an executable file"
        )
    return [str(path), *value[1:]]


def state_root() -> Path:
    return secure_directory(runtime_directory() / "elsewindow-persistent", create=True)


def recorded_root() -> Path | None:
    """Return where this account's sessions are recorded, or None without any.

    A container can have a runtime directory of another owner, for example because
    sockets of its host are mounted there. No session was ever recorded in such a
    place, so it is no reason to refuse an ordinary one.
    """
    runtime = RUNTIME_BASE / str(os.getuid())
    try:
        if runtime.lstat().st_uid != os.getuid():
            return None
        (runtime / "elsewindow-persistent").lstat()
    except (FileNotFoundError, PermissionError):
        return None
    return secure_directory(secure_directory(runtime) / "elsewindow-persistent")


def ordinary_fallback(request: dict[str, Any]) -> dict[str, bool]:
    """Never turn a failed resume into a second application instance."""
    application = canonical_application(
        request["application"], request_environment(request)
    )
    key = digest(application)
    root = recorded_root()
    if root is None:
        return {"allowed": True}
    with locked(root, key):
        return {"allowed": read_record(root, key) is None}


@contextmanager
def locked(root: Path, key: str) -> Iterator[None]:
    if IDENTITY.fullmatch(key) is None:
        raise AgentError(
            "persistent_unsafe_state", "invalid persistent session identity"
        )
    descriptor = os.open(
        root / f"{key}.lock",
        os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o600,
    )
    try:
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
        ):
            raise AgentError(
                "persistent_unsafe_state", "unsafe persistent session lock"
            )
        deadline = time.monotonic() + COMMAND_TIMEOUT
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise AgentError(
                        "persistent_busy",
                        "persistent session creation is still in progress",
                    ) from None
                time.sleep(0.05)
        yield
    finally:
        os.close(descriptor)


def read_record(root: Path, key: str) -> dict[str, Any] | None:
    try:
        fd = os.open(root / f"{key}.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
        ):
            raise AgentError(
                "persistent_unsafe_state", "unsafe persistent session record"
            )
        data = stream.read(MAX_BYTES + 1)
    value = json.loads(data) if len(data) <= MAX_BYTES else None
    if (
        not isinstance(value, dict)
        or value.get("schema") not in SCHEMAS
        or value.get("key") != key
        or not isinstance(value.get("token"), str)
        or TOKEN.fullmatch(value["token"]) is None
    ):
        raise AgentError("persistent_unsafe_state", "invalid persistent session record")
    return value


def write_record(root: Path, record: dict[str, Any]) -> None:
    with tempfile.NamedTemporaryFile(
        dir=root, prefix=".record-", delete=False
    ) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(json.dumps(record, ensure_ascii=False).encode())
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temporary, root / f"{record['key']}.json")
        finally:
            temporary.unlink(missing_ok=True)


def read_outcome(root: Path, key: str, token: str) -> str | None:
    """Return why this service ended before its listener was up, if it did."""
    try:
        descriptor = os.open(
            root / f"{key}.outcome", os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
        )
    except FileNotFoundError:
        return None
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            return None
        value = json.loads(stream.read(MAX_BYTES))
    outcome = value.get("outcome") if isinstance(value, dict) else None
    if value.get("token") != token or outcome not in quic.OUTCOMES:
        return None
    return str(outcome)


def write_outcome(root: Path, key: str, token: str, outcome: str) -> None:
    with tempfile.NamedTemporaryFile(
        dir=root, prefix=".outcome-", delete=False
    ) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(json.dumps({"token": token, "outcome": outcome}).encode())
            stream.flush()
            os.replace(temporary, root / f"{key}.outcome")
        finally:
            temporary.unlink(missing_ok=True)


def unit_name(key: str) -> str:
    return f"elsewindow-{key}.service"


def description(record: dict[str, Any]) -> str:
    return f"Elsewindow persistent {record['key']} {record['token']}"


def unit_state(key: str) -> dict[str, str]:
    result = run(
        "/usr/bin/systemctl",
        "--user",
        "--no-pager",
        "show",
        unit_name(key),
        "--property=LoadState,ActiveState,MainPID,Description,InvocationID",
    )
    fields = dict(
        line.split("=", 1) for line in result.stdout.splitlines() if "=" in line
    )
    if fields.get("LoadState") == "not-found":
        return {}
    if result.returncode or fields.get("LoadState") != "loaded":
        raise AgentError(
            "persistent_systemd_unavailable",
            "cannot inspect the persistent systemd service",
        )
    return fields


def process_start(pid: int) -> str:
    try:
        text = Path(f"/proc/{pid}/stat").read_text()
    except FileNotFoundError:
        return ""
    return text[text.rfind(")") + 2 :].split()[19]


def verify_unit(record: dict[str, Any] | None, state: dict[str, str]) -> None:
    if record is None or state.get("Description") != description(record):
        raise AgentError(
            "persistent_identity_mismatch",
            "an existing systemd service does not match the owned session",
        )
    if record.get("worker_pid") and (
        state.get("MainPID") != str(record["worker_pid"])
        or state.get("InvocationID") != record.get("invocation")
        or process_start(record["worker_pid"]) != record.get("worker_start")
    ):
        raise AgentError(
            "persistent_identity_mismatch",
            "the persistent service process identity changed",
        )


def public_record(record: dict[str, Any], *, created: bool = False) -> dict[str, Any]:
    listener = record.get("quic")
    return {
        name: record.get(name)
        for name in (
            "key",
            "log_session",
            "token",
            "display",
            "argv_sha256",
            "xpra_pid",
            "xpra_start",
            "session_name",
            "server_features",
        )
    } | {
        "created": created,
        "transport": record.get("transport", "ssh"),
        "audio": record.get("audio", False),
        "quic": None
        if listener is None
        else {
            name: listener.get(name)
            for name in ("directory", "binds", "port", "cert_sha256")
        },
    }


def quic_listener(value: Any, root: Path, key: str) -> dict[str, Any] | None:
    """Validate a new session's QUIC listener request against the shared policy."""
    if value is None:
        return None
    try:
        ports = value["ports"]
        if (
            not isinstance(ports, list)
            or not ports
            or len(ports) > quic.MAX_PORTS
            or any(
                type(port) is not int
                or not quic.MIN_PORT <= port <= quic.MAX_PORT
                or port in quic.RESERVED_PORTS
                for port in ports
            )
            or len(set(ports)) != len(ports)
        ):
            raise ValueError("invalid QUIC ports")
        binds = value["binds"]
        if (
            not isinstance(binds, list)
            or not binds
            or list(quic.parse_binds(binds)) != binds
        ):
            raise ValueError("invalid QUIC binds")
    except (KeyError, TypeError, ValueError) as error:
        raise AgentError(
            "invalid_configuration", "invalid persistent QUIC listener"
        ) from error
    return {
        "ports": ports,
        "binds": binds,
        "directory": quic.material_directory(str(root.parent), key),
        "port": None,
        "cert_sha256": None,
    }


def canonical_server(
    server: Any,
    application: list[str],
    root: Path,
    key: str,
    application_environment: dict[str, str],
    sound: Path | None = None,
) -> list[str]:
    if not isinstance(server, list) or not all(isinstance(arg, str) for arg in server):
        raise AgentError("invalid_configuration", "invalid persistent server command")
    server = [arg.replace("$XDG_RUNTIME_DIR", str(root.parent)) for arg in server]
    child = shlex.join(
        application_argv(
            tuple(application),
            "--notifications=no" not in server,
            application_environment=tuple(application_environment.items()),
            audio=None if sound is None else audio.environment(sound),
        )
    )
    indexes = [i for i, arg in enumerate(server) if arg.startswith("--start-child=")]
    if len(indexes) != 1:
        raise AgentError(
            "invalid_configuration", "persistent server has no unique child command"
        )
    server[indexes[0]] = f"--start-child={child}"
    session_name = f"elsewindow-{key[:16]}"
    return [
        f"--session-name={session_name}" if arg.startswith("--session-name=") else arg
        for arg in server
    ]


def ensure(request: dict[str, Any], source: str) -> dict[str, Any]:
    """Serialize lookup and creation; never stop or replace an existing service."""
    # Complete an accepted launch even if the SSH command loses its terminal.
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    application_environment = request_environment(request)
    application = canonical_application(request["application"], application_environment)
    key = digest(application)
    session = log_session(key)
    if request.get("log_session", session) != session:
        raise AgentError(
            "persistent_identity_mismatch", "persistent log session changed"
        )
    level = request.get("log_level", DEFAULT_LOG_LEVEL)
    if level not in LOG_LEVELS:
        raise AgentError("invalid_configuration", "invalid logging policy")
    root = state_root()
    if any(
        type(request.get(name, False)) is not bool for name in ("audio", "existing")
    ):
        raise AgentError("invalid_configuration", "invalid persistent audio policy")
    with_audio = request.get("audio", False)
    place = audio.directory(str(root.parent), session)

    def canonical(template: Any, sound: bool) -> list[str]:
        return canonical_server(
            template,
            application,
            root,
            key,
            application_environment,
            place if sound else None,
        )

    server = canonical(request["server"], with_audio)
    wanted = request.get("requested_server", request["server"])
    requested_sha256 = digest(["xpra", *canonical(wanted, with_audio)[3:]])
    session_name = f"elsewindow-{key[:16]}"
    argv_sha256 = digest(["xpra", *server[3:]])
    listener = quic_listener(request.get("quic"), root, key)
    features = request.get("server_features")
    if features is not None and (
        not isinstance(features, dict)
        or set(features) != {"notifications", "encoding_profile"}
        or type(features["notifications"]) is not bool
        or not isinstance(features["encoding_profile"], str)
        or len(features["encoding_profile"]) > 64
        or features["notifications"] != ("--notifications=no" not in server)
    ):
        raise AgentError("invalid_configuration", "invalid persistent feature policy")
    with locked(root, key):
        record = read_record(root, key)
        state = unit_state(key)
        if state:
            verify_unit(record, state)
            if state.get("ActiveState") in {"active", "activating", "reloading"}:
                assert record is not None
                if record.get("application_environment", {}) != application_environment:
                    raise AgentError(
                        "persistent_environment_mismatch",
                        "the existing session uses different application environment values; reconnect with its original --env values or exit the application first",
                    )
                recorded_audio = record.get("audio", False)
                if with_audio and not recorded_audio:
                    raise AgentError(
                        "persistent_audio_mismatch",
                        "the existing session was started without --audio, and the environment of a running application cannot change; reconnect without --audio or exit the application first",
                    )
                if recorded_audio and not with_audio:
                    # Its sound is only not connected now; the client warns.
                    requested_sha256 = digest(["xpra", *canonical(wanted, True)[3:]])
                if (
                    record.get("application") != application
                    or record.get("requested_argv_sha256", record.get("argv_sha256"))
                    != requested_sha256
                    or record.get("argv_sha256")
                    != digest(["xpra", *record["server"][3:]])
                    or record.get("log_level") != level
                    or record.get("journal_protocol") != LOG_PROTOCOL
                    or record.get("log_session") != session
                ):
                    raise AgentError(
                        "persistent_configuration_mismatch",
                        "the existing session uses different server, clipboard or logging settings; reconnect with its original settings or exit the application first",
                    )
                return public_record(record)
            raise AgentError(
                "persistent_busy",
                "the previous persistent service is still stopping; retry shortly",
            )
        if request.get("existing"):
            return {"absent": True}
        if with_audio and not audio.listening(place):
            # An ending service of this session has just removed the directory.
            raise AgentError(
                "persistent_busy",
                "the previous persistent service was still stopping; retry shortly",
            )
        (root / f"{key}.outcome").unlink(missing_ok=True)
        record = {
            "schema": SCHEMA if listener is None else QUIC_SCHEMA,
            "key": key,
            "token": secrets.token_hex(16),
            "application": application,
            "application_environment": application_environment,
            "server": server,
            "argv_sha256": argv_sha256,
            "requested_argv_sha256": requested_sha256,
            "server_features": features,
            "cwd": str(Path.cwd()),
            "environment": {
                key: os.environ[key]
                for key in ("PATH", "LANG", "LC_ALL", "LC_CTYPE")
                if key in os.environ
            },
            "display": None,
            "worker_pid": 0,
            "session_name": session_name,
            "log_level": level,
            "journal_protocol": LOG_PROTOCOL,
            "log_session": session,
            "transport": "ssh" if listener is None else "quic",
            "quic": listener,
        }
        if with_audio:
            record["audio"] = True
        write_record(root, record)
        command = (
            "/usr/bin/systemd-run",
            "--user",
            "--quiet",
            "--collect",
            f"--unit={unit_name(key)}",
            f"--description={description(record)}",
            "--service-type=exec",
            "--expand-environment=no",
            "--property=Restart=no",
            "--property=KillMode=control-group",
            "--property=TimeoutStopSec=10s",
            "--property=UMask=0077",
            "--property=StandardOutput=journal",
            "--property=StandardError=journal",
            f"--property=SyslogIdentifier={source_label('server')}",
            "--property=SyslogLevel=err",
            f"--property=LogLevelMax={PRIORITIES['debug' if level == 'debug-clipboard' else level]}",
            "--",
            sys.executable,
            "-c",
            LOADER,
            source,
            "serve",
            encode(
                {
                    "key": key,
                    "token": record["token"],
                    "log_session": session,
                    "log_level": level,
                }
            ),
        )
        result = run(*command)
        if result.returncode:
            # The service may have started despite loss of the command reply.
            # Preserve its ownership record for the next invocation.
            raise AgentError(
                "persistent_start_failed",
                "could not start the persistent user service; retry to inspect its state",
            )
        return public_record(record, created=True)


def status(request: dict[str, Any]) -> dict[str, Any]:
    root = state_root()
    key = request["key"]
    with locked(root, key):
        record = read_record(root, key)
        if record is None or record["token"] != request["token"]:
            outcome = read_outcome(root, key, request["token"])
            return {"ended": True} | ({"outcome": outcome} if outcome else {})
        state = unit_state(key)
        if not state or state.get("ActiveState") not in {
            "active",
            "activating",
            "reloading",
        }:
            return {"ended": True}
        verify_unit(record, state)
        return public_record(record) | {"ended": False}


def xpra_place(location: str) -> Path:
    """Resolve links to the directory; a link in the file's place is the file."""
    path = xpra_path(location)
    return Path(os.path.realpath(path.parent)) / path.name


def sessions_on(location: str) -> list[tuple[str, str]]:
    """Return the unit and application of each owned service on this Xpra."""
    executable = xpra_place(location)
    root = recorded_root()
    if root is None:
        return []
    runtime_directory()  # for systemctl
    found: list[tuple[str, str]] = []
    for path in sorted(root.glob("*.json")):
        key = path.stem
        if IDENTITY.fullmatch(key) is None:
            continue
        with locked(root, key):
            record = read_record(root, key)
            state = unit_state(key) if record is not None else {}
            if record is None or not state:
                continue
            index = xpra_index(record["server"])
            if index is None or xpra_place(record["server"][index]) != executable:
                continue  # whatever is wrong with it, this Xpra is not its own
            verify_unit(record, state)
            found.append((unit_name(key), Path(record["application"][0]).name))
    return found


def list_sessions(request: dict[str, Any]) -> dict[str, list[str]]:
    """Name the applications that would end with this Xpra."""
    return {"running": [name for _unit, name in sessions_on(request["xpra"])]}


def stop_all(request: dict[str, Any]) -> dict[str, list[str]]:
    """Stop every owned service that runs the Xpra whose file is replaced."""
    found = sessions_on(request["xpra"])
    units = [unit for unit, _name in found]
    # The service takes its own lock to remove its record while it stops.
    if units and run("/usr/bin/systemctl", "--user", "stop", *units).returncode:
        raise AgentError(
            "persistent_stop_failed", "could not stop the persistent sessions"
        )
    return {"stopped": [name for _unit, name in found]}


def serve(request: dict[str, Any]) -> None:
    """The user manager owns this process and its entire application cgroup."""
    root = state_root()
    key, token = request["key"], request["token"]
    process: subprocess.Popen[bytes] | None = None
    stopping = False
    journal: Journal | None = None
    streams: list[XpraLogStream] = []
    bus = OwnedSessionBus()
    material: Path | None = None
    outcome: str | None = None

    def stop(_signal: int, _frame: Any) -> None:
        nonlocal stopping
        stopping = True

    def relay(process: subprocess.Popen[bytes], record: dict[str, Any]) -> int | None:
        assert journal is not None
        assert process.stdout is not None and process.stderr is not None
        with selectors.DefaultSelector() as selector:
            for stream, is_error in ((process.stdout, False), (process.stderr, True)):
                log = XpraLogStream(journal, stderr=is_error, pid=process.pid)
                streams.append(log)
                selector.register(stream, selectors.EVENT_READ, log)
            pending = b""
            exited_at = None
            while selector.get_map() and not stopping:
                if material is not None:
                    quic.expire_secret(material)
                for event, _mask in selector.select(timeout=0.2):
                    chunk = os.read(event.fd, 4096)
                    if not chunk:
                        event.data.finish()
                        selector.unregister(event.fileobj)
                        continue
                    event.data.feed(chunk)
                    if event.fileobj is not process.stdout:
                        continue
                    pending += chunk
                    while b"\n" in pending:
                        line, _, pending = pending.partition(b"\n")
                        display = line.decode("ascii", errors="replace").strip()
                        if DISPLAY.fullmatch(display) and not record.get("display"):
                            with locked(root, key):
                                record["display"] = display
                                write_record(root, record)
                    pending = pending[-1024:]
                if process.poll() is not None:
                    exited_at = exited_at or time.monotonic()
                    if time.monotonic() - exited_at > 1:
                        break
        try:
            # Both pipes can reach EOF just before the process is reapable.
            return process.wait(timeout=0 if stopping else 5)
        except subprocess.TimeoutExpired:
            return None

    for selected in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(selected, stop)
    try:
        with locked(root, key):
            record = read_record(root, key)
            if record is None or record["token"] != token:
                return
            invocation = os.environ.get("INVOCATION_ID", "")
            if TOKEN.fullmatch(invocation) is None:
                raise AgentError(
                    "persistent_identity_mismatch",
                    "the persistent supervisor is not running in a systemd invocation",
                )
            os.chdir(record["cwd"])
            os.environ.update(record["environment"])
            journal = Journal(
                record.get("log_level", DEFAULT_LOG_LEVEL),
                "server",
                record["log_session"],
            )
            journal.open_optional()
            record.update(
                worker_pid=os.getpid(),
                worker_start=process_start(os.getpid()),
                invocation=invocation,
            )
            listener = record.get("quic")
            if listener is not None:
                directory = Path(listener["directory"])
                try:
                    listener["cert_sha256"] = quic.create_material(directory)
                except (OSError, ValueError) as error:
                    journal.emit(
                        PRIORITIES["error"], "cannot create the remote QUIC certificate"
                    )
                    raise AgentError(
                        "persistent_start_failed",
                        "cannot create the remote QUIC certificate",
                    ) from error
                # Only material that this process created is its own to remove.
                material = directory
            write_record(root, record)
        environment = bus.start_optional(
            xpra_environment(journal.level),
            lambda message: journal.emit(PRIORITIES["warning"], message),
        )
        base = list(record["server"])
        candidates: Any = ((0, base),)
        if listener is not None:
            candidates = quic.attempts(base, listener)
            outcome = "quic_ports_exhausted"
        for port, attempt in candidates:
            with locked(root, key):
                process = subprocess.Popen(
                    xpra_command(attempt),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env=environment,
                )
                # The record names the exact server, including its QUIC port.
                record.update(
                    server=attempt,
                    argv_sha256=digest(["xpra", *attempt[3:]]),
                    xpra_pid=process.pid,
                    xpra_start=process_start(process.pid),
                )
                if listener is not None:
                    listener["port"] = port
                write_record(root, record)
            journal.emit(PRIORITIES["info"], "persistent Xpra process started")
            status = relay(process, record)
            for pipe in (process.stdout, process.stderr):
                if pipe is not None:
                    pipe.close()
            if listener is None or stopping or record.get("display"):
                outcome = None
                break
            if not quic.lost_port(status, port):
                outcome = (
                    "quic_listener_failed"
                    if status == quic.SOCKET_CREATION_ERROR
                    else None
                )
                break
            journal.emit(
                PRIORITIES["warning"],
                f"QUIC UDP port {port} was taken by another socket; trying the next port",
            )
        if outcome is not None:
            journal.emit(
                PRIORITIES["error"],
                f"{outcome}: "
                + (
                    "every QUIC UDP port of the range is in use"
                    if outcome == "quic_ports_exhausted"
                    else "Xpra could not create its QUIC listener"
                ),
            )
        if material is not None and stopping:
            # Remove the key before systemd's stop timeout can end in SIGKILL.
            quic.remove_material(material)
    except SessionBusError as error:
        if journal is not None:
            journal.emit(PRIORITIES["error"], str(error))
        raise AgentError("notification_bus_unavailable", str(error)) from error
    finally:
        if process is not None:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            if process.stdout is not None:
                process.stdout.close()
            if process.stderr is not None:
                process.stderr.close()
            if journal is not None:
                for log_stream in streams:
                    log_stream.finish()
                journal.emit(
                    PRIORITIES["error" if process.returncode else "info"],
                    f"persistent Xpra process exited with status {process.returncode}",
                )
        if material is not None:
            quic.remove_material(material)
        bus.close()
        if journal is not None:
            journal.close()
        with locked(root, key):
            latest = read_record(root, key)
            if latest is not None and latest["token"] == token:
                if outcome is not None:
                    # Tell the waiting client why no listener came up.
                    write_outcome(root, key, token, outcome)
                if latest.get("audio"):
                    audio.discard(
                        audio.directory(str(root.parent), latest["log_session"])
                    )
                (root / f"{key}.json").unlink()
        # systemd KillMode=control-group reaps any remaining descendants.


def main(arguments: list[str]) -> int:
    journal: Journal | None = None
    serving = False
    try:
        source, action, encoded = arguments
        serving = action == "serve"
        if len(encoded) > MAX_BYTES * 2:
            raise ValueError("payload exceeds limit")
        request = json.loads(base64.b64decode(encoded, validate=True))
        if not isinstance(request, dict):
            raise TypeError("payload must be an object")
        result: dict[str, Any]
        if not request.get("log_deferred", False) and action in {
            "identify",
            "probe",
            "ordinary-fallback",
            "enable-linger",
            "ensure",
            "status",
            "list",
            "stop-all",
            "serve",
        }:
            journal = Journal(
                request.get("log_level", DEFAULT_LOG_LEVEL),
                "server",
                request.get("log_session", ""),
            )
            journal.open_optional()
        if action == "identify":
            key = digest(
                canonical_application(
                    request["application"], request_environment(request)
                )
            )
            # No successful record precedes identity negotiation. Errors still
            # use the shared invocation ID supplied by the client.
            result = {"key": key, "log_session": log_session(key)}
        elif action == "probe":
            result = prerequisites()
            if journal is not None:
                journal.emit(PRIORITIES["info"], "persistent prerequisites checked")
        elif action == "ordinary-fallback":
            result = ordinary_fallback(request)
        elif action == "enable-linger":
            result = enable_linger()
        elif action == "ensure":
            result = ensure(request, source)
            if journal is not None:
                journal.emit(PRIORITIES["info"], "persistent session selected")
        elif action == "status":
            result = status(request)
        elif action == "list":
            result = list_sessions(request)
        elif action == "stop-all":
            result = stop_all(request)
        elif action == "serve":
            serve(request)
            return 0
        else:
            raise ValueError("invalid operation")
        print(json.dumps(result), flush=True)
        return 0
    except AgentError as error:
        if journal is not None:
            journal.emit(
                PRIORITIES[
                    "warning"
                    if action == "probe"
                    and error.code == "persistent_systemd_unavailable"
                    else "error"
                ],
                f"{error.code}: {error}",
            )
        if not serving:
            print(json.dumps({"error": error.code, "message": str(error)}), flush=True)
    except JournalError:
        if not serving:
            print(json.dumps({"error": "journal_unavailable"}), flush=True)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        if not serving:
            print(
                json.dumps(
                    {
                        "error": "persistent_operation_failed",
                        "message": "the remote persistent operation failed",
                    }
                ),
                flush=True,
            )
        if journal is not None:
            journal.emit(PRIORITIES["error"], "persistent operation failed")
    finally:
        if journal is not None:
            journal.close()
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
