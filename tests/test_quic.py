# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""QUIC listener policy and the remote helpers that enforce it."""

from __future__ import annotations

import json
import os
import socket
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest
from aioquic.tls import AlertBadCertificate, verify_certificate
from cryptography import x509
from cryptography.hazmat.primitives.asymmetric import ec

from elsewindow import journal, quic


@pytest.mark.parametrize(
    ("value", "expected"),
    (
        ("14600-14615", tuple(range(14600, 14616))),
        ("14600", (14600,)),
        ("1025-1088", tuple(range(1025, 1089))),
        ("32767", (32767,)),
    ),
)
def test_port_ranges(value: str, expected: tuple[int, ...]) -> None:
    assert quic.parse_ports(value) == expected
    assert quic.parse_ports(quic.format_ports(expected)) == expected


@pytest.mark.parametrize(
    ("value", "reason"),
    (
        ("", "PORT or FIRST-LAST"),
        ("+14600", "PORT or FIRST-LAST"),
        ("14600-", "PORT or FIRST-LAST"),
        ("14600 - 14601", "PORT or FIRST-LAST"),
        ("14615-14600", "ascending"),
        ("1024", "ascending"),
        ("32768", "ascending"),
        ("1025-1089", "limited to 64"),
        ("14490-14510", "reserved"),
    ),
)
def test_invalid_port_ranges(value: str, reason: str) -> None:
    with pytest.raises(ValueError, match=reason):
        quic.parse_ports(value)


def test_bind_addresses_are_canonical_literals() -> None:
    assert quic.parse_binds(["0:0::0", "192.0.2.10", "2001:DB8::1"]) == (
        "::",
        "192.0.2.10",
        "2001:db8::1",
    )
    assert quic.parse_binds([]) == ()
    for invalid, reason in (
        (["host.example"], "literal"),
        (["ff02::1"], "unicast"),
        (["224.0.0.1"], "unicast"),
        (["fe80::1%eth0"], "scope"),
        (["::", "0::0"], "repeated"),
        ([f"192.0.2.{index}" for index in range(9)], "limited"),
    ):
        with pytest.raises(ValueError, match=reason):
            quic.parse_binds(invalid)


@pytest.mark.parametrize(
    ("explicit", "ipv6", "bindv6only", "expected"),
    (
        ((), True, False, ("::",)),
        ((), True, True, ("0.0.0.0", "::")),
        ((), False, False, ("0.0.0.0",)),
        ((), False, True, ("0.0.0.0",)),
        (("192.0.2.1",), True, False, ("192.0.2.1",)),
    ),
)
def test_bind_plan(
    explicit: tuple[str, ...], ipv6: bool, bindv6only: bool, expected: tuple[str, ...]
) -> None:
    assert quic.bind_plan(explicit, ipv6, bindv6only) == expected


def test_server_and_client_options() -> None:
    options = quic.server_options(("0.0.0.0", "::"), 14601, "/run/user/1/q/a")
    assert options == (
        "--bind-quic=0.0.0.0:14601,retry=yes",
        "--bind-quic=[::]:14601,retry=yes",
        "--ssl-cert=/run/user/1/q/a/cert.pem",
        "--ssl-key=/run/user/1/q/a/key.pem",
        "--quic-auth=file:filename=/run/user/1/q/a/secret",
        "--http-scripts=off",
        f"--pings={quic.PING_INTERVAL}",
    )
    assert {option.partition("=")[0] for option in options} == set(
        quic.SERVER_OPTION_NAMES
    )
    client = quic.client_options(Path("/local/cert.pem"), Path("/local/secret"))
    assert "--ssl-server-verify-mode=required" in client
    assert f"--ssl-server-hostname={quic.SERVER_NAME}" in client
    assert {option.partition("=")[0] for option in client} == set(
        quic.CLIENT_OPTION_NAMES
    )
    assert quic.uri("2001:db8::1", 14600) == "quic://[2001:db8::1]:14600/"
    assert quic.uri("host.example", 14600) == "quic://host.example:14600/"
    assert quic.material_directory("/run/user/1", "a" * 32).endswith(
        f"/{quic.MATERIAL_ROOT}/{'a' * 32}"
    )
    for runtime, identity in (("relative", "a" * 32), ("/run", "../x")):
        with pytest.raises(ValueError):
            quic.material_directory(runtime, identity)


