# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Focused evidence for archive, checksum, and standalone helpers."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import tarfile
import zipfile
from pathlib import Path

import pytest

from tools import smoke_distribution
from tools.build_standalone import (
    StandaloneBuildError,
    current,
    fetch,
    load_inputs,
    pack,
    source_digest,
    standalone_architecture,
    standalone_name,
)
from tools.checksums import ChecksumError, expected_names, write
from tools.checksums import verify as verify_checksums
from tools.normalize_sdist import normalize as normalize_sdist
from tools.normalize_wheel import normalize as normalize_wheel


def test_dependency_wheel_selection_follows_current_project_pin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(smoke_distribution, "ROOT", tmp_path)
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    project = tmp_path / "pyproject.toml"
    for version in ("42.3.7", "43.0rc1"):
        project.write_text(f'[project]\ndependencies = ["ssh-wrapper=={version}"]\n')
        wheel = wheels / f"ssh_wrapper-{version}-py3-none-any.whl"
        wheel.touch()
        assert smoke_distribution._dependency_wheel(wheels) == wheel
    project.write_text('[project]\ndependencies = ["ssh-wrapper==44.0"]\n')
    with pytest.raises(smoke_distribution.SmokeError, match="pyproject.toml"):
        smoke_distribution._dependency_wheel(wheels)


def _sdist(path: Path, *, timestamp: int, owner: int, user: str | None = None) -> None:
    user = user or str(owner)
    with (
        path.open("wb") as raw,
        gzip.GzipFile(
            filename="source", mode="wb", fileobj=raw, mtime=timestamp
        ) as compressed,
        tarfile.open(fileobj=compressed, mode="w", format=tarfile.PAX_FORMAT) as target,
    ):
        directory = tarfile.TarInfo("package/")
        directory.type = tarfile.DIRTYPE
        directory.mode = 0o775
        directory.mtime = timestamp
        directory.uid = directory.gid = owner
        directory.uname = user
        directory.gname = str(owner)
        directory.pax_headers = {"mtime": f"{timestamp}.25"}
        target.addfile(directory)
        data = b"same contents\n"
        member = tarfile.TarInfo("package/module.py")
        member.mode = 0o664
        member.size = len(data)
        member.mtime = timestamp
        member.uid = member.gid = owner
        member.uname = user
        member.gname = str(owner)
        target.addfile(member, io.BytesIO(data))


def _wheel(
    path: Path, *, timestamp: tuple[int, int, int, int, int, int], mode: int
) -> None:
    with zipfile.ZipFile(path, mode="w") as archive:
        item = zipfile.ZipInfo("package/module.py", timestamp)
        item.create_system = 3
        item.external_attr = mode << 16
        archive.writestr(item, b"same contents\n")


def test_normalization_makes_equivalent_archives_byte_identical(tmp_path: Path) -> None:
    epoch = 1_600_000_000
    first_sdist = tmp_path / "first.tar.gz"
    second_sdist = tmp_path / "second.tar.gz"
    _sdist(first_sdist, timestamp=1_700_000_001, owner=1000)
    _sdist(second_sdist, timestamp=1_800_000_002, owner=2000)
    normalize_sdist(first_sdist, epoch=epoch)
    normalize_sdist(second_sdist, epoch=epoch)
    assert first_sdist.read_bytes() == second_sdist.read_bytes()

    first_wheel = tmp_path / "first.whl"
    second_wheel = tmp_path / "second.whl"
    _wheel(first_wheel, timestamp=(2025, 1, 1, 0, 0, 0), mode=0o664)
    _wheel(second_wheel, timestamp=(2026, 2, 2, 2, 2, 2), mode=0o600)
    normalize_wheel(first_wheel, epoch=epoch)
    normalize_wheel(second_wheel, epoch=epoch)
    assert first_wheel.read_bytes() == second_wheel.read_bytes()


def test_sdist_normalization_drops_builder_identity_pax_records(
    tmp_path: Path,
) -> None:
    epoch = 1_600_000_000
    ordinary = tmp_path / "ordinary.tar.gz"
    directory_account = tmp_path / "directory-user.tar.gz"
    _sdist(ordinary, timestamp=1_700_000_001, owner=1000)
    # Large IDs and long names are stored as PAX records, which take priority
    # over the ordinary header fields when the archive is read.
    _sdist(
        directory_account,
        timestamp=1_700_000_001,
        owner=1_234_567_890,
        user="first.last.with-a-long-directory-name@corp.example.com",
    )
    with tarfile.open(directory_account, mode="r:gz") as archive:
        assert {"uid", "gid", "uname"} <= set(archive.getmembers()[1].pax_headers)
    normalize_sdist(ordinary, epoch=epoch)
    normalize_sdist(directory_account, epoch=epoch)
    assert ordinary.read_bytes() == directory_account.read_bytes()
    with tarfile.open(directory_account, mode="r:gz") as archive:
        for member in archive.getmembers():
            assert member.pax_headers == {}
            assert member.uid == member.gid == 0
            assert member.uname == member.gname == ""


def test_normalizers_reject_pre_zip_epoch(tmp_path: Path) -> None:
    sdist = tmp_path / "package.tar.gz"
    wheel = tmp_path / "package.whl"
    _sdist(sdist, timestamp=1_700_000_001, owner=1000)
    _wheel(wheel, timestamp=(2025, 1, 1, 0, 0, 0), mode=0o644)
    with pytest.raises(ValueError, match="1980"):
        normalize_sdist(sdist, epoch=1)
    with pytest.raises(ValueError, match="1980"):
        normalize_wheel(wheel, epoch=1)


