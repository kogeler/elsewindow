# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Private unit-test journal and hermetic Xpra dependency locks.

Logging goes to a private real Unix socket, never the host journal. The shipped
Xpra locks are exported from uv.lock only when the product is built, so unit
tests use small fixture locks in the same exported format instead.
"""

from __future__ import annotations

import hashlib
import socket
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from elsewindow import journal, xpra_runtime

FIXTURE_LOCKS = {
    "LOCK_PATH": {"pyopengl": "3.1.10", "pyopengl-accelerate": "3.1.10"},
    "BUILD_LOCK_PATH": {"cython": "3.3.2", "numpy": "2.5.5", "setuptools": "84.2.1"},
}


def fixture_lock(path: Path, pins: dict[str, str]) -> Path:
    """Write a hashed requirement set in the exported uv format."""
    lines = [
        xpra_runtime.UV_EXPORT_HEADER.decode().rstrip("\n"),
        f"#    uv export --only-group fixture --output-file {path.name}",
    ]
    for name, version in pins.items():
        digests = [
            hashlib.sha256(f"{name}-{version}-{kind}".encode()).hexdigest()
            for kind in ("wheel", "sdist")
        ]
        lines.append(f"{name}=={version} \\")
        lines.append(f"    --hash=sha256:{digests[0]} \\")
        lines.append(f"    --hash=sha256:{digests[1]}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def xpra_locks(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> dict[str, Path]:
    directory = tmp_path_factory.mktemp("xpra-locks")
    paths: dict[str, Path] = {}
    for attribute, pins in FIXTURE_LOCKS.items():
        name = getattr(xpra_runtime, attribute).name
        paths[attribute] = fixture_lock(directory / name, pins)
        monkeypatch.setattr(xpra_runtime, attribute, paths[attribute])
    return paths


@pytest.fixture(autouse=True)
def private_journal(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Iterator[list[bytes]]:
    path = str(tmp_path_factory.mktemp("journal") / "journal-native.sock")
    records: list[bytes] = []
    stopping = threading.Event()
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as channel:
        channel.bind(path)
        channel.settimeout(0.05)

        def receive() -> None:
            while not stopping.is_set():
                try:
                    records.append(channel.recv(65536))
                except TimeoutError:
                    continue

        worker = threading.Thread(target=receive)
        worker.start()
        monkeypatch.setattr(journal, "JOURNAL_SOCKET", path)
        try:
            yield records
        finally:
            stopping.set()
            worker.join()
