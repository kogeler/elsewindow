# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Command-line interface for one owned remote Xpra application."""

from __future__ import annotations

import argparse
import asyncio
import copy
import hashlib
import math
import os
import re
import shutil
import signal
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as distribution_version
from importlib.resources import files
from pathlib import Path
from typing import Any

from ssh_wrapper.connection import (
    validate_ssh_alias,
    validate_ssh_host,
    validate_ssh_user,
)
from ssh_wrapper.errors import SSHError

from . import __version__, xpra_runtime
from .config import (
    DEFAULT_CLIPBOARD_POLICY,
    DEFAULT_CONNECT_TIMEOUT,
    DEFAULT_ENCODING_PROFILE,
    DEFAULT_GRACE_TIMEOUT,
    DEFAULT_HEARTBEAT_INTERVAL,
    DEFAULT_LEASE_TIMEOUT,
    DEFAULT_NETWORK_PROFILE,
    DEFAULT_POLL_INTERVAL,
    DEFAULT_PROBE_TIMEOUT,
    DEFAULT_READY_TIMEOUT,
    MAX_TIMEOUT,
    MIN_TIMEOUT,
    SUPPORTED_CLIPBOARD_POLICIES,
    SUPPORTED_ENCODING_PROFILES,
    SUPPORTED_NETWORK_PROFILES,
    XpraConfig,
)
from .desktop import (
    NOTIFICATION_PACKAGES,
    probe_argv,
    probe_result,
    validate_application_environment,
)
from .journal import (
    DEFAULT_LOG_LEVEL,
    LOG_LEVELS,
    PRIORITIES,
    Journal,
    JournalError,
    xpra_environment,
)
from .quic import (
    DEFAULT_PORTS,
    DEFAULT_TRANSPORT,
    LOCAL_PROBE,
    TRANSPORTS,
    aioquic_supported,
    parse_binds,
    parse_ports,
)
from .session import ReportedSSHError, XpraSession
from .xpra_runtime import (
    XpraRuntimeError,
    prepare,
    prepared_launcher,
    runtime_directory,
)

ALIAS_PREFIX = "ELSEWINDOW_"
# Commands and the application argv are not operator parameters.
COMMANDS = frozenset({"help", "version", "diagnose", "prepare_xpra"})
# The remote host: any of these on the command line replaces every alias of the
# group, so an exported alias for one host never mixes with another host.
TARGET = frozenset({"ssh_alias", "host", "user", "port", "quic_host", "quic_bind"})
SESSION_INPUTS = TARGET | {"env"}
# The one documented alias separator of each repeatable flag.
LIST_SEPARATORS = {"env": "\n", "quic_bind": ","}
BOOLEAN_ALIAS_VALUES = {
    "true": True,
    "yes": True,
    "1": True,
    "false": False,
    "no": False,
    "0": False,
}
_UNSET = object()
ALIASES_EPILOG = (
    "Every option except --help, --version, --diagnose and --prepare-xpra can "
    "come from its environment alias: ELSEWINDOW_ followed by the long option "
    "name in upper case with dashes as underscores. An explicit option wins over "
    "its alias, and the alias over the default. There are no configuration files."
)


def _checked(validate: Callable[[str], Any], subject: str) -> Callable[[str], Any]:
    """Turn a validator into an argparse type with a readable reason."""

    def convert(raw: str) -> Any:
        try:
            return validate(raw)
        except SSHError as error:
            raise argparse.ArgumentTypeError(f"{subject}: {error.message}") from None
        except (ValueError, XpraRuntimeError) as error:
            raise argparse.ArgumentTypeError(f"{subject}: {error}") from None

    convert.__name__ = subject
    return convert


def _port(raw: str) -> int:
    if re.fullmatch(r"[0-9]{1,5}", raw) is None or not 1 <= int(raw) <= 65535:
        raise ValueError("must be an integer from 1 through 65535")
    return int(raw)


