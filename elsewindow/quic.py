# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Opt-in Xpra QUIC data plane: one policy for both hosts.

The client imports this module, and the owned SSH channels ship the same source
to the remote host as inert data. It uses only the standard library, and
``create_material`` runs the remote host's ``openssl``.
"""

from __future__ import annotations

import base64
import contextlib
import datetime
import fcntl
import hashlib
import ipaddress
import json
import os
import re
import socket
import stat
import subprocess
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
# Xpra's public exit status when a listener cannot be created, for any reason.
SOCKET_CREATION_ERROR = 22
# The remote relay's status when every candidate port was taken by another socket.
PORTS_EXHAUSTED = 75
# Outcomes a persistent service records when it ends before its listener is up.
OUTCOMES = frozenset({"quic_ports_exhausted", "quic_listener_failed"})
OPENSSL = "/usr/bin/openssl"
OPENSSL_TIMEOUT = 15.0
SECRET_BYTES = 32
# Seconds a pending one-time secret may exist: one QUIC handshake and
# authentication. The owning remote process removes an older one.
ATTACH_WINDOW = 120.0
# Trust comes from pinning, not from dates: never let clock skew between the
# hosts reject the pinned certificate.
CERTIFICATE_NOT_BEFORE = datetime.datetime(2000, 1, 1, tzinfo=datetime.UTC)
CERTIFICATE_DAYS = 3650
CERTIFICATE_TIME = "%Y%m%d%H%M%SZ"
# The pinned certificate is its own and only trust anchor.
CERTIFICATE_REQUEST = f"""\
[req]
prompt = no
distinguished_name = name
x509_extensions = extensions
[name]
CN = {SERVER_NAME}
[extensions]
subjectAltName = DNS:{SERVER_NAME}
basicConstraints = critical, CA:TRUE, pathlen:0
extendedKeyUsage = serverAuth
subjectKeyIdentifier = hash
"""
MATERIAL_ROOT = "elsewindow-quic"
SYSTEM_RUNTIME = Path("/run/user")
CERTIFICATE_NAME = "cert.pem"
KEY_NAME = "key.pem"
# A file name; the secret itself never enters source, argv or logs.
SECRET_NAME = "secret"  # nosec B105
# The creating process, so a later session can prune material of a dead owner.
OWNER_NAME = "owner"
OWNER_PARTIAL = ".owner"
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
# The environment of every Xpra process drops these: the reviewed transport is
# one reliable stream with Xpra's defaults.
XPRA_QUIC_VARIABLES = ("XPRA_QUIC_", "XPRA_MAX_DATAGRAM_FRAME_SIZE")
# The Xpra client's exit status when its connection ends without a disconnect.
CLIENT_CONNECTION_LOST = 1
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
    if re.fullmatch(r"[0-9]+", first) is None or (
        separator and re.fullmatch(r"[0-9]+", last) is None
    ):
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
    """Render ports as the PORT or FIRST-LAST range they came from, or a list."""
    if len(ports) == 1:
        return str(ports[0])
    if list(ports) == list(range(ports[0], ports[-1] + 1)):
        return f"{ports[0]}-{ports[-1]}"
    return ", ".join(str(port) for port in ports)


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


def bind_conflict(binds: tuple[str, ...], bindv6only: bool) -> str | None:
    """Name two addresses that cannot listen on one port together, if any.

    A wildcard address takes the port for its whole family, and a dual-stack
    ``::`` (``bindv6only=0``) takes it for IPv4 too.
    """
    for wildcard in (ANY_IPV4, ANY_IPV6):
        if wildcard not in binds:
            continue
        family = ipaddress.ip_address(wildcard).version
        for address in binds:
            version = ipaddress.ip_address(address).version
            if address != wildcard and (
                version == family or wildcard == ANY_IPV6 and not bindv6only
            ):
                return f"{_host(wildcard)} and {_host(address)}"
    return None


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


def material_name(directory: str | Path) -> bool:
    """Whether a path names one material directory in its owned root."""
    return IDENTITY.fullmatch(Path(directory).name) is not None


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


def lost_port(status: int | None, port: int, busy: set[int] | None = None) -> bool:
    """Whether Xpra failed only because another socket took its port.

    Xpra reports every listener failure with the same status. Retry with the
    next port only when the port is now bound by someone else; any other cause,
    such as an address the host lacks, must not walk the whole range.
    """
    return status == SOCKET_CREATION_ERROR and port in (
        busy_udp_ports() if busy is None else busy
    )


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


def material_roots() -> set[Path]:
    """Return where this account's listeners may keep their material.

    An ordinary session uses the runtime directory of its SSH command, and a
    persistent service always the one that systemd gave the account.
    """
    return {
        runtime_root() / MATERIAL_ROOT,
        SYSTEM_RUNTIME / str(os.getuid()) / MATERIAL_ROOT,
    }


def openssl_supported() -> bool:
    """Whether the host's openssl can set a certificate's validity period."""
    try:
        completed = subprocess.run(
            (OPENSSL, "req", "-help"),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=OPENSSL_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return b"-not_before" in completed.stdout


def _udp_entries(proc: Path) -> Iterator[tuple[str, int, int]]:
    """Yield each UDP socket's local address, port and owner from the kernel."""
    for family in ("udp", "udp6"):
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
    return {port for _address, port, _uid in _udp_entries(proc)}