def test_checksum_inventory_is_exact_and_self_verifying(tmp_path: Path) -> None:
    version = "1.2.3"
    for name in expected_names(version):
        (tmp_path / name).write_bytes(name.encode())
    output = write(tmp_path, version=version)
    verify_checksums(tmp_path, version=version)
    first = output.read_bytes()
    write(tmp_path, version=version)
    assert output.read_bytes() == first
    (tmp_path / "unexpected").write_bytes(b"unexpected")
    with pytest.raises(ChecksumError, match="inventory"):
        write(tmp_path, version=version)


@pytest.mark.parametrize(
    ("machine", "expected"),
    (
        ("x86_64", "amd64"),
        ("AMD64", "amd64"),
        # arm64: disabled until the Xpra fork publishes arm64 standalone builds.
        # ("aarch64", "arm64"),
        # ("ARM64", "arm64"),
    ),
)
def test_standalone_architecture_and_linux_names(machine: str, expected: str) -> None:
    assert standalone_architecture(machine) == expected
    assert standalone_name("linux", machine) == f"elsewindow-linux-{expected}"


def test_standalone_rejects_foreign_platforms_and_architectures() -> None:
    with pytest.raises(StandaloneBuildError, match="unsupported standalone target"):
        standalone_name("win32", "x86_64")
    with pytest.raises(
        StandaloneBuildError, match="unsupported standalone architecture"
    ):
        standalone_architecture("mips64")


def _inputs(root: Path, **changes: str) -> None:
    pin = {
        "version": "1.0",
        "url": "https://example.invalid/input",
        "sha256": "a" * 64,
    } | changes
    tables = "".join(
        f"[amd64.{name}]\n"
        + "".join(f"{key} = {json.dumps(value)}\n" for key, value in pin.items())
        for name in ("python", "scie_jump")
    )
    path = root / "tools/standalone/inputs.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"schema = 1\n{tables}", encoding="utf-8")


def test_standalone_inputs_must_be_pinned(tmp_path: Path) -> None:
    _inputs(tmp_path)
    assert set(load_inputs(tmp_path, "amd64")) == {"python", "scie_jump"}
    with pytest.raises(StandaloneBuildError, match="no standalone inputs"):
        load_inputs(tmp_path, "arm64")
    for changes in ({"url": "http://example.invalid/x"}, {"sha256": "latest"}):
        _inputs(tmp_path, **changes)
        with pytest.raises(StandaloneBuildError, match="not pinned"):
            load_inputs(tmp_path, "amd64")


def test_a_cached_standalone_input_is_reused_only_while_exact(tmp_path: Path) -> None:
    data = b"interpreter"
    pin = {
        "version": "1.0",
        "url": "https://localhost:1/missing",
        "sha256": hashlib.sha256(data).hexdigest(),
    }
    cached = tmp_path / pin["sha256"]
    cached.write_bytes(data)
    assert fetch(pin, tmp_path) == cached
    cached.write_bytes(b"damaged")
    with pytest.raises(StandaloneBuildError, match="cannot download"):
        fetch(pin, tmp_path)
    assert not cached.exists()


def test_the_standalone_payload_depends_only_on_its_content(tmp_path: Path) -> None:
    packed = []
    for name, order, mode in (("first", "ab", 0o644), ("second", "ba", 0o600)):
        tree = tmp_path / name
        tree.mkdir()
        for item in order:
            (tree / item).write_text(item, encoding="utf-8")
            (tree / item).chmod(mode)
        (tree / "empty").mkdir(mode=0o755 if mode == 0o644 else 0o700)
        payload = tmp_path / f"{name}.tar.gz"
        pack(tree, payload, 1_600_000_000)
        packed.append(payload.read_bytes())
    assert packed[0] == packed[1]


def _checkout(root: Path) -> Path:
    """Create the maintained inputs of a build and one matching result."""
    _inputs(root)
    for name in (
        ".version",
        "pyproject.toml",
        "uv.lock",
        "README.md",
        "LICENSE",
        "MANIFEST.in",
        "tools/build_distributions.py",
        "tools/normalize_wheel.py",
        "tools/runtime_dependency.py",
        "tools/build_standalone.py",
        "tools/standalone/sitecustomize.py",
        "tools/standalone/licenses/part.txt",
        "elsewindow/cli.py",
    ):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{name}\n", encoding="utf-8")
    artifact = root / "dist/elsewindow-linux-amd64"
    artifact.parent.mkdir()
    artifact.write_text('#!/bin/sh\nprintf "<%s>\\n" "$@"\n', encoding="utf-8")
    artifact.chmod(0o755)
    provenance = root / ".artifacts/standalone-provenance-amd64.json"
    provenance.parent.mkdir()
    provenance.write_text(
        json.dumps(
            {
                "source_sha256": source_digest(root),
                "artifact": {
                    "sha256": hashlib.sha256(artifact.read_bytes()).hexdigest()
                },
            }
        ),
        encoding="utf-8",
    )
    return artifact


@pytest.mark.parametrize(
    "changed",
    (
        "elsewindow/cli.py",
        "README.md",
        "tools/standalone/licenses/part.txt",
        # Another executable of the same size.
        "dist/elsewindow-linux-amd64",
    ),
)
def test_only_a_build_of_the_current_sources_is_selected(
    tmp_path: Path, changed: str
) -> None:
    with pytest.raises(StandaloneBuildError, match="not built; run: make standalone"):
        current(tmp_path)
    artifact = _checkout(tmp_path)
    assert current(tmp_path) == artifact
    path = tmp_path / changed
    path.write_text(path.read_text(encoding="utf-8").swapcase(), encoding="utf-8")
    with pytest.raises(StandaloneBuildError, match="stale; run: make standalone"):
        current(tmp_path)
