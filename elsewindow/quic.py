# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Opt-in Xpra QUIC data plane: one policy for both hosts.

The client imports this module, and the owned SSH channels ship the same source
to the remote host as inert data. It uses only the standard library; only
``create_material`` imports ``cryptography``, a dependency of the remote
``python3-aioquic`` package, and it runs only on the remote host.
"""

from __future__ import annotations

import base64
import contextlib
import datetime
import hashlib
import ipaddress
import json
import os
import re
import socket
import stat
import sys
import time
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

TRANSPORTS = ("ssh", "quic")
DEFAULT_TRANSPORT = "ssh"
DEFAULT_PORTS = "14600-14615"
MIN_PORT = 1025
# Stay below the Linux ephemeral range, 32768-60999.
MAX_PORT = 32767
MAX_PORTS = 64
# 14500 is IANA's xpra port and the packaged system Xpra service's listener.
RESERVED_PORTS = frozenset({14500})
MAX_BINDS = 8
# Listening on every address is the reviewed default: TLS with a pinned
# certificate and a one-time secret protect the port.
ANY_IPV4 = "0.0.0.0"  # nosec B104
ANY_IPV6 = "::"
# A reserved name: it never resolves, and only the pinned certificate carries it.
SERVER_NAME = "quic.elsewindow.invalid"
# aioquic closes a connection after 60 s without packets and sends no keepalive.
PING_INTERVAL = 10
# Xpra's public exit status when a listener cannot be created.
SOCKET_CREATION_ERROR = 22
MINIMUM_AIOQUIC = (1, 2)
SECRET_BYTES = 32
# The one-time secret only has to outlive one QUIC handshake and authentication.
SECRET_LIFETIME = 120.0
CERTIFICATE_DAYS = 3650
MATERIAL_ROOT = "elsewindow-quic"
CERTIFICATE_NAME = "cert.pem"
KEY_NAME = "key.pem"
# A file name; the secret itself never enters source, argv or logs.
SECRET_NAME = "secret"  # nosec B105
# The creating process, so a later session can prune material of a dead owner.
OWNER_NAME = "owner"
MAX_CERTIFICATE_BYTES = 16 * 1024
IDENTITY = re.compile(r"[a-f0-9]{32,64}")
SERVER_OPTION_NAMES = (
    "--bind-quic",
    "--ssl-cert",
    "--ssl-key",
    "--quic-auth",
    "--http-scripts",
    "--pings",
)
CLIENT_OPTION_NAMES = (
    "--ssl-server-verify-mode",
    "--ssl-ca-certs",
    "--ssl-server-hostname",
    "--password-file",
    "--pings",
)
# Run by the local Xpra environment's Python; prints the aioquic version.
LOCAL_PROBE = "import aioquic, cryptography; print(aioquic.__version__)"
# Xpra client exit statuses that end an attach before it is confirmed.
CLIENT_FAILURES = {
    3: "quic_authentication_failed",
    4: "quic_authentication_failed",
    18: "quic_unreachable",
    19: "quic_certificate_rejected",
    28: "quic_authentication_failed",
}


def parse_ports(value: str) -> tuple[int, ...]:
    """Return the ordered UDP ports of ``PORT`` or ``FIRST-LAST``."""
    first, separator, last = value.partition("-")
    if not first.isdigit() or (separator and not last.isdigit()):
        raise ValueError("QUIC ports must be PORT or FIRST-LAST")
    start, end = int(first), int(last if separator else first)
    if not MIN_PORT <= start <= end <= MAX_PORT:
        raise ValueError(
            f"QUIC ports must be ascending within {MIN_PORT}-{MAX_PORT}, "
            "below the Linux ephemeral range"
        )
    ports = tuple(range(start, end + 1))
    if len(ports) > MAX_PORTS:
        raise ValueError(f"a QUIC port range is limited to {MAX_PORTS} ports")
    reserved = RESERVED_PORTS.intersection(ports)
    if reserved:
        raise ValueError(
            f"QUIC port {min(reserved)} is reserved for the system Xpra service"
        )
    return ports


def format_ports(ports: tuple[int, ...]) -> str:
    return str(ports[0]) if len(ports) == 1 else f"{ports[0]}-{ports[-1]}"


def parse_binds(values: Iterable[str]) -> tuple[str, ...]:
    """Validate literal bind addresses and return them in canonical form."""
    selected: list[str] = []
    for value in values:
        try:
            address = ipaddress.ip_address(value)
        except ValueError:
            raise ValueError(
                f"QUIC bind address must be a literal IPv4 or IPv6 address: {value!r}"
            ) from None
        if address.is_multicast or getattr(address, "scope_id", None):
            raise ValueError(
                f"QUIC bind address must be a unicast address without a scope: {value!r}"
            )
        if address.compressed in selected:
            raise ValueError(f"QUIC bind address is repeated: {value!r}")
        selected.append(address.compressed)
    if len(selected) > MAX_BINDS:
        raise ValueError(f"QUIC binds are limited to {MAX_BINDS} addresses")
    return tuple(selected)


def bind_plan(
    explicit: tuple[str, ...], ipv6: bool, bindv6only: bool
) -> tuple[str, ...]:
    """Bind the operator's addresses, or every IPv4 and IPv6 address."""
    if explicit:
        return explicit
    if not ipv6:
        return (ANY_IPV4,)
    # Xpra leaves IPV6_V6ONLY unset: one [::] socket is dual-stack unless the
    # host default makes IPv6 sockets IPv6-only.
    return (ANY_IPV4, ANY_IPV6) if bindv6only else (ANY_IPV6,)


