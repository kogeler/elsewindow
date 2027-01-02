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
from dataclasses import replace
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as distribution_version
from importlib.resources import files
from typing import Any, NoReturn

from ssh_wrapper.connection import validate_ssh_host, validate_ssh_user
from ssh_wrapper.errors import SSHError

from . import __version__, xpra_host
from .config import (
    DEFAULT_CLIPBOARD_POLICY,
    DEFAULT_CONNECT_TIMEOUT,
    DEFAULT_ENCODING_PROFILE,
    DEFAULT_NETWORK_PROFILE,
    DEFAULT_READY_TIMEOUT,
    MAX_TIMEOUT,
    MIN_TIMEOUT,
    SUPPORTED_CLIPBOARD_POLICIES,
    SUPPORTED_ENCODING_PROFILES,
    SUPPORTED_NETWORK_PROFILES,
    XpraConfig,
    parse_ssh,
    parse_upgrade,
)
from .container import DOCKER, PODMAN, TITLES, validate_container
from .container_guard import LXC
from .container_options import validate_image, validate_option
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
    XPRA_DIRECTORY,
    Journal,
    JournalError,
    xpra_directory,
    xpra_environment,
)
from .provision import usable_build
from .quic import (
    DEFAULT_PORTS,
    DEFAULT_TRANSPORT,
    TRANSPORTS,
    parse_binds,
    parse_ports,
)
from .session import (
    XPRA_START_TIMEOUT,
    ReportedSSHError,
    XpraSession,
    build_xpra_command_argv,
)
from .xpra_release import LATEST