def test_attempts_skip_busy_ports_and_keep_the_server_prefix() -> None:
    request = {"ports": [14600, 14601, 14602], "binds": ["::"], "directory": "/m"}
    selected = list(quic.attempts(["xpra", "seamless"], request, busy={14600}))
    assert [port for port, _argv in selected] == [14601, 14602]
    assert selected[0][1][:3] == [
        "xpra",
        "seamless",
        "--bind-quic=[::]:14601,retry=yes",
    ]


@pytest.mark.parametrize(
    ("output", "expected"),
    (
        ("user desk\nhostname workstation.example\nport 22\n", "workstation.example"),
        ("hostname 192.0.2.7\nproxyjump none\nproxycommand none\n", "192.0.2.7"),
        ("hostname target\nproxyjump bastion\n", None),
        ("hostname target\nproxycommand nc %h %p\n", None),
        ("HostName first\nhostname second\n", "first"),
        ("port 22\n", None),
    ),
)
def test_connect_host_from_ssh_configuration(output: str, expected: str | None) -> None:
    assert quic.connect_host(output) == expected


@pytest.fixture
def runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "runtime"
    directory.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(directory))
    return directory


def test_material_is_private_pinned_and_accepted_by_aioquic(runtime: Path) -> None:
    directory = runtime / quic.MATERIAL_ROOT / ("a" * 32)
    digest = quic.create_material(directory)
    loaded = x509.load_pem_x509_certificate(quic.read_certificate(directory).encode())
    # Clock skew between the hosts never makes the pinned certificate invalid.
    assert loaded.not_valid_before_utc == quic.CERTIFICATE_NOT_BEFORE
    assert stat.S_IMODE(directory.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    for name in (quic.KEY_NAME, quic.CERTIFICATE_NAME):
        assert stat.S_IMODE((directory / name).stat().st_mode) == 0o600
    pem = quic.read_certificate(directory)
    assert quic.certificate_sha256(pem) == digest
    certificate = x509.load_pem_x509_certificate(pem.encode())
    assert isinstance(certificate.public_key(), ec.EllipticCurvePublicKey)
    assert certificate.public_key().curve.name == "secp256r1"
    names = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName)
    assert names.value.get_values_for_type(x509.DNSName) == [quic.SERVER_NAME]
    cafile = str(directory / quic.CERTIFICATE_NAME)
    verify_certificate(certificate, server_name=quic.SERVER_NAME, cafile=cafile)
    with pytest.raises(AlertBadCertificate):
        verify_certificate(certificate, server_name="other.invalid", cafile=cafile)

    # A leftover directory from a crashed owner is replaced, never reused.
    assert quic.create_material(directory) != digest
    quic.remove_material(directory)
    assert not directory.exists()
    quic.remove_material(directory)