def _host(address: str) -> str:
    return f"[{address}]" if ":" in address else address


def material_directory(runtime: str, identity: str) -> str:
    if not os.path.isabs(runtime) or IDENTITY.fullmatch(identity) is None:
        raise ValueError("invalid QUIC material location")
    return f"{runtime}/{MATERIAL_ROOT}/{identity}"


def server_options(
    binds: tuple[str, ...], port: int, directory: str
) -> tuple[str, ...]:
    """Return the listener, TLS, authentication and keepalive options."""
    # Per-bind auth is ignored for QUIC, so use the global QUIC authenticator.
    # A truthy retry value enables stateless retry; never pass "retry=no".
    return (
        *(f"--bind-quic={_host(address)}:{port},retry=yes" for address in binds),
        f"--ssl-cert={directory}/{CERTIFICATE_NAME}",
        f"--ssl-key={directory}/{KEY_NAME}",
        f"--quic-auth=file:filename={directory}/{SECRET_NAME}",
        "--http-scripts=off",
        f"--pings={PING_INTERVAL}",
    )


def client_options(certificate: Path, secret: Path) -> tuple[str, ...]:
    return (
        "--ssl-server-verify-mode=required",
        f"--ssl-ca-certs={certificate}",
        f"--ssl-server-hostname={SERVER_NAME}",
        f"--password-file={secret}",
        f"--pings={PING_INTERVAL}",
    )


def uri(host: str, port: int) -> str:
    return f"quic://{_host(host)}:{port}/"


def attempts(
    server: list[str], request: dict[str, Any], busy: set[int] | None = None
) -> Iterator[tuple[int, list[str]]]:
    """Yield each candidate port's complete server argv, skipping busy ports."""
    ports, binds = request["ports"], tuple(request["binds"])
    for port in ports:
        if port in (busy_udp_ports() if busy is None else busy):
            continue
        yield port, [*server, *server_options(binds, port, request["directory"])]


def certificate_sha256(pem: str) -> str:
    """Hash the DER bytes of one PEM certificate."""
    body = "".join(
        line
        for line in pem.strip().splitlines()
        if line and not line.startswith("-----")
    )
    return hashlib.sha256(base64.b64decode(body, validate=True)).hexdigest()


def parse_ssh_configuration(output: str) -> dict[str, str]:
    """Read the first value of each keyword printed by ``ssh -G``."""
    values: dict[str, str] = {}
    for line in output.splitlines():
        keyword, _separator, value = line.strip().partition(" ")
        if keyword and keyword.lower() not in values:
            values[keyword.lower()] = value.strip()
    return values


def connect_host(output: str) -> str | None:
    """Return the alias host name, or ``None`` when a proxy carries SSH."""
    values = parse_ssh_configuration(output)
    for keyword in ("proxyjump", "proxycommand"):
        if values.get(keyword, "none").lower() != "none":
            return None
    return values.get("hostname") or None


# Remote-host helpers. They never print or log a secret.


def _owned_directory(path: Path) -> Path:
    info = path.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
    ):
        raise PermissionError("QUIC material directory has unsafe ownership")
    return path


def runtime_root() -> Path:
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    if not runtime.is_absolute():
        raise PermissionError("the remote runtime directory is invalid")
    return _owned_directory(runtime)


