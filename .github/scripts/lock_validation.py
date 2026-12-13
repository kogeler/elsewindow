# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Validate the universal uv lock and the hash-pinned uv.

Standard-library only. ``uv lock --check`` proves that ``uv.lock`` is current;
this helper proves the ownership contract around it: one exact runtime pin in
``pyproject.toml``, lower-bounded maintainer groups, the exactly pinned and
matched PyOpenGL pair with its build tools, only hashed PyPI artifacts in the
lock including the accelerator source archive, and one hash-pinned uv.
"""

from __future__ import annotations

import re
import sys
import tomllib
from pathlib import Path
from typing import Any

DEFAULT_ROOT = Path(__file__).resolve().parents[2]
PYPI_INDEX = "https://pypi.org/simple"
GROUPS = ("quality", "test", "package", "standalone", "docs", "xpra", "xpra-build")
XPRA_PAIR = frozenset({"pyopengl", "pyopengl-accelerate"})
XPRA_BUILD = frozenset({"cython", "numpy", "setuptools"})
RUNTIME_PIN = re.compile(r"ssh-wrapper==([0-9][A-Za-z0-9.!+_-]*)")
GROUP_REQUIREMENT = re.compile(
    r"([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[A-Za-z0-9._,-]+\])?(>=|==)([0-9][^\s,;]*)"
)
LOCK_PIN = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s;\\]+)\s+\\$")
LOCK_HASH = re.compile(r"^--hash=sha256:([0-9a-f]{64})(?:\s+\\)?$")
SHA256 = re.compile(r"sha256:[0-9a-f]{64}")
UV_REQUIREMENTS = "tools/uv/requirements.txt"


class LockError(ValueError):
    """A dependency file violates the repository lock contract."""


def normalize_package(name: str) -> str:
    """Normalize a PyPI project name according to PEP 503."""
    return re.sub(r"[-_.]+", "-", name).casefold()


def _toml(path: Path) -> dict[str, Any]:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as error:
        raise LockError(f"cannot read {path.name}: {error}") from error


def project_contract(root: Path) -> tuple[str, dict[str, dict[str, str]]]:
    """Return the runtime pin and the declared versions of every group."""
    document = _toml(root / "pyproject.toml")
    project = document.get("project")
    if not isinstance(project, dict):
        raise LockError("pyproject.toml has no [project] table")
    if project.get("dynamic") != ["version"]:
        raise LockError("pyproject.toml may derive only the version dynamically")
    if "optional-dependencies" in project:
        raise LockError("pyproject.toml must not publish maintainer extras")
    runtime = project.get("dependencies")
    match = (
        RUNTIME_PIN.fullmatch(runtime[0])
        if isinstance(runtime, list)
        and len(runtime) == 1
        and isinstance(runtime[0], str)
        else None
    )
    if match is None:
        raise LockError("project.dependencies must be one exact ssh-wrapper pin")

    groups = document.get("dependency-groups")
    if not isinstance(groups, dict) or tuple(groups) != GROUPS:
        raise LockError(f"dependency groups must be exactly {', '.join(GROUPS)}")
    declared: dict[str, dict[str, str]] = {}
    for group, requirements in groups.items():
        if not isinstance(requirements, list) or not requirements:
            raise LockError(f"dependency group {group} is empty")
        declared[group] = {}
        # The Xpra pair is pinned exactly; every other group is lower-bounded.
        operator = "==" if group == "xpra" else ">="
        for requirement in requirements:
            found = (
                GROUP_REQUIREMENT.fullmatch(requirement)
                if isinstance(requirement, str)
                else None
            )
            if found is None or found.group(2) != operator:
                raise LockError(
                    f"{group} requirement {requirement!r} must use one {operator}"
                )
            name = normalize_package(found.group(1))
            if name == "ssh-wrapper" or name in declared[group]:
                raise LockError(f"{group} declares {name} more than once")
            declared[group][name] = found.group(3)
    pair = declared["xpra"]
    if set(pair) != XPRA_PAIR or len(set(pair.values())) != 1:
        raise LockError("the xpra group must pin the matched PyOpenGL pair exactly")
    if set(declared["xpra-build"]) != XPRA_BUILD:
        raise LockError("the xpra-build group must hold Cython, NumPy, and setuptools")

    tool = document.get("tool")
    uv = tool.get("uv") if isinstance(tool, dict) else None
    if not isinstance(uv, dict) or uv.get("default-groups") != []:
        raise LockError("[tool.uv] must select no default dependency group")
    return match.group(1), declared


def _artifact_hash(artifact: object, *, package: str) -> None:
    if (
        not isinstance(artifact, dict)
        or not isinstance(artifact.get("url"), str)
        or not str(artifact["url"]).startswith("https://files.pythonhosted.org/")
        or not isinstance(artifact.get("hash"), str)
        or SHA256.fullmatch(str(artifact["hash"])) is None
    ):
        raise LockError(f"uv.lock has an unhashed or foreign artifact for {package}")


def uv_lock(root: Path, runtime: str) -> dict[str, str]:
    """Validate the universal lock and return package versions."""
    document = _toml(root / "uv.lock")
    if document.get("requires-python") != ">=3.13, <3.15":
        raise LockError("uv.lock must cover exactly CPython 3.13 and 3.14")
    packages = document.get("package")
    if not isinstance(packages, list) or not packages:
        raise LockError("uv.lock contains no packages")
    versions: dict[str, str] = {}
    sdists: set[str] = set()
    project: dict[str, Any] | None = None
    for package in packages:
        if not isinstance(package, dict) or not isinstance(package.get("name"), str):
            raise LockError("uv.lock has a malformed package entry")
        name = normalize_package(package["name"])
        if name in versions or (name == "elsewindow" and project is not None):
            raise LockError(f"uv.lock locks {name} more than once")
        source = package.get("source")
        if name == "elsewindow":
            if source != {"editable": "."}:
                raise LockError("uv.lock must lock this project only as itself")
            project = package
            continue
        if source != {"registry": PYPI_INDEX} or not isinstance(
            package.get("version"), str
        ):
            raise LockError(f"uv.lock takes {name} from outside PyPI")
        wheels = package.get("wheels")
        if not isinstance(wheels, list) or not wheels:
            raise LockError(f"uv.lock has no wheel for {name}")
        for artifact in wheels:
            _artifact_hash(artifact, package=name)
        if "sdist" in package:
            _artifact_hash(package["sdist"], package=name)
            sdists.add(name)
        versions[name] = package["version"]
    if project is None:
        raise LockError("uv.lock does not contain this project")
    metadata = project.get("metadata")
    requires = metadata.get("requires-dist") if isinstance(metadata, dict) else None
    if requires != [{"name": "ssh-wrapper", "specifier": f"=={runtime}"}]:
        raise LockError("uv.lock project metadata differs from the runtime pin")
    development = metadata.get("requires-dev") if isinstance(metadata, dict) else None
    if not isinstance(development, dict) or sorted(development) != sorted(GROUPS):
        raise LockError("uv.lock dependency groups differ from pyproject.toml")
    if versions.get("ssh-wrapper") != runtime:
        raise LockError("uv.lock must contain exactly the pinned ssh-wrapper")
    # Hosts without an accelerator wheel, notably Linux arm64, build it from
    # its verified source archive.
    if "pyopengl-accelerate" not in sdists:
        raise LockError("uv.lock must hash the PyOpenGL accelerator source archive")
    return versions


def read_pip_lock(path: Path, *, source: str) -> dict[str, str]:
    """Read exact pins from a hashed requirements file and reject unknown syntax."""
    try:
        content = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise LockError(f"cannot read {source}: {error}") from error
    pins: dict[str, str] = {}
    name: str | None = None
    hashes: set[str] = set()
    for number, line in enumerate(content.splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if line[:1].isspace():
            digest = LOCK_HASH.fullmatch(stripped)
            if digest is None or name is None or digest.group(1) in hashes:
                raise LockError(f"{source}:{number}: invalid hash continuation")
            hashes.add(digest.group(1))
            continue
        pin = LOCK_PIN.fullmatch(line)
        if pin is None:
            raise LockError(f"{source}:{number}: unsupported entry")
        if name is not None and not hashes:
            raise LockError(f"{source}: {name} has no SHA-256 hash")
        name = normalize_package(pin.group(1))
        if name in pins:
            raise LockError(f"{source}: duplicate package pin {name}")
        pins[name] = pin.group(2)
        hashes = set()
    if name is None or not hashes:
        raise LockError(f"{source} contains no hashed package pins")
    return pins


def uv_requirement(root: Path) -> str:
    """Return the single hash-pinned uv version, which Dependabot maintains."""
    pins = read_pip_lock(root / UV_REQUIREMENTS, source=UV_REQUIREMENTS)
    if set(pins) != {"uv"}:
        raise LockError(f"{UV_REQUIREMENTS} must pin exactly uv")
    return pins["uv"]


def validate(root: Path) -> dict[str, int]:
    """Validate every dependency owner and return package counts."""
    runtime, declared = project_contract(root)
    versions = uv_lock(root, runtime)
    for group, requirements in declared.items():
        for name in requirements:
            if name not in versions:
                raise LockError(f"uv.lock does not contain {name} from {group}")
    for name, version in declared["xpra"].items():
        if versions[name] != version:
            raise LockError(f"uv.lock differs from the exact {name} pin")
    uv_requirement(root)
    return {"uv.lock": len(versions), UV_REQUIREMENTS: 1}


def main() -> int:
    """Run the validator and return a process status."""
    try:
        counts = validate(DEFAULT_ROOT)
    except LockError as error:
        print(f"lock validation error: {error}", file=sys.stderr)
        return 1
    print(
        "locks validated: "
        + ", ".join(f"{name}={count}" for name, count in counts.items())
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