def test_material_of_a_dead_owner_is_pruned_and_a_live_one_kept(
    runtime: Path,
) -> None:
    root = runtime / quic.MATERIAL_ROOT
    live = root / ("1" * 32)
    quic.create_material(live)
    assert (live / quic.OWNER_NAME).read_text().split()[0] == str(os.getpid())
    dead = root / ("2" * 32)
    quic.create_material(dead)
    (dead / quic.OWNER_NAME).unlink()
    (dead / quic.OWNER_NAME).write_text(f"{os.getpid()} 0\n")
    unrecorded = root / ("3" * 32)
    unrecorded.mkdir(mode=0o700)
    stale = root / ("4" * 32)
    stale.mkdir(mode=0o700)
    old = time.time() - quic.ATTACH_WINDOW - 1
    os.utime(stale, (old, old))
    unrelated = root / "not-material"
    unrelated.mkdir(mode=0o700)
    # Material whose ownership check fails is never touched.
    unsafe = root / ("5" * 32)
    unsafe.mkdir(mode=0o755)
    (unsafe / quic.OWNER_NAME).write_text("1 0\n")
    quic.prune_material(root)
    assert live.is_dir() and unrecorded.is_dir() and unrelated.is_dir()
    assert (unsafe / quic.OWNER_NAME).exists()
    assert not dead.exists() and not stale.exists()
    quic.prune_material(runtime / "missing")