def _proc_entries(proc: Path, protocol: str) -> Iterator[tuple[str, int, int]]:
    """Yield each socket's local address, port and owner from the kernel tables."""
    for family in (protocol, f"{protocol}6"):
        try:
            lines = (proc / "net" / family).read_text().splitlines()[1:]
        except FileNotFoundError:
            continue
        for line in lines:
            fields = line.split()
            if len(fields) < 10:
                continue
            address, _separator, port = fields[1].partition(":")
            raw = bytes.fromhex(address)
            # The kernel prints each 32-bit word in host (little-endian) order.
            native = b"".join(
                raw[index : index + 4][::-1] for index in range(0, len(raw), 4)
            )
            yield (
                ipaddress.ip_address(native).compressed,
                int(port, 16),
                int(fields[7]),
            )


def busy_udp_ports(proc: Path = Path("/proc")) -> set[int]:
    return {port for _address, port, _uid in _proc_entries(proc, "udp")}


def udp_sockets(port: int | None, proc: Path = Path("/proc")) -> list[list[Any]]:
    """Return this account's bound UDP sockets, on one port or on every port.

    The hardened Xpra server is not dumpable, so its descriptors cannot be read;
    the kernel's socket tables still name each socket's owner.
    """
    uid = os.getuid()
    return sorted(
        [address, bound]
        for address, bound, owner in _proc_entries(proc, "udp")
        if owner == uid and port in {None, bound}
    )


def host_facts(proc: Path = Path("/proc")) -> dict[str, Any]:
    """Report QUIC prerequisites and address facts of the remote host."""
    facts: dict[str, Any] = {"aioquic": None, "cryptography": False}
    try:
        import aioquic  # type: ignore[import-not-found, unused-ignore]

        facts["aioquic"] = str(aioquic.__version__)
    except (ImportError, AttributeError):
        pass
    try:
        import cryptography  # type: ignore[import-not-found, unused-ignore]  # noqa: F401
    except ImportError:
        pass
    else:
        facts["cryptography"] = True
    try:
        interfaces = (proc / "net/if_inet6").read_text().strip()
    except OSError:
        interfaces = ""
    ipv6 = bool(interfaces) and socket.has_ipv6
    try:
        bindv6only = (proc / "sys/net/ipv6/bindv6only").read_text().strip() == "1"
    except OSError:
        bindv6only = False
    runtime = runtime_root()
    prune_material(runtime, proc)
    facts.update(
        ipv6=ipv6,
        bindv6only=bindv6only,
        runtime=str(runtime),
        busy=sorted(busy_udp_ports(proc)),
    )
    return facts


def aioquic_supported(version: str | None) -> bool:
    if not version:
        return False
    parts = re.findall(r"\d+", version)[:2]
    return len(parts) == 2 and tuple(int(part) for part in parts) >= MINIMUM_AIOQUIC


def _write_private(path: Path, data: bytes) -> None:
    descriptor = os.open(
        path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600
    )
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(data)


def process_start(pid: int, proc: Path = Path("/proc")) -> str:
    """Return a process's start time, or "" when it no longer exists."""
    try:
        text = (proc / str(pid) / "stat").read_text()
    except (FileNotFoundError, ProcessLookupError):
        return ""
    fields = text[text.rfind(")") + 2 :].split()
    return "" if fields[0] == "Z" else fields[19]


def prune_material(runtime: Path, proc: Path = Path("/proc")) -> None:
    """Remove material whose recorded owner died without cleaning up."""
    root = runtime / MATERIAL_ROOT
    try:
        entries = list(root.iterdir()) if _owned_directory(root) else []
    except FileNotFoundError:
        return
    for directory in entries:
        if IDENTITY.fullmatch(directory.name) is None or directory.is_symlink():
            continue
        try:
            _owned_directory(directory)
            pid, start = (directory / OWNER_NAME).read_text().split()
            alive = process_start(int(pid), proc) == start
        except (OSError, ValueError):
            # Material is complete only once its owner is recorded.
            alive = time.time() - directory.lstat().st_mtime < SECRET_LIFETIME
        if not alive:
            remove_material(directory)


def remove_material(directory: Path) -> None:
    """Remove only the known files of one owned material directory."""
    for name in (SECRET_NAME, KEY_NAME, CERTIFICATE_NAME, OWNER_NAME):
        with contextlib.suppress(FileNotFoundError):
            (directory / name).unlink()
    for leftover in directory.glob(f".{SECRET_NAME}-*") if directory.is_dir() else ():
        with contextlib.suppress(FileNotFoundError):
            leftover.unlink()
    with contextlib.suppress(FileNotFoundError, OSError):
        directory.rmdir()