def udp_sockets(port: int, proc: Path = Path("/proc")) -> list[list[Any]]:
    """Return this account's bound UDP sockets on one port.

    The hardened Xpra server is not dumpable, so its descriptors cannot be read;
    the kernel's socket tables still name each socket's owner.
    """
    uid = os.getuid()
    return sorted(
        [address, bound]
        for address, bound, owner in _udp_entries(proc)
        if owner == uid and bound == port
    )


def unusable_binds(binds: Iterable[str]) -> list[str]:
    """Return the literal addresses this host cannot listen on at all."""
    unusable = []
    for address in binds:
        family = socket.AF_INET6 if ":" in address else socket.AF_INET
        try:
            with socket.socket(family, socket.SOCK_DGRAM) as trial:
                trial.bind((address, 0))
        except OSError:
            unusable.append(address)
    return unusable


def host_facts(proc: Path = Path("/proc"), binds: Iterable[str] = ()) -> dict[str, Any]:
    """Report QUIC prerequisites, address facts, and unusable explicit binds."""
    facts: dict[str, Any] = {"openssl": openssl_supported()}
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
    for root in material_roots():
        prune_material(root, proc)
    facts.update(
        ipv6=ipv6,
        bindv6only=bindv6only,
        runtime=str(runtime),
        busy=sorted(busy_udp_ports(proc)),
        unusable=unusable_binds(binds),
    )
    return facts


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


def prune_material(root: Path, proc: Path = Path("/proc")) -> None:
    """Remove material whose recorded owner died without cleaning up."""
    try:
        entries = list(root.iterdir()) if _owned_directory(root) else []
    except FileNotFoundError:
        return
    for directory in entries:
        if IDENTITY.fullmatch(directory.name) is None or directory.is_symlink():
            continue
        try:
            _owned_directory(directory)
        except FileNotFoundError:
            continue  # its owner removed it meanwhile
        except PermissionError:
            continue  # not owned material: never touch it
        try:
            pid, start = (directory / OWNER_NAME).read_text().split()
            alive = process_start(int(pid), proc) == start
        except FileNotFoundError:
            # Not complete yet while its owner is still writing it.
            try:
                alive = time.time() - directory.lstat().st_mtime < ATTACH_WINDOW
            except FileNotFoundError:
                continue
        except (OSError, ValueError):
            alive = False
        if not alive:
            remove_material(directory)


def remove_material(directory: Path) -> None:
    """Remove only the known files of one owned material directory."""
    for name in (SECRET_NAME, KEY_NAME, CERTIFICATE_NAME, OWNER_NAME, OWNER_PARTIAL):
        with contextlib.suppress(FileNotFoundError):
            (directory / name).unlink()
    for leftover in directory.glob(f".{SECRET_NAME}-*") if directory.is_dir() else ():
        with contextlib.suppress(FileNotFoundError):
            leftover.unlink()
    with contextlib.suppress(FileNotFoundError, OSError):
        directory.rmdir()


def create_material(directory: Path) -> str:
    """Create one session's private key and pinned self-signed certificate.

    A failure leaves nothing behind and never touches a refused directory.
    """
    root = directory.parent
    root.mkdir(mode=0o700, exist_ok=True)
    _owned_directory(root)
    if directory.is_dir() and not directory.is_symlink():
        # A crashed owner may leave its material behind; never reuse it.
        _owned_directory(directory)
        remove_material(directory)
    directory.mkdir(mode=0o700)
    try:
        _owned_directory(directory)
        return _fill_material(directory)
    except BaseException:
        remove_material(directory)
        raise


