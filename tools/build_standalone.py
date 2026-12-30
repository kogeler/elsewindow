# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Build one native Linux Elsewindow executable with its own Python.

A pinned python-build-standalone interpreter, the built Elsewindow wheel and
the locked ssh-wrapper wheel become one plain directory tree. scie-jump packs
it into one file, which unpacks itself once into ``~/.cache/elsewindow`` and
runs from there. Equal inputs give equal bytes. Standard library only.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import http.client
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tomllib
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools.install_xpra_release import retry_transient
from tools.runtime_dependency import runtime_version

INPUTS = Path("tools/standalone/inputs.toml")
STARTUP = Path("tools/standalone/sitecustomize.py")
# The licence texts of the parts that ship none of their own.
LICENSES = Path("tools/standalone/licenses")
DOWNLOADS = Path(".artifacts/standalone-inputs")
CACHE_BASE = "~/.cache/elsewindow"
PAYLOAD = "elsewindow.tar.gz"
ARCHITECTURES = {
    "amd64": "amd64",
    "x86_64": "amd64",
    "aarch64": "arm64",
    "arm64": "arm64",
}
SHA256 = re.compile(r"[0-9a-f]{64}")
MAX_DOWNLOAD = 256 * 1024 * 1024
# Parts of the interpreter that Elsewindow never uses.
UNUSED = (
    "include",
    "share",
    "lib/pkgconfig",
    "lib/libpython3.so",
    "lib/*tcl*",
    "lib/*tk*",
    "lib/thread*",
    "lib/python3.*/config-*",
    "lib/python3.*/ensurepip",
    "lib/python3.*/idlelib",
    "lib/python3.*/lib-dynload/_tkinter*",
    "lib/python3.*/site-packages/pip",
    "lib/python3.*/site-packages/pip-*",
    "lib/python3.*/test",
    "lib/python3.*/tkinter",
    "lib/python3.*/turtledemo",
)


class StandaloneBuildError(RuntimeError):
    """The standalone build target, inputs or output are invalid."""


def standalone_architecture(machine: str = platform.machine()) -> str:
    """Map a native Linux machine identifier to the public artifact name."""
    architecture = ARCHITECTURES.get(machine.casefold())
    if architecture is None:
        raise StandaloneBuildError(f"unsupported standalone architecture: {machine}")
    return architecture


def standalone_name(
    system: str = sys.platform, machine: str = platform.machine()
) -> str:
    """Return the only valid artifact name for a native target."""
    architecture = standalone_architecture(machine)
    if system != "linux":
        raise StandaloneBuildError(
            f"unsupported standalone target: {system}/{architecture}"
        )
    return f"elsewindow-linux-{architecture}"


