# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Require equivalent builds to produce byte-identical release files.

The wheel and the source archive are built from two clean source trees. With
``--standalone`` the already built executable is built again as an account with
another umask would do it, and compared.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import sys
import tempfile
from pathlib import Path

if __package__:
    from . import build_standalone
    from .build_distributions import BuildError, build
else:
    import build_standalone
    from build_distributions import BuildError, build

ROOT = Path(__file__).resolve().parents[1]
ROOT_FILES = (
    ".version",
    "CHANGELOG.md",
    "LICENSE",
    "MANIFEST.in",
    "README.md",
    "pyproject.toml",
)


class ReproducibilityError(ValueError):
    """Equivalent clean trees produced different release bytes."""


def _copy_source(source: Path, destination: Path, *, mtime: int) -> None:
    destination.mkdir()
    for name in ROOT_FILES:
        shutil.copy2(source / name, destination / name)
    shutil.copytree(source / "elsewindow", destination / "elsewindow")
    for path in (destination, *destination.rglob("*")):
        os.utime(path, (mtime, mtime), follow_symlinks=False)


def verify(*, root: Path, python: Path, epoch: int) -> dict[str, str]:
    """Return exact output digests after two independent clean builds."""
    with tempfile.TemporaryDirectory(prefix="elsewindow-reproducible-") as raw:
        base = Path(raw)
        trees = (base / "first", base / "second")
        _copy_source(root, trees[0], mtime=epoch + 101)
        _copy_source(root, trees[1], mtime=epoch + 202)
        outputs: list[dict[str, bytes]] = []
        for tree in trees:
            wheel, sdist = build(
                root=tree, python=python, output=tree / "dist", epoch=epoch
            )
            outputs.append(
                {wheel.name: wheel.read_bytes(), sdist.name: sdist.read_bytes()}
            )
        if outputs[0] != outputs[1]:
            changed = sorted(
                name
                for name in set(outputs[0]) | set(outputs[1])
                if outputs[0].get(name) != outputs[1].get(name)
            )
            raise ReproducibilityError(
                "equivalent builds differ: " + ", ".join(changed)
            )
        return {
            name: hashlib.sha256(data).hexdigest()
            for name, data in sorted(outputs[0].items())
        }


def verify_standalone(
    *, root: Path, artifact: Path, wheels: tuple[Path, ...], epoch: int
) -> dict[str, str]:
    """Build the executable once more and compare it with the existing one."""
    architecture = build_standalone.standalone_architecture()
    record = root / ".artifacts" / f"standalone-provenance-{architecture}.json"
    provenance = record.read_bytes()
    first = artifact.read_bytes()
    umask = os.umask(0)
    os.umask(0o077 if umask & 0o077 != 0o077 else 0o022)
    try:
        repeated, _record = build_standalone.build(
            root=root,
            output=Path(".artifacts/standalone-repeated"),
            epoch=epoch,
            wheels=wheels,
        )
        second = repeated.read_bytes()
        repeated.unlink()
    finally:
        os.umask(umask)
        # The record belongs to the first executable.
        record.write_bytes(provenance)
    if first != second:
        raise ReproducibilityError(f"equivalent builds differ: {artifact.name}")
    return {artifact.name: hashlib.sha256(first).hexdigest()}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    selected = parser.add_mutually_exclusive_group(required=True)
    selected.add_argument("--python", type=Path)
    selected.add_argument("--standalone", type=Path)
    parser.add_argument("--wheels", type=Path, action="append", default=[])
    parser.add_argument("--epoch", type=int, required=True)
    arguments = parser.parse_args()
    root = arguments.root.resolve()
    try:
        if arguments.standalone is not None:
            digests = verify_standalone(
                root=root,
                artifact=arguments.standalone.resolve(),
                wheels=tuple(arguments.wheels),
                epoch=arguments.epoch,
            )
        else:
            digests = verify(
                root=root, python=arguments.python.absolute(), epoch=arguments.epoch
            )
    except (
        BuildError,
        OSError,
        ReproducibilityError,
        build_standalone.StandaloneBuildError,
    ) as error:
        print(f"reproducibility check failed: {error}", file=sys.stderr)
        return 1
    for name, digest in digests.items():
        print(f"{digest}  {name}")
    print("Equivalent builds produced byte-identical files")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