def _seconds(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError:
        raise ValueError("must be a number of seconds") from None
    if not math.isfinite(value) or not MIN_TIMEOUT <= value <= MAX_TIMEOUT:
        raise ValueError(f"must be between {MIN_TIMEOUT:g} and {MAX_TIMEOUT:g} seconds")
    return value


def _environment_entry(raw: str) -> str:
    name, _separator, value = raw.partition("=")
    validate_application_environment({name: value})
    return raw


def _quic_host(raw: str) -> str:
    if "%" in raw:
        raise ValueError("a scoped IPv6 address cannot be reached over QUIC")
    return validate_ssh_host(raw)


def _xpra_venv(raw: str) -> Path:
    return runtime_directory(Path(raw))


SECONDS = _checked(_seconds, "duration")


def build_parser() -> argparse.ArgumentParser:
    """Build the public command-line contract."""
    parser = argparse.ArgumentParser(
        prog="elsewindow",
        description="Run or resume a remote GUI application through Xpra over owned SSH.",
        epilog=ALIASES_EPILOG,
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )
    setup = parser.add_mutually_exclusive_group()
    setup.add_argument(
        "--diagnose",
        action="store_true",
        help="report bundled versions, profile digests, and local prerequisites",
    )
    setup.add_argument(
        "--prepare-xpra",
        action="store_true",
        help="prepare the isolated local Xpra Python environment without opening SSH",
    )
    authority = parser.add_mutually_exclusive_group()
    authority.add_argument(
        "--ssh-alias",
        type=_checked(validate_ssh_alias, "SSH alias"),
        help="trusted OpenSSH host alias",
    )
    authority.add_argument(
        "--host",
        type=_checked(validate_ssh_host, "SSH host"),
        help="direct SSH host or address",
    )
    parser.add_argument(
        "--user",
        type=_checked(validate_ssh_user, "SSH user"),
        help="remote user required with --host",
    )
    parser.add_argument(
        "--port", type=_checked(_port, "SSH port"), default=22, help="direct SSH port"
    )
    parser.add_argument(
        "--env",
        action="append",
        type=_checked(_environment_entry, "application variable"),
        metavar="NAME[=VALUE]",
        help="set an application variable, or copy a named local variable; repeat for multiple variables",
    )
    parser.add_argument(
        "--encoding-profile",
        choices=SUPPORTED_ENCODING_PROFILES,
        default=DEFAULT_ENCODING_PROFILE,
        help=(
            "reviewed pixel transport profile; h264 uses native VA-API, "
            "libyuv, OpenGL, and alpha-capable fallback"
        ),
    )
    parser.add_argument(
        "--network-profile",
        choices=SUPPORTED_NETWORK_PROFILES,
        default=DEFAULT_NETWORK_PROFILE,
        help="reviewed client quality/network profile (default: %(default)s)",
    )
    parser.add_argument(
        "--clipboard",
        choices=SUPPORTED_CLIPBOARD_POLICIES,
        default=DEFAULT_CLIPBOARD_POLICY,
        help="clipboard synchronization policy (default: %(default)s)",
    )
    parser.add_argument(
        "--transport",
        choices=TRANSPORTS,
        default=DEFAULT_TRANSPORT,
        help="Xpra data transport; quic needs remote UDP reachability (default: %(default)s)",
    )
    parser.add_argument(
        "--quic-ports",
        type=_checked(parse_ports, "QUIC ports"),
        metavar="FIRST-LAST",
        default=DEFAULT_PORTS,
        help="remote UDP ports tried in order with --transport=quic (default: %(default)s)",
    )
    parser.add_argument(
        "--quic-bind",
        action="append",
        type=_checked(lambda raw: parse_binds([raw])[0], "QUIC bind address"),
        metavar="ADDRESS",
        help="literal remote address for the QUIC listener; repeat for several (default: all IPv4 and IPv6)",
    )
    parser.add_argument(
        "--quic-host",
        type=_checked(_quic_host, "QUIC host"),
        metavar="HOST",
        help="host the client connects to over QUIC (default: the SSH host or alias HostName)",
    )
    parser.add_argument(
        "--persistent",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="request persistence and resume by argv; warn and use ordinary lifetime if unavailable",
    )
    parser.add_argument(
        "--log-level",
        choices=LOG_LEVELS,
        default=DEFAULT_LOG_LEVEL,
        help="Elsewindow and Xpra journal level on both hosts (default: %(default)s)",
    )
    for option, default in (
        ("--connect-timeout", DEFAULT_CONNECT_TIMEOUT),
        ("--ready-timeout", DEFAULT_READY_TIMEOUT),
        ("--probe-timeout", DEFAULT_PROBE_TIMEOUT),
        ("--poll-interval", DEFAULT_POLL_INTERVAL),
        ("--heartbeat-interval", DEFAULT_HEARTBEAT_INTERVAL),
        ("--lease-timeout", DEFAULT_LEASE_TIMEOUT),
        ("--cleanup-grace", DEFAULT_GRACE_TIMEOUT),
    ):
        parser.add_argument(option, type=SECONDS, default=default, metavar="SECONDS")
    parser.add_argument(
        "--xpra-venv",
        type=_checked(_xpra_venv, "Xpra environment"),
        metavar="DIRECTORY",
        help="exact dedicated absolute local Xpra environment directory",
    )
    parser.add_argument(
        "application",
        nargs=argparse.REMAINDER,
        metavar="APP [ARG ...]",
        help="application argv after --",
    )
    return parser


def parameters(parser: argparse.ArgumentParser) -> dict[str, argparse.Action]:
    """Map each operator parameter's environment alias to its flag."""
    selected: dict[str, argparse.Action] = {}
    for action in parser._actions:
        if not action.option_strings or action.dest in COMMANDS:
            continue
        name = next(item for item in action.option_strings if item.startswith("--"))
        alias = ALIAS_PREFIX + name[2:].upper().replace("-", "_")
        if alias in selected:
            raise RuntimeError(f"two options share the alias {alias}")
        selected[alias] = action
    return selected


def _repeatable(action: argparse.Action) -> bool:
    return isinstance(action, argparse._AppendAction)


def _alias_item(
    parser: argparse.ArgumentParser, alias: str, action: argparse.Action, raw: str
) -> Any:
    convert = action.type
    try:
        value = convert(raw) if callable(convert) else raw
    except argparse.ArgumentTypeError as error:
        parser.error(f"{alias}: {error}")
    except (TypeError, ValueError):
        parser.error(f"{alias}: invalid value: {raw!r}")
    if action.choices is not None and value not in action.choices:
        choices = ", ".join(str(choice) for choice in action.choices)
        parser.error(f"{alias}: invalid choice: {raw!r} (choose from {choices})")
    return value


def _alias_value(
    parser: argparse.ArgumentParser, alias: str, action: argparse.Action, raw: str
) -> Any:
    if action.nargs == 0:
        if raw not in BOOLEAN_ALIAS_VALUES:
            parser.error(f"{alias}: expected one of {', '.join(BOOLEAN_ALIAS_VALUES)}")
        return BOOLEAN_ALIAS_VALUES[raw]
    if _repeatable(action):
        return [
            _alias_item(parser, alias, action, item)
            for item in raw.split(LIST_SEPARATORS[action.dest])
        ]
    return _alias_item(parser, alias, action, raw)


def parse_arguments(
    parser: argparse.ArgumentParser,
    argv: Sequence[str] | None = None,
    environment: Mapping[str, str] | None = None,
) -> tuple[argparse.Namespace, frozenset[str]]:
    """Resolve each parameter from its flag, then its alias, then its default.

    Return the namespace and the parameters given explicitly on the command line.
    """
    environment = os.environ if environment is None else environment
    aliases = parameters(parser)
    # argparse keeps a preset attribute, so an untouched marker means no flag.
    unset = {
        action.dest: None if _repeatable(action) else _UNSET
        for action in aliases.values()
    }
    args = parser.parse_args(argv, namespace=argparse.Namespace(**unset))
    explicit = frozenset(
        dest for dest, marker in unset.items() if getattr(args, dest) is not marker
    )
    # Setup and diagnosis never read aliases meant for sessions.
    command = bool(
        getattr(args, "diagnose", False) or getattr(args, "prepare_xpra", False)
    )
    for alias, action in aliases.items():
        if action.dest in explicit:
            continue
        raw = environment.get(alias)
        if (
            raw is None
            or action.dest in TARGET
            and explicit & TARGET
            or command
            and action.dest in SESSION_INPUTS
        ):
            value = copy.copy(action.default)
            # Like argparse, a string default goes through the option's type.
            if isinstance(value, str) and callable(action.type):
                value = action.type(value)
        else:
            value = _alias_value(parser, alias, action, raw)
        setattr(args, action.dest, value)
    return args, explicit


def _diagnose(directory: Path | None = None) -> int:
    """Report immutable bundled inputs and actionable host prerequisites."""
    from .live_config import LIVE_CLI_PATH, NETWORK_PROFILES_PATH

    failed = False
    launcher: Path | None = None
    print(f"elsewindow: {__version__}")
    try:
        wrapper_version = distribution_version("ssh-wrapper")
    except PackageNotFoundError:
        wrapper_version = "missing"
        failed = True
    print(f"ssh-wrapper: {wrapper_version}")
    for label, path in (
        ("live-cli.yml", LIVE_CLI_PATH),
        ("profiles.yml", NETWORK_PROFILES_PATH),
        ("_persistent_agent.py", files("elsewindow").joinpath("_persistent_agent.py")),
        ("journal.py", files("elsewindow").joinpath("journal.py")),
        ("session_bus.py", files("elsewindow").joinpath("session_bus.py")),
        ("desktop.py", files("elsewindow").joinpath("desktop.py")),
        ("log_transport.py", files("elsewindow").joinpath("log_transport.py")),
        ("quic.py", files("elsewindow").joinpath("quic.py")),
        (xpra_runtime.LOCK_PATH.name, xpra_runtime.LOCK_PATH),
        (xpra_runtime.BUILD_LOCK_PATH.name, xpra_runtime.BUILD_LOCK_PATH),
    ):
        try:
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            print(
                f"elsewindow: invalid_resource: {label}: not readable", file=sys.stderr
            )
            failed = True
        else:
            print(f"{label}: sha256:{digest}")
    if not sys.platform.startswith("linux"):
        print(
            f"elsewindow: unsupported_platform: Linux is required, found {sys.platform}",
            file=sys.stderr,
        )
        failed = True
    for command in ("ssh", "false", "xpra"):
        resolved = shutil.which(command)
        if resolved is None:
            print(
                "elsewindow: missing_dependency: "
                f"required command not found on PATH: {command}",
                file=sys.stderr,
            )
            failed = True
        else:
            print(f"{command}: {resolved}")
            if command == "xpra":
                try:
                    launcher = prepared_launcher(Path(resolved), directory)
                except XpraRuntimeError as error:
                    print(
                        f"elsewindow: xpra_environment_unprepared: {error}",
                        file=sys.stderr,
                    )
                    failed = True
                else:
                    print("xpra-environment: verified")
    if not failed:
        assert launcher is not None
        _diagnose_optional(launcher)
    return int(failed)


def _diagnose_quic(launcher: Path) -> None:
    version = ""
    try:
        result = subprocess.run(
            [str(launcher.with_name("python")), "-I", "-c", LOCAL_PROBE],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            env=xpra_environment(DEFAULT_LOG_LEVEL),
            timeout=15,
            check=False,
        )
        if result.returncode == 0:
            version = result.stdout.decode("utf-8", errors="replace").strip()
    except (OSError, subprocess.TimeoutExpired):
        pass
    if aioquic_supported(version):
        print(f"optional-local-quic: available (aioquic {version})")
        return
    print("optional-local-quic: unavailable")
    print(
        "elsewindow: warning: --transport=quic needs aioquic 1.2 or newer in the "
        "local Xpra environment. On Debian/Ubuntu, install python3-aioquic. "
        "The default SSH transport remains available.",
        file=sys.stderr,
    )


def _diagnose_optional(launcher: Path) -> None:
    try:
        result = subprocess.run(
            probe_argv("client"),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            env=xpra_environment(DEFAULT_LOG_LEVEL),
            timeout=15,
            check=False,
        )
        capabilities = probe_result(result.returncode, result.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        capabilities = {"notifications": False, "render": False}
    for feature, available in capabilities.items():
        print(
            f"optional-local-{feature}: {'available' if available else 'unavailable'}"
        )
    if not capabilities["notifications"]:
        print(
            "elsewindow: warning: local notification delivery is unavailable. "
            f"On Debian/Ubuntu, install {NOTIFICATION_PACKAGES} and run a desktop "
            "notification service (for example dunst). Sessions continue without delivery.",
            file=sys.stderr,
        )
    if not capabilities["render"]:
        print(
            "elsewindow: warning: no accessible local DRM render device; H.264 "
            "connections fall back to RGB. Check GPU permissions and the system "
            "VA-API driver. Ordinary RGB sessions remain available.",
            file=sys.stderr,
        )
    _diagnose_quic(launcher)
    journal = Journal(DEFAULT_LOG_LEVEL, "client")
    try:
        journal.open()
    except (OSError, JournalError):
        print(
            "elsewindow: warning: local journald is unavailable. Install systemd "
            "and enable systemd-journald; terminal logging remains available.",
            file=sys.stderr,
        )
    finally:
        journal.close()
    print(
        "optional-remote-features: checked after SSH authentication and display startup"
    )


async def _run_with_signals(config: XpraConfig) -> int:
    session = XpraSession(config)
    loop = asyncio.get_running_loop()
    interrupted: asyncio.Future[int] = loop.create_future()

    def stop(exit_code: int) -> None:
        if not interrupted.done():
            interrupted.set_result(exit_code)

    installed: list[signal.Signals] = []
    for selected in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(selected, stop, 128 + selected)
        except NotImplementedError:
            continue
        installed.append(selected)

    run_task = asyncio.create_task(session.run())
    try:
        done, _pending = await asyncio.wait(
            {run_task, interrupted}, return_when=asyncio.FIRST_COMPLETED
        )
        if interrupted in done:
            run_task.cancel()
            with suppress(asyncio.CancelledError):
                await run_task
            return interrupted.result()
        return run_task.result()
    finally:
        if not interrupted.done():
            interrupted.cancel()
        for selected in installed:
            loop.remove_signal_handler(selected)


def main(argv: Sequence[str] | None = None) -> int:
    """Validate configuration, run one session, and return a stable exit code."""
    parser = build_parser()
    args, explicit = parse_arguments(parser, argv)
    if args.diagnose or args.prepare_xpra:
        # Aliased session inputs may be exported globally; only flags conflict.
        if explicit & SESSION_INPUTS or args.application:
            parser.error(
                "setup and diagnosis cannot be combined with session or application inputs"
            )
        if args.diagnose:
            return _diagnose(args.xpra_venv)
        try:
            xpra = shutil.which("xpra")
            if xpra is None:
                raise XpraRuntimeError(
                    "install the supported system Xpra packages first"
                )
            prepare(Path(xpra), args.xpra_venv)
        except (OSError, ValueError, XpraRuntimeError) as error:
            detail = (
                str(error)
                if isinstance(error, XpraRuntimeError)
                else "cannot prepare the local Xpra environment"
            )
            print(f"elsewindow: xpra_environment_unprepared: {detail}", file=sys.stderr)
            return 1
        print("Local Xpra Python environment is ready.")
        return 0
    if args.ssh_alias is None and args.host is None:
        parser.error("provide either --ssh-alias or --host")
    try:
        config = XpraConfig.from_namespace(args)
    except SSHError as error:
        journal = Journal(args.log_level, "client")
        journal.emit(PRIORITIES["error"], f"{error.code}: {error.message}")
        journal.close()
        parser.error(error.message)

    try:
        return asyncio.run(_run_with_signals(config))
    except KeyboardInterrupt:
        return 130
    except ReportedSSHError:
        return 1
    except SSHError as error:
        journal = Journal(config.log_level, "client")
        journal.emit(PRIORITIES["error"], f"{error.code}: {error.message}")
        journal.close()
        return 1
    except Exception as error:  # noqa: BLE001 - public diagnostics stay sanitized.
        journal = Journal(config.log_level, "client")
        journal.emit(PRIORITIES["error"], f"session_failed: {type(error).__name__}")
        journal.close()
        return 1