ALIAS_PREFIX = "ELSEWINDOW_"
# Commands and the application argv are not operator parameters.
COMMANDS = frozenset({"help", "version", "diagnose"})
# The options that describe one remote host. Naming another host on the command
# line drops the aliases of the whole group, so they never mix with it.
AUTHORITY = frozenset({"ssh", "podman", "docker", "lxc"})
TARGET = frozenset(
    {
        *AUTHORITY,
        "image",
        "rm",
        "container_option",
        "user",
        "port",
        "quic_host",
        "quic_bind",
        "server_xpra_dir",
    }
)
SESSION_INPUTS = TARGET | {"env", "xpra_upgrade"}
# The one documented alias separator of each repeatable flag.
LIST_SEPARATORS = {"container_option": "\n", "env": "\n", "quic_bind": ","}
BOOLEAN_ALIAS_VALUES = {
    "true": True,
    "yes": True,
    "1": True,
    "false": False,
    "no": False,
    "0": False,
}
# What earlier releases called the SSH host.
REPLACED = {"--ssh-alias": "--ssh NAME", "--host": "--ssh USER@HOST"}
REPLACED_ALIASES = ("ELSEWINDOW_SSH_ALIAS", "ELSEWINDOW_HOST")
_UNSET = object()
ALIASES_EPILOG = (
    "Every option except --help, --version and --diagnose can come "
    "from its environment alias: ELSEWINDOW_ followed by the long option "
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
        except ValueError as error:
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


def _container(runtime: str) -> Callable[[str], str]:
    """Accept a name, or none at all for a new container."""
    return lambda raw: validate_container(runtime, raw) if raw else raw


def _ssh(raw: str) -> str:
    parse_ssh(raw)
    return raw


SECONDS = _checked(_seconds, "duration")


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        """Name the new form of an option that no longer exists."""
        kind, _separator, words = message.partition("unrecognized arguments: ")
        if not kind:
            for word in words.split():
                if (new := REPLACED.get(word.partition("=")[0])) is not None:
                    message += f"; use {new}"
        if message.endswith("--container-option: expected one argument"):
            message += "; write --container-option=--NAME=VALUE"
        super().error(message)


def build_parser() -> argparse.ArgumentParser:
    """Build the public command-line contract."""
    parser = _Parser(
        prog="elsewindow",
        description=(
            "Run or resume a GUI application of an SSH host or of a local container "
            "through Xpra."
        ),
        epilog=ALIASES_EPILOG,
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )
    parser.add_argument(
        "--diagnose",
        action="store_true",
        help="report bundled versions, profile digests, and local prerequisites",
    )
    authority = parser.add_mutually_exclusive_group()
    authority.add_argument(
        "--ssh",
        type=_checked(_ssh, "SSH host"),
        metavar="[USER@]HOST",
        help="SSH host: a name of your OpenSSH settings, or USER@HOST",
    )
    for runtime in (PODMAN, DOCKER, LXC):
        authority.add_argument(
            f"--{runtime}",
            nargs="?",
            const="",
            type=_checked(_container(runtime), "container"),
            metavar="NAME",
            help=f"local {TITLES[runtime]} container; a stopped one is started and "
            "stopped again. With --image the name is optional",
        )
    parser.add_argument(
        "--image",
        type=_checked(validate_image, "image"),
        metavar="IMAGE",
        help="create a new container from this image and stop it at the end",
    )
    parser.add_argument(
        "--rm",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="remove the container that --image creates at the end",
    )
    parser.add_argument(
        "--container-option",
        action="append",
        type=_checked(validate_option, "container option"),
        metavar="OPTION",
        help="option of the container system for --image, such as "
        "--container-option=--memory=4g; repeat for several",
    )
    parser.add_argument(
        "--user",
        type=_checked(validate_ssh_user, "account"),
        help="account of the container that runs the application",
    )
    parser.add_argument(
        "--port",
        type=_checked(_port, "SSH port"),
        default=22,
        help="SSH port of USER@HOST (default: %(default)s)",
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
        help="host the client connects to over QUIC (default: the SSH host or its OpenSSH HostName)",
    )
    parser.add_argument(
        "--audio",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="play the application's sound here; gives the remote account the whole local sound server, including the microphone",
    )
    parser.add_argument(
        "--shared-memory",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="pass the pixels of a local container through shared memory, without the encoding profile; LXD attaches one file for a moment (default: on)",
    )
    parser.add_argument(
        "--client-xpra-dir",
        type=_checked(xpra_directory, "Xpra directory"),
        metavar="DIRECTORY",
        default=XPRA_DIRECTORY,
        help="directory of the standalone Xpra on this host (default: %(default)s)",
    )
    parser.add_argument(
        "--server-xpra-dir",
        type=_checked(xpra_directory, "Xpra directory"),
        metavar="DIRECTORY",
        default=XPRA_DIRECTORY,
        help="directory of the standalone Xpra on the remote host; quote a leading ~ (default: %(default)s)",
    )
    parser.add_argument(
        "--xpra-upgrade",
        nargs="?",
        const=LATEST,
        type=_checked(parse_upgrade, "Xpra release"),
        metavar="VERSION",
        help="put this Xpra release on both hosts; without a version, the newest one; off overrides the environment",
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
    ):
        parser.add_argument(option, type=SECONDS, default=default, metavar="SECONDS")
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
    command = bool(getattr(args, "diagnose", False))
    for alias, action in aliases.items():
        if action.dest in explicit:
            continue
        raw = environment.get(alias)
        if (
            raw is None
            or action.dest in TARGET
            and explicit & AUTHORITY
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


def _diagnose(directory: str) -> int:
    """Report immutable bundled inputs and actionable host prerequisites."""
    from .live_config import LIVE_CLI_PATH, NETWORK_PROFILES_PATH

    failed = False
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
        ("audio.py", files("elsewindow").joinpath("audio.py")),
        ("xpra_host.py", files("elsewindow").joinpath("xpra_host.py")),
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
    for command in ("ssh", "false"):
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
    failed = not _diagnose_xpra(directory) or failed
    if not failed:
        _diagnose_optional()
    return int(failed)


def _diagnose_xpra(directory: str) -> bool:
    """Report this host's Xpra and system packages, and start that Xpra once."""
    try:
        state = xpra_host.state("client", directory)
    except (OSError, xpra_host.HostError) as error:
        print(f"elsewindow: xpra_failed: {error}", file=sys.stderr)
        return False
    if state["missing"]:
        print(
            "elsewindow: missing_dependency: Xpra needs these system packages, "
            "which a session offers to install: " + " ".join(state["missing"]),
            file=sys.stderr,
        )
    build = usable_build(state)
    if build is None:
        print("xpra: not installed; the next session installs it")
        return not state["missing"]
    executable = state["path"]
    print(f"xpra: {executable}")
    print(f"xpra-release: {build['version']}")
    version = ""
    try:
        result = subprocess.run(
            build_xpra_command_argv("client", "version", executable),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            env=xpra_environment(DEFAULT_LOG_LEVEL),
            # The first start of a release unpacks it once.
            timeout=XPRA_START_TIMEOUT,
            check=False,
        )
        if result.returncode == 0:
            version = result.stdout.decode("utf-8", errors="replace").strip()
    except (OSError, subprocess.TimeoutExpired):
        pass
    if not version:
        print("elsewindow: xpra_failed: Xpra does not start", file=sys.stderr)
        return False
    print(f"xpra-version: {version.splitlines()[-1]}")
    return not state["missing"]


def _diagnose_optional() -> None:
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
        capabilities = {"notifications": False, "render": False, "video": True}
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
    if not capabilities["video"]:
        print(
            "elsewindow: warning: the Xpra build for this architecture has no "
            "hardware video; H.264 connections fall back to RGB.",
            file=sys.stderr,
        )
    elif not capabilities["render"]:
        print(
            "elsewindow: warning: no accessible local DRM render device; H.264 "
            "connections fall back to RGB. Check GPU permissions and the system "
            "VA-API driver. Ordinary RGB sessions remain available.",
            file=sys.stderr,
        )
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
    if args.diagnose:
        # Aliased session inputs may be exported globally; only flags conflict.
        if explicit & SESSION_INPUTS or args.application:
            parser.error(
                "diagnosis cannot be combined with session or application inputs"
            )
        return _diagnose(args.client_xpra_dir)
    if all(getattr(args, name) is None for name in AUTHORITY):
        old = [name for name in REPLACED_ALIASES if name in os.environ]
        parser.error(
            "provide one of --ssh, --podman, --docker or --lxc"
            + (f"; ELSEWINDOW_SSH replaces {' and '.join(old)}" if old else "")
        )
    try:
        config = replace(
            XpraConfig.from_namespace(args),
            audio_by_alias=args.audio and "audio" not in explicit,
        )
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