def source_digest(root: Path) -> str:
    """Identify every maintained file that decides the executable's bytes."""
    digest = hashlib.sha256()
    paths = [
        root / ".version",
        root / "pyproject.toml",
        root / "uv.lock",
        # The wheel's metadata and licence, and the tools that write the wheel.
        root / "README.md",
        root / "LICENSE",
        root / "MANIFEST.in",
        root / "tools/build_distributions.py",
        root / "tools/normalize_wheel.py",
        root / "tools/runtime_dependency.py",
        root / "tools/build_standalone.py",
        root / INPUTS,
        root / STARTUP,
        *sorted(
            path
            for directory in (LICENSES, Path("elsewindow"))
            for path in (root / directory).rglob("*")
            if path.is_file() and "__pycache__" not in path.parts
        ),
    ]
    for path in paths:
        digest.update(path.relative_to(root).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def load_inputs(root: Path, architecture: str) -> dict[str, dict[str, str]]:
    """Read the pinned downloads of one architecture and refuse a loose pin."""
    document = tomllib.loads((root / INPUTS).read_text(encoding="utf-8"))
    selected = document.get(architecture)
    if document.get("schema") != 1 or not isinstance(selected, dict):
        raise StandaloneBuildError(f"no standalone inputs for {architecture}")
    if set(selected) != {"python", "scie_jump"}:
        raise StandaloneBuildError("standalone inputs must be python and scie_jump")
    for name, pin in selected.items():
        if (
            not isinstance(pin, dict)
            or set(pin) != {"version", "url", "sha256"}
            or not all(isinstance(value, str) and value for value in pin.values())
            or not pin["url"].startswith("https://")
            or SHA256.fullmatch(pin["sha256"]) is None
        ):
            raise StandaloneBuildError(f"standalone input {name} is not pinned")
    return selected


def fetch(pin: dict[str, str], directory: Path) -> Path:
    """Return one verified download, reusing it only while its digest is exact."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / pin["sha256"]
    if path.is_file():
        if hashlib.sha256(path.read_bytes()).hexdigest() == pin["sha256"]:
            return path
        path.unlink()

    def receive() -> bytes:
        # The scheme is https: load_inputs refuses any other.
        with urllib.request.urlopen(pin["url"], timeout=60) as response:  # nosec B310
            data: bytes = response.read(MAX_DOWNLOAD + 1)
            return data

    try:
        data = retry_transient(receive)
    except (OSError, http.client.HTTPException) as error:
        raise StandaloneBuildError(f"cannot download {pin['url']}: {error}") from error
    if hashlib.sha256(data).hexdigest() != pin["sha256"]:
        raise StandaloneBuildError(f"the download differs from its pin: {pin['url']}")
    partial = path.with_suffix(".partial")
    partial.write_bytes(data)
    partial.replace(path)
    return path


def _remove_owned(path: Path, *, root: Path) -> None:
    resolved = path.resolve()
    if resolved == root.resolve() or not resolved.is_relative_to(root.resolve()):
        raise StandaloneBuildError(f"refusing to remove outside the root: {path}")
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def _run(command: list[str], *, cwd: Path, environment: dict[str, str]) -> None:
    completed = subprocess.run(
        command,
        cwd=cwd,
        env=environment,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
        text=True,
        timeout=600,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()[-4096:]
        raise StandaloneBuildError(f"{Path(command[0]).name} failed: {detail}")


def _files(tree: Path) -> list[Path]:
    return sorted(
        path for path in tree.rglob("*") if path.is_file() and not path.is_symlink()
    )


def assemble(
    tree: Path,
    *,
    root: Path,
    python_archive: Path,
    wheels: tuple[Path, ...],
    epoch: int,
) -> None:
    """Create the directory tree that the executable unpacks."""
    with tarfile.open(python_archive, mode="r:gz") as archive:
        archive.extractall(tree, filter="data")
    python = tree / "python"
    interpreters = [
        path
        for path in (python / "bin").glob("python3.*")
        if path.is_file() and not path.is_symlink() and "-" not in path.name
    ]
    if len(interpreters) != 1:
        raise StandaloneBuildError("the pinned Python has no single interpreter")
    interpreter = interpreters[0]
    library = python / "lib" / interpreter.name
    site = library / "site-packages"
    environment = {
        "HOME": str(tree.parent),
        "LC_ALL": "C.UTF-8",
        "PATH": "/usr/bin:/bin",
        "PYTHONHASHSEED": "0",
        "SOURCE_DATE_EPOCH": str(epoch),
        "TZ": "UTC",
    }
    version = (root / ".version").read_text(encoding="utf-8").strip()
    # Names instead of paths: pip records the origin of a path argument.
    _run(
        [
            str(interpreter),
            "-m",
            "pip",
            "--isolated",
            "--disable-pip-version-check",
            "install",
            "--quiet",
            "--no-index",
            "--no-deps",
            "--no-compile",
            "--no-warn-script-location",
            "--root-user-action=ignore",
            *(f"--find-links={directory}" for directory in wheels),
            f"elsewindow=={version}",
            f"ssh-wrapper=={runtime_version(root)}",
        ],
        cwd=tree.parent,
        environment=environment,
    )
    for path in sorted({item for pattern in UNUSED for item in python.glob(pattern)}):
        _remove_owned(path, root=tree)
    for path in (python / "bin").iterdir():
        if path != interpreter:
            path.unlink()
    # The console script names the build directory; the launcher replaces it.
    for record in site.glob("*.dist-info/RECORD"):
        lines = record.read_text(encoding="utf-8").splitlines(keepends=True)
        record.write_text(
            "".join(line for line in lines if not line.startswith("../")),
            encoding="utf-8",
        )
    for cache in [path for path in tree.rglob("__pycache__") if path.is_dir()]:
        shutil.rmtree(cache)
    shutil.copyfile(root / STARTUP, site / STARTUP.name)
    shutil.copytree(root / LICENSES, tree / "licenses")
    # Unpacking changes file times, so the bytecode is never checked by time.
    _run(
        [
            str(interpreter),
            "-I",
            "-S",
            "-m",
            "compileall",
            "-q",
            "-f",
            "--invalidation-mode=unchecked-hash",
            "-s",
            str(tree),
            str(library),
        ],
        cwd=tree.parent,
        environment=environment,
    )
    marker = os.fsencode(root.resolve())
    named = [path.name for path in _files(tree) if marker in path.read_bytes()]
    if named:
        raise StandaloneBuildError(f"files name the build directory: {named[:5]}")


def pack(tree: Path, payload: Path, epoch: int) -> None:
    """Write the tree as one archive whose bytes depend only on its content."""

    def normalize(member: tarfile.TarInfo) -> tarfile.TarInfo:
        member.uid = member.gid = 0
        member.uname = member.gname = ""
        member.mtime = epoch
        if not member.issym():
            # The builder's umask decided the modes of new files.
            executable = member.isdir() or member.mode & 0o100
            member.mode = 0o755 if executable else 0o644
        return member

    with (
        payload.open("wb") as raw,
        gzip.GzipFile("", "wb", 9, raw, mtime=0) as compressed,
        tarfile.open(
            fileobj=compressed, mode="w", format=tarfile.GNU_FORMAT
        ) as archive,
    ):
        for path in sorted(tree.rglob("*")):
            archive.add(
                path,
                path.relative_to(tree).as_posix(),
                recursive=False,
                filter=normalize,
            )


def lift_manifest(name: str, interpreter: str) -> dict[str, Any]:
    """Describe the one launch command for scie-jump."""
    return {
        "scie": {
            "lift": {
                "name": name,
                "base": CACHE_BASE,
                "files": [{"name": PAYLOAD, "key": "elsewindow"}],
                "boot": {
                    "commands": {
                        "": {
                            "exe": f"{{elsewindow}}/python/bin/{interpreter}",
                            "args": ["-I", "-m", "elsewindow"],
                        }
                    }
                },
            }
        }
    }


def build(
    *,
    root: Path,
    output: Path,
    epoch: int,
    wheels: tuple[Path, ...],
    expected_arch: str | None = None,
) -> tuple[Path, Path]:
    """Build one native executable and its non-release provenance record."""
    root = root.resolve()
    name = standalone_name()
    architecture = standalone_architecture()
    if expected_arch is not None and expected_arch != architecture:
        raise StandaloneBuildError(
            f"native architecture {architecture} does not match requested {expected_arch}"
        )
    if epoch < 315_532_800:
        raise StandaloneBuildError("SOURCE_DATE_EPOCH must be at or after 1980-01-01")
    output = (root / output).resolve()
    if not output.is_relative_to(root):
        raise StandaloneBuildError("standalone output must be inside the root")
    inputs = load_inputs(root, architecture)
    artifact = output / name
    work = root / "build" / f"standalone-{architecture}"
    provenance = root / ".artifacts" / f"standalone-provenance-{architecture}.json"
    for path in (artifact, work, provenance):
        _remove_owned(path, root=root)
    tree = work / "tree"
    tree.mkdir(parents=True)
    output.mkdir(parents=True, exist_ok=True)
    provenance.parent.mkdir(parents=True, exist_ok=True)

    python_archive = fetch(inputs["python"], root / DOWNLOADS)
    assemble(
        tree,
        root=root,
        python_archive=python_archive,
        wheels=tuple((root / directory).resolve() for directory in wheels),
        epoch=epoch,
    )
    interpreter = next((tree / "python/bin").iterdir()).name
    # The pinned interpreter packs its own tree, so that the compressor does not
    # depend on the builder's Python.
    _run(
        [
            str(tree / "python/bin" / interpreter),
            "-I",
            "-B",
            str(Path(__file__).resolve()),
            "--pack",
            str(tree),
            str(work / PAYLOAD),
            "--epoch",
            str(epoch),
        ],
        cwd=work,
        environment={"HOME": str(work), "LC_ALL": "C.UTF-8", "PATH": "/usr/bin:/bin"},
    )
    # scie-jump records the mode of the payload file too.
    (work / PAYLOAD).chmod(0o644)
    jump = work / "scie-jump"
    shutil.copyfile(fetch(inputs["scie_jump"], root / DOWNLOADS), jump)
    jump.chmod(0o755)
    (work / "lift.json").write_text(
        json.dumps(lift_manifest(name, interpreter)), encoding="utf-8"
    )
    _run(
        [str(jump), "lift.json"],
        cwd=work,
        environment={"HOME": str(work), "LC_ALL": "C.UTF-8", "PATH": "/usr/bin:/bin"},
    )
    built = work / name
    if not built.is_file() or built.is_symlink() or built.stat().st_size <= 0:
        raise StandaloneBuildError(f"scie-jump did not create {name}")
    built.replace(artifact)
    artifact.chmod(0o755)
    document = {
        "schema": 3,
        "artifact": {
            "name": artifact.name,
            "sha256": hashlib.sha256(artifact.read_bytes()).hexdigest(),
            "size": artifact.stat().st_size,
        },
        "architecture": architecture,
        "python": inputs["python"]["version"],
        "scie_jump": inputs["scie_jump"]["version"],
        "source_date_epoch": epoch,
        "source_sha256": source_digest(root),
        "lock_sha256": hashlib.sha256((root / "uv.lock").read_bytes()).hexdigest(),
    }
    provenance.write_text(
        json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    provenance.chmod(0o644)
    shutil.rmtree(work)
    return artifact, provenance


def current(root: Path, output: Path = Path("dist")) -> Path:
    """Return the built executable only while it matches the current sources."""
    root = root.resolve()
    artifact = root / output / standalone_name()
    provenance = (
        root / ".artifacts" / f"standalone-provenance-{standalone_architecture()}.json"
    )
    try:
        document = json.loads(provenance.read_text(encoding="utf-8"))
        recorded = document["source_sha256"], document["artifact"]["sha256"]
        observed = (
            source_digest(root),
            hashlib.sha256(artifact.read_bytes()).hexdigest(),
        )
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise StandaloneBuildError(
            "Elsewindow is not built; run: make standalone"
        ) from error
    if recorded != observed or not os.access(artifact, os.X_OK):
        raise StandaloneBuildError("Elsewindow is stale; run: make standalone")
    return artifact


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--output", type=Path, default=Path("dist"))
    parser.add_argument("--epoch", type=int)
    parser.add_argument("--wheels", type=Path, action="append", default=[])
    parser.add_argument(
        "--expected-architecture", choices=sorted(set(ARCHITECTURES.values()))
    )
    parser.add_argument(
        "--pack",
        type=Path,
        nargs=2,
        metavar=("TREE", "PAYLOAD"),
        help="only pack one assembled tree, which a build does itself",
    )
    parser.add_argument(
        "--current",
        action="store_true",
        help="print the built executable if it matches the current sources",
    )
    arguments = parser.parse_args()
    try:
        if arguments.current:
            print(current(arguments.root, arguments.output))
            return 0
        if arguments.pack is not None and arguments.epoch is not None:
            pack(*arguments.pack, arguments.epoch)
            return 0
        if arguments.epoch is None or not arguments.wheels:
            parser.error("a build needs --epoch and --wheels")
        artifact, provenance = build(
            root=arguments.root,
            output=arguments.output,
            epoch=arguments.epoch,
            wheels=tuple(arguments.wheels),
            expected_arch=arguments.expected_architecture,
        )
    except (
        OSError,
        ValueError,
        StandaloneBuildError,
        subprocess.SubprocessError,
        tarfile.TarError,
    ) as error:
        print(f"elsewindow standalone: {error}", file=sys.stderr)
        return 1
    print(f"Built {artifact.name}; provenance: {provenance.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
