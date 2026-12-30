# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Validated immutable configuration for one remote Xpra session."""

from __future__ import annotations

import argparse
import math
import os
from dataclasses import dataclass
from pathlib import Path

from ssh_wrapper.connection import ConnectionSpec, resolve_program, validate_ssh_host
from ssh_wrapper.errors import SSHError

from . import live_config, quic
from .audio import VARIABLES as AUDIO_VARIABLES
from .container import LXC, PODMAN, ContainerSpec
from .desktop import validate_application_environment
from .journal import (
    DEFAULT_LOG_LEVEL,
    LOG_LEVELS,
    XPRA_DIRECTORY,
    XPRA_NAME,
    xpra_directory,
    xpra_path,
)
from .xpra_release import LATEST, OFF, release_version

DEFAULT_CONNECT_TIMEOUT = 120.0
DEFAULT_READY_TIMEOUT = 45.0
DEFAULT_PROBE_TIMEOUT = 8.0
DEFAULT_POLL_INTERVAL = 1.0
DEFAULT_HEARTBEAT_INTERVAL = 10.0
DEFAULT_LEASE_TIMEOUT = 45.0
DEFAULT_GRACE_TIMEOUT = 5.0
MIN_TIMEOUT = 0.1
MAX_TIMEOUT = 900.0
MAX_APPLICATION_ARGUMENTS = 256
MAX_APPLICATION_BYTES = 16 * 1024
DEFAULT_CLIPBOARD_POLICY = "both"
SUPPORTED_CLIPBOARD_POLICIES = ("off", "to-server", "both")
DEFAULT_ENCODING_PROFILE = live_config.DEFAULT_ENCODING_PROFILE
DEFAULT_NETWORK_PROFILE = live_config.load_network_profiles()[0]
SUPPORTED_ENCODING_PROFILES = live_config.encoding_profile_names()
SUPPORTED_NETWORK_PROFILES = live_config.network_profile_names()


def _bounded_float(name: str, value: float, minimum: float = MIN_TIMEOUT) -> float:
    if not math.isfinite(value) or not minimum <= value <= MAX_TIMEOUT:
        raise SSHError(
            "invalid_configuration",
            f"{name} must be between {minimum:g} and {MAX_TIMEOUT:g} seconds",
        )
    return value


def parse_upgrade(value: str) -> str:
    """Accept the newest release, the version of one release, or no upgrade."""
    return value if value in {LATEST, OFF} else release_version(value)


def _application_environment(entries: list[str] | None) -> tuple[tuple[str, str], ...]:
    values: dict[str, str] = {}
    try:
        for entry in entries or ():
            name, separator, value = entry.partition("=")
            validate_application_environment({name: value})
            if not separator:
                if name not in os.environ:
                    raise SSHError(
                        "invalid_application_environment",
                        f"local environment variable {name} is not set",
                    )
                value = os.environ[name]
            values[name] = value
        return tuple(validate_application_environment(values).items())
    except ValueError as error:
        raise SSHError("invalid_application_environment", str(error)) from error