def test_failed_material_leaves_nothing_and_a_refused_directory_stays(
    runtime: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = runtime / quic.MATERIAL_ROOT / ("6" * 32)
    monkeypatch.setattr(quic, "OPENSSL", "/usr/bin/false")
    with pytest.raises(ValueError, match="cannot create"):
        quic.create_material(directory)
    assert not directory.exists()
    monkeypatch.setattr(quic, "OPENSSL", str(runtime / "missing"))
    assert quic.openssl_supported() is False
    with pytest.raises(OSError):
        quic.create_material(directory)
    assert not directory.exists()
    directory.mkdir(mode=0o755)
    (directory / quic.KEY_NAME).write_text("foreign")
    with pytest.raises(PermissionError):
        quic.create_material(directory)
    assert (directory / quic.KEY_NAME).read_text() == "foreign"


def test_new_material_names_its_owner_before_anything_else(
    runtime: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = runtime / quic.MATERIAL_ROOT / ("7" * 32)
    real = subprocess.run

    def pruned_meanwhile(*arguments: object, **options: object) -> object:
        quic.prune_material(directory.parent)
        return real(*arguments, **options)  # type: ignore[call-overload]

    monkeypatch.setattr(quic.subprocess, "run", pruned_meanwhile)
    digest = quic.create_material(directory)
    assert quic.certificate_sha256(quic.read_certificate(directory)) == digest


def test_expiry_keeps_a_secret_published_while_it_waits(
    runtime: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = runtime / quic.MATERIAL_ROOT / ("8" * 32)
    quic.create_material(directory)
    quic.write_secret(directory, b"a" * 64)
    path = directory / quic.SECRET_NAME
    old = time.time() - quic.ATTACH_WINDOW - 1
    os.utime(path, (old, old))
    real = quic._locked

    def replaced_first(locked: Path) -> object:
        monkeypatch.setattr(quic, "_locked", real)
        quic.write_secret(locked, b"b" * 64)
        return real(locked)

    monkeypatch.setattr(quic, "_locked", replaced_first)
    quic.expire_secret(directory)
    assert path.read_bytes() == b"b" * 64


def test_operations_reach_the_material_of_a_persistent_service(
    runtime: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    system = tmp_path / "system"
    root = system / str(os.getuid()) / quic.MATERIAL_ROOT
    root.parent.mkdir(parents=True, mode=0o700)
    monkeypatch.setattr(quic, "SYSTEM_RUNTIME", system)
    assert quic.material_roots() == {runtime / quic.MATERIAL_ROOT, root}
    directory = root / ("9" * 32)
    quic.create_material(directory)
    assert quic._material(str(directory)) == directory


def test_the_newest_secret_is_published_whole_and_removed_only_by_its_owner(
    runtime: Path,
) -> None:
    directory = runtime / quic.MATERIAL_ROOT / ("b" * 32)
    directory.mkdir(parents=True, mode=0o700)
    first, second = b"c" * 64, b"d" * 64
    quic.write_secret(directory, first)
    path = directory / quic.SECRET_NAME
    assert path.read_bytes() == first
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    # A newer attach replaces a pending secret, even one whose attach lost
    # its SSH master and can no longer remove it.
    quic.write_secret(directory, second)
    assert path.read_bytes() == second
    for invalid in (b"", b"c" * 63, b"C" * 64, b"c" * 65):
        with pytest.raises(ValueError):
            quic.write_secret(directory, invalid)
    assert sorted(item.name for item in directory.iterdir()) == [quic.SECRET_NAME]
    # The replaced attach's cleanup leaves the newer secret alone.
    quic.remove_secret(directory, first)
    assert path.read_bytes() == second
    quic.remove_secret(directory, second)
    assert not path.exists()
    quic.write_secret(directory, first)
    quic.expire_secret(directory)
    assert path.exists()
    old = time.time() - quic.ATTACH_WINDOW - 1
    os.utime(path, (old, old))
    quic.expire_secret(directory)
    assert not path.exists()
    quic.expire_secret(directory)
    quic.remove_secret(directory)


def test_address_rules() -> None:
    assert quic.format_ports((14600,)) == "14600"
    assert quic.format_ports((14600, 14601, 14602)) == "14600-14602"
    assert quic.format_ports((14600, 14602)) == "14600, 14602"
    with pytest.raises(ValueError):
        quic.parse_ports("\u0661\u0664\u0666\u0660\u0660")
    assert quic.bind_conflict(("0.0.0.0", "::"), bindv6only=False) == "[::] and 0.0.0.0"
    assert quic.bind_conflict(("0.0.0.0", "::"), bindv6only=True) is None
    assert quic.bind_conflict(("::", "192.0.2.1"), bindv6only=False)
    assert quic.bind_conflict(("::", "192.0.2.1"), bindv6only=True) is None
    assert quic.bind_conflict(("0.0.0.0", "192.0.2.1"), bindv6only=True)
    assert quic.bind_conflict(("::", "2001:db8::1"), bindv6only=True)
    assert quic.bind_conflict(("192.0.2.1", "2001:db8::1"), bindv6only=False) is None
    assert quic.unusable_binds(["127.0.0.1"]) == []
    assert quic.unusable_binds(["192.0.2.123"]) == ["192.0.2.123"]
    assert quic.lost_port(quic.SOCKET_CREATION_ERROR, 14600, busy={14600})
    assert not quic.lost_port(quic.SOCKET_CREATION_ERROR, 14600, busy=set())
    assert not quic.lost_port(1, 14600, busy={14600})


def test_xpra_environment_drops_quic_tuning(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XPRA_QUIC_DATAGRAM_PACKET_TYPES", "draw")
    monkeypatch.setenv("XPRA_MAX_DATAGRAM_FRAME_SIZE", "1200")
    environment = journal.xpra_environment("warning")
    assert not any(name.startswith(quic.XPRA_QUIC_VARIABLES) for name in environment)


def _proc(root: Path) -> Path:
    """A fixture /proc: this account's sockets and another account's socket."""
    net = root / "net"
    net.mkdir(parents=True)
    uid, other = os.getuid(), os.getuid() + 1
    header = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
    row = "{0}: {1} 00000000:0000 07 00000000:00000000 00:00000000 00000000 {2:5}        0 {3} 2\n"
    (net / "udp").write_text(
        header
        + row.format(1, "00000000:3908", uid, 101)
        + row.format(2, "0100007F:0035", other, 900)
    )
    zero = "0" * 32
    (net / "udp6").write_text(
        header
        + row.format(1, f"{zero}:3908", uid, 102)
        + row.format(2, "B80D0120000000000000000001000000:3909", uid, 103)
        + row.format(3, f"{zero}:390A", other, 104)
    )
    (net / "if_inet6").write_text(
        "00000000000000000000000000000001 01 80 10 80       lo\n"
    )
    (root / "sys/net/ipv6").mkdir(parents=True)
    (root / "sys/net/ipv6/bindv6only").write_text("1\n")
    return root


def test_kernel_socket_tables_report_owned_listeners_and_busy_ports(
    tmp_path: Path, runtime: Path
) -> None:
    proc = _proc(tmp_path / "proc")
    assert quic.busy_udp_ports(proc) == {0x3908, 0x3909, 0x390A, 0x35}
    assert quic.udp_sockets(0x3908, proc) == [["0.0.0.0", 0x3908], ["::", 0x3908]]
    assert quic.udp_sockets(0x3909, proc) == [["2001:db8::1", 0x3909]]
    assert quic.udp_sockets(0x390A, proc) == []
    facts = quic.host_facts(proc, binds=["127.0.0.1", "192.0.2.123"])
    assert facts["unusable"] == ["192.0.2.123"]
    assert facts["ipv6"] is socket.has_ipv6
    assert facts["bindv6only"] is True
    assert facts["runtime"] == str(runtime)
    assert facts["busy"] == sorted({0x3908, 0x3909, 0x390A, 0x35})
    assert facts["openssl"] is True
    (proc / "net/if_inet6").write_text("")
    assert quic.host_facts(proc)["ipv6"] is False


def _remote(*arguments: str, data: bytes = b"") -> tuple[int, dict[str, object]]:
    main = "from elsewindow.quic import main\nraise SystemExit(main(sys.argv[2:]))"
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            journal.REMOTE_LOADER,
            journal.remote_source(main),
            *arguments,
        ],
        input=data,
        capture_output=True,
        env=os.environ.copy(),
        timeout=30,
        check=False,
    )
    return result.returncode, json.loads(result.stdout)


def test_remote_operations_are_confined_to_owned_material(
    runtime: Path, tmp_path: Path
) -> None:
    status, facts = _remote("facts")
    assert status == 0 and facts["runtime"] == str(runtime)
    directory = runtime / quic.MATERIAL_ROOT / ("e" * 32)
    quic.create_material(directory)
    assert _remote("secret-write", str(directory), data=b"e" * 64) == (0, {})
    assert _remote("secret-write", str(directory), data=b"f" * 64) == (0, {})
    assert (directory / quic.SECRET_NAME).read_bytes() == b"f" * 64
    assert _remote("secret-remove", str(directory), data=b"e" * 64) == (0, {})
    assert (directory / quic.SECRET_NAME).exists()
    assert _remote("secret-remove", str(directory), data=b"f" * 64) == (0, {})
    assert not (directory / quic.SECRET_NAME).exists()
    # A stopped server's material is gone, and its secret with it.
    gone = directory.parent / ("d" * 32)
    assert _remote("secret-remove", str(gone), data=b"f" * 64) == (0, {})
    status, facts = _remote("facts", json.dumps(["127.0.0.1", "192.0.2.123"]))
    assert status == 0 and facts["unusable"] == ["192.0.2.123"]
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as bound:
        bound.bind(("127.0.0.1", 0))
        port = bound.getsockname()[1]
        status, reply = _remote("inspect", str(directory), str(port))
    assert status == 0
    assert reply == {
        "udp": [["127.0.0.1", port]],
        "certificate": quic.read_certificate(directory),
    }
    outside = tmp_path / quic.MATERIAL_ROOT / ("e" * 32)
    failure = (1, {"error": "quic_operation_failed"})
    assert _remote("secret-write", str(outside), data=b"f" * 64) == failure
    assert _remote("secret-remove", str(outside), data=b"f" * 64) == failure
    assert _remote("inspect", str(outside), "14600") == failure
    assert _remote("inspect", str(directory), "-1") == failure
    assert _remote("inspect", str(directory.parent / ".."), "14600") == failure
    assert _remote("facts", json.dumps(["host.example"])) == failure
    assert _remote("facts", json.dumps(["0:0::0"])) == failure
    assert _remote("secret-write", str(directory), data=b"short") == failure
    assert _remote("unknown") == failure