def create_material(directory: Path) -> str:
    """Create one session's private key and pinned self-signed certificate."""
    from cryptography import x509  # type: ignore[import-not-found, unused-ignore]
    from cryptography.hazmat.primitives import (  # type: ignore[import-not-found, unused-ignore]
        hashes,
        serialization,
    )
    from cryptography.hazmat.primitives.asymmetric import (  # type: ignore[import-not-found, unused-ignore]
        ec,
    )
    from cryptography.x509.oid import (  # type: ignore[import-not-found, unused-ignore]
        ExtendedKeyUsageOID,
        NameOID,
    )

    root = directory.parent
    root.mkdir(mode=0o700, exist_ok=True)
    _owned_directory(root)
    if directory.is_dir() and not directory.is_symlink():
        # A crashed owner may leave its material behind; never reuse it.
        _owned_directory(directory)
        remove_material(directory)
    directory.mkdir(mode=0o700)
    _owned_directory(directory)
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, SERVER_NAME)])
    now = datetime.datetime.now(datetime.UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=CERTIFICATE_DAYS))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(SERVER_NAME)]), False)
        # The pinned certificate is its own and only trust anchor.
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False)
        .sign(key, hashes.SHA256())
    )
    _write_private(
        directory / KEY_NAME,
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
    )
    pem = certificate.public_bytes(serialization.Encoding.PEM)
    _write_private(directory / CERTIFICATE_NAME, pem)
    owner = os.getpid()
    _write_private(directory / OWNER_NAME, f"{owner} {process_start(owner)}\n".encode())
    return certificate_sha256(pem.decode("ascii"))


def read_certificate(directory: Path) -> str:
    descriptor = os.open(
        directory / CERTIFICATE_NAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
    )
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise PermissionError("QUIC certificate has unsafe ownership")
        data = stream.read(MAX_CERTIFICATE_BYTES + 1)
    if len(data) > MAX_CERTIFICATE_BYTES:
        raise ValueError("QUIC certificate is too large")
    return data.decode("ascii")


def write_secret(directory: Path, secret: bytes) -> None:
    """Atomically replace the one-time secret; it never appears in argv."""
    if re.fullmatch(rb"[a-f0-9]{%d}" % (SECRET_BYTES * 2), secret) is None:
        raise ValueError("invalid QUIC secret")
    _owned_directory(directory)
    temporary = directory / f".{SECRET_NAME}-{os.getpid()}"
    with contextlib.suppress(FileNotFoundError):
        temporary.unlink()
    try:
        _write_private(temporary, secret)
        os.replace(temporary, directory / SECRET_NAME)
    finally:
        with contextlib.suppress(FileNotFoundError):
            temporary.unlink()


def remove_secret(directory: Path) -> None:
    with contextlib.suppress(FileNotFoundError):
        (directory / SECRET_NAME).unlink()


def expire_secret(directory: Path, lifetime: float = SECRET_LIFETIME) -> None:
    """Let the owning remote process drop a secret whose attach never finished."""
    with contextlib.suppress(FileNotFoundError):
        if time.time() - (directory / SECRET_NAME).lstat().st_mtime > lifetime:
            remove_secret(directory)


def main(arguments: list[str]) -> int:
    """Run one remote QUIC operation and print one JSON reply."""
    try:
        action, *values = arguments
        result: dict[str, Any]
        if action == "facts" and not values:
            result = host_facts()
        elif action == "inspect" and len(values) == 2:
            directory, port = values
            material = Path(directory)
            if material.parent != runtime_root() / MATERIAL_ROOT:
                raise ValueError("invalid QUIC material location")
            if not port.isdigit():
                raise ValueError("invalid QUIC port")
            result = {
                "udp": udp_sockets(int(port)),
                "certificate": read_certificate(_owned_directory(material)),
            }
        elif action in {"secret-write", "secret-remove"} and len(values) == 1:
            material = Path(values[0])
            if material.parent != runtime_root() / MATERIAL_ROOT:
                raise ValueError("invalid QUIC material location")
            if action == "secret-write":
                write_secret(material, sys.stdin.buffer.read(SECRET_BYTES * 2 + 1))
            else:
                remove_secret(material)
            result = {}
        else:
            raise ValueError("invalid QUIC operation")
    except (OSError, ValueError, UnicodeDecodeError):
        print(json.dumps({"error": "quic_operation_failed"}), flush=True)
        return 1
    print(json.dumps(result), flush=True)
    return 0