@dataclass(frozen=True, slots=True)
class XpraConfig:
    """All startup policy for one independently owned GUI session."""

    connection: ConnectionSpec | ContainerSpec
    application: tuple[str, ...]
    encoding_profile: str
    network_profile: str
    clipboard: str
    connect_timeout: float
    ready_timeout: float
    probe_timeout: float
    poll_interval: float
    heartbeat_interval: float
    lease_timeout: float
    grace_timeout: float
    ssh_path: Path
    false_path: Path
    xpra_path: Path
    client_xpra_directory: str = XPRA_DIRECTORY
    server_xpra_directory: str = XPRA_DIRECTORY
    xpra_upgrade: str | None = None
    log_level: str = DEFAULT_LOG_LEVEL
    persistent: bool = False
    application_environment: tuple[tuple[str, str], ...] = ()
    transport: str = quic.DEFAULT_TRANSPORT
    quic_ports: tuple[int, ...] = quic.parse_ports(quic.DEFAULT_PORTS)
    quic_binds: tuple[str, ...] = ()
    quic_host: str | None = None
    audio: bool = False

    @classmethod
    def from_namespace(cls, args: argparse.Namespace) -> XpraConfig:
        """Validate parsed arguments and resolve required local executables."""
        connection: ConnectionSpec | ContainerSpec
        containers = [
            (runtime, name)
            for runtime, name in ((PODMAN, args.podman), (LXC, args.lxc))
            if name is not None
        ]
        if containers:
            if (
                len(containers) > 1
                or args.ssh_alias is not None
                or args.host is not None
                or args.port != 22
            ):
                raise SSHError(
                    "invalid_connection",
                    "a container cannot be combined with another container, an SSH "
                    "host, or a port",
                )
            if args.transport == "quic":
                raise SSHError(
                    "invalid_connection",
                    "a container has its own local data path; QUIC needs an SSH host, "
                    "so use --transport=ssh",
                )
            if args.audio:
                raise SSHError(
                    "invalid_connection",
                    "--audio travels through SSH and does not support containers; "
                    "use --no-audio",
                )
            try:
                connection = ContainerSpec(*containers[0], args.user)
            except ValueError as error:
                raise SSHError("invalid_connection", str(error)) from error
        elif args.ssh_alias is not None:
            if args.host is not None or args.user is not None or args.port != 22:
                raise SSHError(
                    "invalid_connection",
                    "ssh alias cannot be combined with host, user, or a direct port",
                )
            connection = ConnectionSpec.from_alias(args.ssh_alias)
        else:
            if args.host is None or args.user is None:
                raise SSHError(
                    "invalid_connection",
                    "provide a container, an ssh alias, or both host and user",
                )
            connection = ConnectionSpec.from_direct(args.host, args.user, args.port)

        application = tuple(args.application)
        if application and application[0] == "--":
            application = application[1:]
        if not application or not application[0]:
            raise SSHError(
                "invalid_application", "provide an application argv after --"
            )
        if len(application) > MAX_APPLICATION_ARGUMENTS:
            raise SSHError(
                "invalid_application",
                f"application argv is limited to {MAX_APPLICATION_ARGUMENTS} items",
            )
        if any("\x00" in item for item in application):
            raise SSHError("invalid_application", "application argv contains a NUL")
        if (
            sum(len(item.encode("utf-8")) for item in application)
            > MAX_APPLICATION_BYTES
        ):
            raise SSHError(
                "invalid_application",
                f"application argv is limited to {MAX_APPLICATION_BYTES} UTF-8 bytes",
            )
        application_environment = _application_environment(args.env)
        taken = AUDIO_VARIABLES.intersection(dict(application_environment))
        if args.audio and taken:
            raise SSHError(
                "invalid_application_environment",
                f"--audio itself sets {' and '.join(sorted(taken))}; remove it from "
                "--env, or do without --audio",
            )
        if args.encoding_profile not in SUPPORTED_ENCODING_PROFILES:
            raise SSHError(
                "invalid_configuration",
                "encoding profile must be one of: "
                f"{', '.join(SUPPORTED_ENCODING_PROFILES)}",
            )
        if args.network_profile not in SUPPORTED_NETWORK_PROFILES:
            raise SSHError(
                "invalid_configuration",
                "network profile must be one of: "
                f"{', '.join(SUPPORTED_NETWORK_PROFILES)}",
            )
        if args.clipboard not in SUPPORTED_CLIPBOARD_POLICIES:
            raise SSHError(
                "invalid_configuration",
                "clipboard policy must be one of: "
                f"{', '.join(SUPPORTED_CLIPBOARD_POLICIES)}",
            )
        if args.log_level not in LOG_LEVELS:
            raise SSHError("invalid_configuration", "the log level is invalid")
        if args.transport not in quic.TRANSPORTS:
            raise SSHError(
                "invalid_configuration",
                f"transport must be one of: {', '.join(quic.TRANSPORTS)}",
            )
        # QUIC settings are validated even for SSH, where they stay unused, so
        # globally exported aliases fail early instead of on a later switch.
        try:
            quic_ports = (
                args.quic_ports
                if isinstance(args.quic_ports, tuple)
                else quic.parse_ports(args.quic_ports)
            )
            quic_binds = quic.parse_binds(args.quic_bind or ())
            if args.quic_host is not None and "%" in args.quic_host:
                raise ValueError("a scoped IPv6 address cannot be reached over QUIC")
            quic_host = (
                None if args.quic_host is None else validate_ssh_host(args.quic_host)
            )
        except (SSHError, ValueError) as error:
            raise SSHError(
                "invalid_configuration",
                error.message if isinstance(error, SSHError) else str(error),
            ) from error
        try:
            client_xpra = xpra_directory(args.client_xpra_dir)
            server_xpra = xpra_directory(args.server_xpra_dir)
            xpra_upgrade = (
                None
                if args.xpra_upgrade in {None, OFF}
                else parse_upgrade(args.xpra_upgrade)
            )
            local_executable = xpra_path(f"{client_xpra}/{XPRA_NAME}")
        except (ValueError, OSError) as error:
            raise SSHError("invalid_configuration", f"Xpra: {error}") from error
        heartbeat_interval = _bounded_float(
            "heartbeat interval", args.heartbeat_interval
        )
        lease_timeout = _bounded_float("lease timeout", args.lease_timeout)
        if lease_timeout <= heartbeat_interval * 2:
            raise SSHError(
                "invalid_configuration",
                "lease timeout must be greater than twice the heartbeat interval",
            )
        return cls(
            connection=connection,
            application=application,
            encoding_profile=args.encoding_profile,
            network_profile=args.network_profile,
            clipboard=args.clipboard,
            connect_timeout=_bounded_float("connect timeout", args.connect_timeout),
            ready_timeout=_bounded_float("ready timeout", args.ready_timeout),
            probe_timeout=_bounded_float("probe timeout", args.probe_timeout),
            poll_interval=_bounded_float("poll interval", args.poll_interval),
            heartbeat_interval=heartbeat_interval,
            lease_timeout=lease_timeout,
            grace_timeout=_bounded_float("cleanup grace", args.cleanup_grace),
            ssh_path=resolve_program("ssh"),
            false_path=resolve_program("false"),
            xpra_path=local_executable,
            client_xpra_directory=client_xpra,
            server_xpra_directory=server_xpra,
            xpra_upgrade=xpra_upgrade,
            log_level=args.log_level,
            persistent=args.persistent,
            application_environment=application_environment,
            transport=args.transport,
            quic_ports=quic_ports,
            quic_binds=quic_binds,
            quic_host=quic_host,
            audio=args.audio,
        )

    @property
    def server_xpra(self) -> str:
        """Return the location that the remote account resolves itself."""
        return f"{self.server_xpra_directory}/{XPRA_NAME}"

    @property
    def authority_uri(self) -> str:
        """Return the SSH URI prefix consumed by the local Xpra client."""
        connection = self.connection
        if isinstance(connection, ContainerSpec):
            # Only a label: the wrapper already knows its container.
            return f"ssh://{connection.runtime}"
        if connection.ssh_alias is not None:
            authority = connection.ssh_alias
        else:
            assert connection.host is not None
            assert connection.user is not None
            assert connection.port is not None
            host = f"[{connection.host}]" if ":" in connection.host else connection.host
            authority = f"{connection.user}@{host}:{connection.port}"
        return f"ssh://{authority}"