def _fill_material(directory: Path) -> str:
    # The complete owner record comes first, so another session never takes the
    # new material for abandoned.
    owner = os.getpid()
    record = f"{owner} {process_start(owner)}\n".encode()
    _write_private(directory / OWNER_PARTIAL, record)
    os.replace(directory / OWNER_PARTIAL, directory / OWNER_NAME)
    now = datetime.datetime.now(datetime.UTC)
    # openssl creates its files itself, so both exist with private modes first.
    _write_private(directory / KEY_NAME, b"")
    _write_private(directory / CERTIFICATE_NAME, b"")
    try:
        subprocess.run(
            (
                OPENSSL,
                "req",
                "-x509",
                "-config",
                "/dev/stdin",
                "-newkey",
                "ec",
                "-pkeyopt",
                "ec_paramgen_curve:P-256",
                "-noenc",
                "-sha256",
                "-not_before",
                CERTIFICATE_NOT_BEFORE.strftime(CERTIFICATE_TIME),
                "-not_after",
                (now + datetime.timedelta(days=CERTIFICATE_DAYS)).strftime(
                    CERTIFICATE_TIME
                ),
                "-keyout",
                str(directory / KEY_NAME),
                "-out",
                str(directory / CERTIFICATE_NAME),
            ),
            input=CERTIFICATE_REQUEST.encode("ascii"),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=OPENSSL_TIMEOUT,
            check=True,
        )
    except subprocess.SubprocessError:
        raise ValueError("openssl cannot create the QUIC certificate") from None
    return certificate_sha256(read_certificate(directory))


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


def _valid_secret(secret: bytes) -> bytes:
    if re.fullmatch(rb"[a-f0-9]{%d}" % (SECRET_BYTES * 2), secret) is None:
        raise ValueError("invalid QUIC secret")
    return secret


@contextlib.contextmanager
def _locked(directory: Path) -> Iterator[None]:
    """Serialize the changes of one listener's secret between processes."""
    descriptor = os.open(
        directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    )
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def write_secret(directory: Path, secret: bytes) -> None:
    """Publish this attach's one-time secret, replacing any pending one.

    The secret never appears in argv and is published complete by a rename.
    The newest attach wins, as Xpra's newest client replaces an older one: an
    attach that lost its SSH master can never block the next one.
    """
    _valid_secret(secret)
    _owned_directory(directory)
    temporary = directory / f".{SECRET_NAME}-{os.getpid()}"
    with contextlib.suppress(FileNotFoundError):
        temporary.unlink()
    try:
        _write_private(temporary, secret)
        with _locked(directory):
            os.replace(temporary, directory / SECRET_NAME)
    finally:
        with contextlib.suppress(FileNotFoundError):
            temporary.unlink()


def remove_secret(directory: Path, secret: bytes | None = None) -> None:
    """Remove the pending secret, only if it is this attach's own when given."""
    path = directory / SECRET_NAME
    with contextlib.suppress(FileNotFoundError), _locked(directory):
        if secret is not None:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
            with os.fdopen(descriptor, "rb") as stream:
                if stream.read(SECRET_BYTES * 2 + 1) != _valid_secret(secret):
                    return
        path.unlink()


def expire_secret(directory: Path, lifetime: float = ATTACH_WINDOW) -> None:
    """Let the owning remote process drop a secret whose attach never finished."""
    path = directory / SECRET_NAME

    def expired() -> bool:
        return time.time() - path.lstat().st_mtime > lifetime

    with contextlib.suppress(FileNotFoundError):
        if expired():
            with _locked(directory):
                # A newer attach may have published its secret meanwhile.
                if expired():
                    path.unlink()


def _material(value: str) -> Path:
    material = Path(value)
    if material.parent not in material_roots() or not material_name(material):
        raise ValueError("invalid QUIC material location")
    return _owned_directory(material)


def main(arguments: list[str]) -> int:
    """Run one remote QUIC operation and print one JSON reply."""
    try:
        action, *values = arguments
        result: dict[str, Any]
        if action == "facts" and len(values) <= 1:
            binds = json.loads(values[0]) if values else []
            if not isinstance(binds, list) or list(parse_binds(binds)) != binds:
                raise ValueError("invalid QUIC binds")
            result = host_facts(binds=binds)
        elif action == "inspect" and len(values) == 2:
            directory, port = values
            if re.fullmatch(r"[0-9]+", port) is None:
                raise ValueError("invalid QUIC port")
            result = {
                "udp": udp_sockets(int(port)),
                "certificate": read_certificate(_material(directory)),
            }
        elif action == "secret-write" and len(values) == 1:
            material = _material(values[0])
            secret = sys.stdin.buffer.read(SECRET_BYTES * 2 + 1)
            write_secret(material, secret)
            result = {}
        elif action == "secret-remove" and len(values) == 1:
            secret = sys.stdin.buffer.read(SECRET_BYTES * 2 + 1)
            result = {}
            try:
                material = _material(values[0])
            except FileNotFoundError:
                # The stopped server already removed its material and secret.
                material = None
            if material is not None:
                remove_secret(material, secret)
        else:
            raise ValueError("invalid QUIC operation")
    except (OSError, ValueError, UnicodeDecodeError):
        print(json.dumps({"error": "quic_operation_failed"}), flush=True)
        return 1
    print(json.dumps(result), flush=True)
    return 0
